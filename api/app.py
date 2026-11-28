"""One of four API replicas (2 per VM in the Swarm).

Prices: every VM runs its own generator and Redis, and they publish IDENTICAL ticks (generator/main.py).
Each API listens to BOTH Redis servers and forwards each tick number once, so a dead Redis, generator
or VM on one side does not interrupt any API's stream.

Trades: an order is confirmed once it is saved in 2 of the 3 order journals (small Redis servers that
write every order to disk before answering: one on each VM and one on micro-lb-2). There is no leader
and no vote on this path, so one dead VM does not pause trading. Each API also copies journal orders
into Postgres (the "ingester"); Postgres can be switching over or down, and orders simply wait in the
journals until it is back.

INSTANCE_NAME and REGION are filled in by Swarm (swarm/stack.yaml): api-<slot> and the VM's hostname.
"""
import asyncio
import json
import os
import socket
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal

import asyncpg
import redis.asyncio as redis
from fastapi import FastAPI, Header, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

INSTANCE_NAME = os.getenv("INSTANCE_NAME", "api-unknown")
REGION = os.getenv("REGION", "unknown")
CONSUMER = f"{INSTANCE_NAME}-{socket.gethostname()}"       # this process, for the journals' ingest group


def url_list(name: str, default: str = "") -> list[str]:
    return [u.strip() for u in os.getenv(name, default).split(",") if u.strip()]


# ---- Prices ----
REDIS_URLS = url_list("REDIS_URLS") or [os.getenv("REDIS_URL", "redis://redis:6379/0")]
CHANNEL = os.getenv("MARKET_CHANNEL", "market.ticks")
# Each feed sends 4 ticks a second. Silence longer than this on ONE subscription means it may be dead
# without an error (a half-open TCP connection), so subscribe to that Redis again.
STALE_AFTER = float(os.getenv("STALE_AFTER_SECONDS", "3"))
# /health fails when this API has had no tick from ANY feed for this long.
HEALTH_MAX_SILENCE = float(os.getenv("HEALTH_MAX_SILENCE_SECONDS", "3"))
CLIENTS: set[asyncio.Queue[str]] = set()
LAST_SEQUENCE = 0
LAST_TICK_AT = 0.0                                 # loop time of the last tick forwarded
FEED_UP: dict[str, bool] = {}                      # per Redis URL: ticks arriving?
SYMBOLS = ("NIFTY", "BANKNIFTY", "RELIANCE")
LATEST: dict[str, tuple[dict, float]] = {}         # symbol -> (tick, loop time received)
TICKS: OrderedDict[int, tuple[dict, float]] = OrderedDict()   # recent ticks by number (for fills)
TICKS_KEEP = 400                                   # 100 s of ticks
# A trade is filled at the tick the user saw (its number comes with the order), if this API has it
# and it is at most this old; otherwise at the latest tick. Both VMs have the same ticks, so an
# order sent again to the other VM is filled at the same price.
PRICE_MAX_AGE = float(os.getenv("PRICE_MAX_AGE_SECONDS", "3"))

# ---- Order journals ----
JOURNAL_URLS = url_list("JOURNAL_URLS")
JOURNAL_PASSWORD_FILE = os.getenv("JOURNAL_PASSWORD_FILE", "/run/secrets/journal_password")
QUORUM = int(os.getenv("JOURNAL_QUORUM", "2"))
JOURNAL_WAIT = float(os.getenv("JOURNAL_WAIT_SECONDS", "2"))      # per order, for the quorum
ORDER_TTL = int(os.getenv("ORDER_TTL_SECONDS", str(3 * 86400)))   # journals keep orders 3 days
STREAM_MAX = int(os.getenv("JOURNAL_STREAM_MAX", "50000"))
STREAM, GROUP = "orders", "ingest"
# One atomic step per journal: save the order once (a resend of the same order id returns the first
# version), add it to the ingest stream and to the trader's recent list.
SAVE_LUA = """
local existing = redis.call('GET', KEYS[1])
if existing then return {0, existing} end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[4])
redis.call('XADD', KEYS[3], 'MAXLEN', '~', ARGV[5], '*', 'order', ARGV[1])
redis.call('ZADD', KEYS[2], ARGV[3], ARGV[2])
redis.call('ZREMRANGEBYRANK', KEYS[2], 0, -101)
redis.call('EXPIRE', KEYS[2], ARGV[4])
return {1, ARGV[1]}
"""

# ---- Postgres (long-term store; filled from the journals) ----
PG_HOSTS = url_list("PG_HOSTS")
PG_DATABASE = os.getenv("PG_DATABASE", "trades")
PG_USER = os.getenv("PG_USER", "market_app")
PG_PASSWORD_FILE = os.getenv("PG_PASSWORD_FILE", "/run/secrets/pg_password")
WRITABLE_SQL = "SELECT NOT pg_is_in_recovery() AND current_setting('default_transaction_read_only') = 'off'"
# Every now and then, and after every change of primary, re-insert the last few minutes of journal
# orders (duplicates are skipped). Covers a trade the old primary had not yet copied to the standby.
RECONCILE_EVERY = float(os.getenv("RECONCILE_EVERY_SECONDS", "300"))
RECONCILE_WINDOW_MS = int(float(os.getenv("RECONCILE_WINDOW_SECONDS", "900")) * 1000)

# Hostnames of the per-VM entrances (market-a / market-b), for the page. Empty: the page works them
# out from its own address (market.<domain> -> market-a.<domain>, market-b.<domain>).
FEED_HOSTS = url_list("FEED_HOSTS")


def loop_time() -> float:
    return asyncio.get_running_loop().time()


def now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------- prices
def take_tick(payload: str):
    """A tick from either feed. Forward it unless that tick number was already forwarded."""
    global LAST_SEQUENCE, LAST_TICK_AT
    try:
        tick = json.loads(payload)
        seq = int(tick.get("sequence", 0))
    except (ValueError, TypeError, AttributeError):
        return
    now = loop_time()
    # The other feed already delivered it. (After 1 s of silence anything is accepted again, so a
    # feed whose clock runs a little ahead can never block the other one.)
    if seq <= LAST_SEQUENCE and now - LAST_TICK_AT < 1.0:
        return
    LAST_SEQUENCE, LAST_TICK_AT = seq, now
    if tick.get("symbol") in SYMBOLS:
        LATEST[tick["symbol"]] = (tick, now)
        TICKS[seq] = (tick, now)
        while len(TICKS) > TICKS_KEEP:
            TICKS.popitem(last=False)
    for queue in tuple(CLIENTS):
        # Drop old ticks for lagging clients. Do not block all clients.
        if queue.full():
            with suppress(asyncio.QueueEmpty):
                queue.get_nowait()
        with suppress(asyncio.QueueFull):
            queue.put_nowait(payload)


async def redis_fanout(url: str):
    """Follow ONE Redis's tick channel forever (one task per feed)."""
    name = url.split("@")[-1].split("/")[2] if "//" in url else url
    client = redis.Redis.from_url(url, decode_responses=True, socket_keepalive=True,
                                  socket_connect_timeout=2, socket_timeout=STALE_AFTER + 2)
    FEED_UP[name] = False
    quiet = 0
    try:
        while True:
            try:
                async with client.pubsub() as pubsub:
                    await pubsub.subscribe(CHANNEL)
                    last_rx = loop_time()
                    while True:
                        item = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.5)
                        if not item or item.get("type") != "message":
                            # get_message() only waits; it never notices a connection that died silently.
                            if loop_time() - last_rx > STALE_AFTER:
                                raise TimeoutError(f"no ticks for {STALE_AFTER:.0f}s")
                            continue
                        last_rx = loop_time()
                        if not FEED_UP[name]:
                            print(f"[{INSTANCE_NAME}] feed {name}: ticks flowing", flush=True)
                            FEED_UP[name], quiet = True, 0
                        take_tick(item["data"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if FEED_UP[name] or quiet == 0:
                    print(f"[{INSTANCE_NAME}] feed {name}: {exc}; subscribing again", flush=True)
                FEED_UP[name] = False
                quiet += 1
                await asyncio.sleep(0.5)
    finally:
        await client.aclose()


# ---------------------------------------------------------------- journals
class Journals:
    """The 3 order journals. An order counts as saved once QUORUM of them have it on disk."""

    def __init__(self):
        self.clients: list[tuple[str, redis.Redis]] = []
        self.up: dict[str, bool] = {}
        self.save = None

    def start(self):
        password = Path(JOURNAL_PASSWORD_FILE).read_text().strip() if Path(JOURNAL_PASSWORD_FILE).exists() else None
        for url in JOURNAL_URLS:
            name = url.split("//")[-1].split("/")[0].split(":")[0]
            client = redis.Redis.from_url(url, password=password, decode_responses=True, socket_keepalive=True,
                                          socket_connect_timeout=1, socket_timeout=1.5, max_connections=50)
            self.clients.append((name, client))
            self.up[name] = False
        if self.clients:
            self.save = self.clients[0][1].register_script(SAVE_LUA)

    @property
    def count_up(self) -> int:
        return sum(self.up.values())

    @property
    def ok(self) -> bool:
        return bool(self.clients) and self.count_up >= QUORUM

    async def _save_one(self, name, client, record: dict, ts: int):
        keys = [f"order:{record['order_id']}", f"trader:{record['trader_id']}", STREAM]
        args = [json.dumps(record, separators=(",", ":")), record["order_id"], ts, ORDER_TTL, STREAM_MAX]
        created, stored = await self.save(keys=keys, args=args, client=client)
        return name, bool(int(created)), json.loads(stored)

    async def write(self, record: dict) -> list[tuple[str, bool, dict]]:
        """Save on all journals at once; return as soon as QUORUM answered (or JOURNAL_WAIT passed).
        The slower ones keep going in the background."""
        ts = now_ms()
        tasks = [asyncio.create_task(self._save_one(n, c, record, ts)) for n, c in self.clients]
        pending, ok = set(tasks), []
        deadline = loop_time() + JOURNAL_WAIT
        while pending and len(ok) < QUORUM:
            done, pending = await asyncio.wait(pending, timeout=max(0, deadline - loop_time()),
                                               return_when=asyncio.FIRST_COMPLETED)
            if not done:
                break
            for task in done:
                if task.exception() is None:
                    ok.append(task.result())
                    self.up[task.result()[0]] = True
        for task in pending:
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return ok

    async def recent(self, trader_id: str, limit: int = 20) -> dict[str, dict]:
        """This trader's recent orders from every journal that answers (order_id -> record)."""
        async def one(client):
            ids = await client.zrevrange(f"trader:{trader_id}", 0, limit - 1)
            if not ids:
                return []
            return [json.loads(v) for v in await client.mget([f"order:{i}" for i in ids]) if v]
        results = await asyncio.gather(*(asyncio.wait_for(one(c), 1.5) for _, c in self.clients),
                                       return_exceptions=True)
        if all(isinstance(r, BaseException) for r in results):
            raise RuntimeError("no journal answered")
        merged = {}
        for result in results:
            if not isinstance(result, BaseException):
                for rec in result:
                    merged.setdefault(rec["order_id"], rec)
        return merged

    async def monitor(self):
        """Every 0.5 s: which journals answer? Decides whether trading is live."""
        while True:
            async def ping(name, client):
                try:
                    self.up[name] = bool(await asyncio.wait_for(client.ping(), 1.0))
                except Exception:
                    self.up[name] = False
            was = self.ok
            await asyncio.gather(*(ping(n, c) for n, c in self.clients))
            if self.ok != was:
                state = "LIVE" if self.ok else "PAUSED"
                print(f"[{INSTANCE_NAME}] trading: {state} ({self.count_up} of {len(self.clients)} journals answer)", flush=True)
            await asyncio.sleep(0.5)


JOURNALS = Journals()


# ---------------------------------------------------------------- Postgres
class Trading:
    """Finds the Postgres that accepts writes (the primary) and keeps a small pool to it.

    The standby, and a primary the guard has made read-only, are skipped. After any database
    error the pool is dropped, so the next use looks for the primary again: that is how a
    failover reaches the APIs, with no config change. Both servers are asked at the same time.
    """

    def __init__(self):
        self.pool: asyncpg.Pool | None = None
        self.host: str | None = None       # the primary in use, e.g. pg_hyderabad
        self.ok = False
        self.lock = asyncio.Lock()
        self.password = ""

    async def get(self) -> asyncpg.Pool:
        if self.pool:
            return self.pool
        async with self.lock:
            if self.pool:
                return self.pool
            if not self.password:
                self.password = Path(PG_PASSWORD_FILE).read_text().strip()
            tries = {asyncio.create_task(self._open(host)): host for host in PG_HOSTS}
            waiting, found = set(tries), None
            while waiting and not found:
                done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    pool = task.result()
                    if pool and not found:
                        found = (tries[task], pool)
                    elif pool:
                        pool.terminate()
            for task in waiting:
                task.add_done_callback(self._discard)
            if not found:
                raise RuntimeError("no Postgres accepts writes right now")
            host, pool = found
            if host != self.host:
                print(f"[{INSTANCE_NAME}] database: using Postgres primary {host}", flush=True)
            self.pool, self.host = pool, host
            return pool

    async def _open(self, host: str) -> asyncpg.Pool | None:
        try:
            pool = await asyncpg.create_pool(
                host=host, user=PG_USER, password=self.password, database=PG_DATABASE,
                min_size=1, max_size=5, timeout=2, command_timeout=5)
        except Exception:
            return None
        try:
            if await pool.fetchval(WRITABLE_SQL):
                return pool
        except Exception:
            pass
        pool.terminate()
        return None

    @staticmethod
    def _discard(task: asyncio.Task):
        if not task.cancelled() and task.result():
            task.result().terminate()

    async def drop(self, reason: str, pool: asyncpg.Pool | None = None):
        if pool is not None and pool is not self.pool:
            return
        pool, self.pool, self.ok = self.pool, None, False
        if pool:
            print(f"[{INSTANCE_NAME}] database: dropped connection to {self.host} ({reason})", flush=True)
            pool.terminate()

    async def check(self) -> bool:
        pool = await self.get()
        try:
            async with pool.acquire(timeout=3) as conn:
                ok = bool(await conn.fetchval(WRITABLE_SQL))
        except Exception as exc:
            await self.drop(type(exc).__name__, pool)
            raise
        if not ok:
            await self.drop("it became read-only or a standby", pool)
        return ok

    async def monitor(self):
        """Every 0.5 s: is the primary still there and writable? (Shown on the page.)"""
        while True:
            was = self.ok
            try:
                self.ok = await asyncio.wait_for(self.check(), timeout=5)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                await self.drop("no answer for 5 s")
            except Exception:
                self.ok = False
            if self.ok != was:
                print(f"[{INSTANCE_NAME}] database: {'LIVE on ' + str(self.host) if self.ok else 'switching / not available (orders wait in the journals)'}", flush=True)
            await asyncio.sleep(0.5)


TRADING = Trading()

INSERT_SQL = """INSERT INTO trades (order_id, trader_id, symbol, side, price, tick_seq, tick_time,
                                    shown_price, api, region, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                ON CONFLICT (order_id) DO NOTHING"""


def insert_args(rec: dict) -> tuple:
    return (uuid.UUID(rec["order_id"]), uuid.UUID(rec["trader_id"]), rec["symbol"], rec["side"],
            Decimal(rec["price"]), int(rec["tick_seq"]), datetime.fromisoformat(rec["tick_time"]),
            Decimal(rec["shown_price"]) if rec.get("shown_price") else None,
            rec["api"], rec["region"], datetime.fromisoformat(rec["created_at"]))


async def store_in_db(records: list[dict]) -> None:
    """Insert into the primary; orders already there are skipped. Raises if the database can't take them."""
    pool = await TRADING.get()
    try:
        async with pool.acquire(timeout=3) as conn:
            await conn.executemany(INSERT_SQL, [insert_args(r) for r in records], timeout=10)
    except Exception as exc:
        await TRADING.drop(type(exc).__name__, pool)
        raise


async def ingest(name: str, client: redis.Redis):
    """Copy one journal's orders into Postgres. All APIs share the work (a Redis consumer group):
    each order is handed to one of them, and is acknowledged only once Postgres has it. Orders of a
    crashed API are taken over after 10 s. While Postgres is down nothing is acknowledged, so the
    orders wait in the journal and go in as soon as it is back."""
    said, last_claim, last_sweep, swept_host = "", 0.0, 0.0, None

    def note(msg):
        nonlocal said
        if msg != said:
            print(f"[{INSTANCE_NAME}] ingest {name}: {msg}", flush=True)
            said = msg

    async def handle(entries):
        if not entries:
            return 0
        ids, records = [], []
        for entry_id, fields in entries:
            ids.append(entry_id)
            with suppress(ValueError, KeyError, TypeError):
                records.append(json.loads(fields["order"]))
        if records:
            await store_in_db(records)
        await client.xack(STREAM, GROUP, *ids)
        return len(records)

    while True:
        try:
            with suppress(redis.ResponseError):        # BUSYGROUP: it already exists
                await client.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
            while True:
                # 1. my own unacknowledged orders first (e.g. Postgres was down)
                mine = await client.xreadgroup(GROUP, CONSUMER, {STREAM: "0"}, count=200)
                moved = await handle(mine[0][1] if mine else [])
                # 2. orders left behind by an API that died
                if loop_time() - last_claim > 5:
                    last_claim = loop_time()
                    claimed = await client.xautoclaim(STREAM, GROUP, CONSUMER, min_idle_time=10000, count=200)
                    moved += await handle(claimed[1] if claimed else [])
                # 3. after a change of primary, and every few minutes: re-insert recent orders
                if TRADING.host and (TRADING.host != swept_host or loop_time() - last_sweep > RECONCILE_EVERY):
                    recent = await client.xrange(STREAM, min=str(now_ms() - RECONCILE_WINDOW_MS), max="+", count=20000)
                    recs = []
                    for _, fields in recent:
                        with suppress(ValueError, KeyError, TypeError):
                            recs.append(json.loads(fields["order"]))
                    if recs:
                        await store_in_db(recs)
                    if swept_host and swept_host != TRADING.host:
                        note(f"checked the last {len(recs)} orders are on the new primary {TRADING.host}")
                    swept_host, last_sweep = TRADING.host, loop_time()
                # 4. new orders
                # (block well under the client's 1.5 s socket timeout, or a slow answer looks like a dead journal)
                new = await client.xreadgroup(GROUP, CONSUMER, {STREAM: ">"}, count=200, block=500)
                moved += await handle(new[0][1] if new else [])
                if moved:
                    note("copying orders into Postgres")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            note(f"waiting ({type(exc).__name__}: {str(exc)[:80]})")
            await asyncio.sleep(1)


# ---------------------------------------------------------------- app
@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = [asyncio.create_task(redis_fanout(url)) for url in REDIS_URLS]
    if JOURNAL_URLS:
        JOURNALS.start()
        tasks.append(asyncio.create_task(JOURNALS.monitor()))
        if PG_HOSTS:
            tasks.append(asyncio.create_task(TRADING.monitor()))
            tasks += [asyncio.create_task(ingest(n, c)) for n, c in JOURNALS.clients]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        await TRADING.drop("shutting down")


app = FastAPI(title="Simulated Market WebSocket API", lifespan=lifespan)
# The page (market.<domain>) sends orders to market-a / market-b too: other origins. No cookies are
# used (the trader id is a header), so allowing any origin gives a script nothing it couldn't do with curl.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"],
                   allow_headers=["Content-Type", "X-Trader-Id"], max_age=600)


def status() -> dict:
    return {"trading": JOURNALS.ok, "journals": JOURNALS.count_up, "journals_total": len(JOURNALS.clients),
            "db": TRADING.host if TRADING.ok else None}


@app.get("/health")
async def health():
    # Only the price stream: a journal or database problem must never take the prices down.
    silence = loop_time() - LAST_TICK_AT if LAST_TICK_AT else None
    body = {"ok": silence is not None and silence <= HEALTH_MAX_SILENCE, "instance": INSTANCE_NAME, "region": REGION,
            "feeds_up": sum(FEED_UP.values())}
    return JSONResponse(body, status_code=200 if body["ok"] else 503)


@app.get("/whoami")
async def whoami():
    s = status()
    return {
        "served_by": INSTANCE_NAME,
        "region": REGION,
        "container_hostname": socket.gethostname(),
        "message": "Request served by one of four API replicas behind HAProxy (Docker Swarm)",
        "connected_ws_clients_here": len(CLIENTS),
        "last_market_sequence_here": LAST_SEQUENCE,
        "feeds_up": sum(FEED_UP.values()), "feeds_total": len(FEED_UP),
        "trading": s["trading"], "trading_db": s["db"], "journals_up": s["journals"],
        "time_utc": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/config")
async def config():
    return {"feeds": FEED_HOSTS}


# ---- Trades ----
class Order(BaseModel):
    order_id: uuid.UUID                      # new per click; sending it again returns the same trade
    symbol: Literal["NIFTY", "BANKNIFTY", "RELIANCE"]
    side: Literal["BUY", "SELL"]
    shown_price: float | None = Field(default=None, gt=0, lt=1e9)
    tick_seq: int | None = Field(default=None, ge=0)      # the tick the page showed when clicked


def trade_json(rec: dict, db: str | None) -> dict:
    return {
        "id": rec.get("id"), "order_id": rec["order_id"], "symbol": rec["symbol"], "side": rec["side"],
        "price": float(rec["price"]), "tick_seq": rec["tick_seq"], "api": rec["api"], "region": rec["region"],
        "created_at": rec["created_at"], "db": db,
    }


def paused(reason: str) -> JSONResponse:
    return JSONResponse({"detail": reason, "trading": False}, status_code=503)


def fill_tick(order: Order):
    """The tick the user saw if we have it and it is fresh, else the latest one."""
    if order.tick_seq is not None:
        hit = TICKS.get(order.tick_seq)
        if hit and hit[0].get("symbol") == order.symbol and loop_time() - hit[1] <= PRICE_MAX_AGE:
            return hit[0]
    entry = LATEST.get(order.symbol)
    if entry and loop_time() - entry[1] <= PRICE_MAX_AGE:
        return entry[0]
    return None


@app.post("/api/trades")
async def place_trade(order: Order, x_trader_id: uuid.UUID = Header()):
    if not JOURNALS.clients:
        return paused("Trading is not set up on this server")
    tick = fill_tick(order)
    if tick is None:
        return paused(f"No live price for {order.symbol} on this server right now")
    # The server sets the price: the ask for a buy, the bid for a sell.
    price = tick["ask"] if order.side == "BUY" else tick["bid"]
    record = {
        "order_id": str(order.order_id), "trader_id": str(x_trader_id), "symbol": order.symbol,
        "side": order.side, "price": str(Decimal(str(price))), "tick_seq": int(tick["sequence"]),
        "tick_time": tick["time_utc"], "shown_price": str(order.shown_price) if order.shown_price else None,
        "api": INSTANCE_NAME, "region": REGION, "created_at": datetime.now(timezone.utc).isoformat(),
    }
    saved = await JOURNALS.write(record)
    if len(saved) < QUORUM:
        if saved:
            # On one journal only: it will reach Postgres, but it is not safe yet. A resend of the same
            # order id (the page does this) completes it without creating a second trade.
            return paused("Not confirmed: only one copy is saved so far. It may still appear in My trades.")
        return paused("Trading paused: the order journals do not answer, try again in a few seconds")
    if record["trader_id"] != saved[0][2].get("trader_id"):
        return JSONResponse({"detail": "This order id belongs to someone else"}, status_code=409)
    created = any(c for _, c, _ in saved)
    stored = next((rec for _, c, rec in saved if not c), saved[0][2])   # the first version saved wins
    body = trade_json(stored, None) | {"new": created, "saved_on": [n for n, _, _ in saved],
                                       "copies": len(saved), "journals_total": len(JOURNALS.clients)}
    return JSONResponse(body, status_code=201 if created else 200)


@app.get("/api/trades")
async def my_trades(x_trader_id: uuid.UUID = Header()):
    if not JOURNALS.clients:
        return paused("Trading is not set up on this server")
    rows = []

    async def from_db():
        pool = await TRADING.get()
        async with pool.acquire(timeout=1.5) as conn:
            return await conn.fetch(
                """SELECT id, order_id, symbol, side, price, tick_seq, api, region, created_at
                   FROM trades WHERE trader_id = $1 ORDER BY created_at DESC LIMIT 20""",
                x_trader_id, timeout=1.5)

    db_task = asyncio.create_task(asyncio.wait_for(from_db(), 2))
    try:
        journal = await JOURNALS.recent(str(x_trader_id))
    except Exception:
        journal = None
    try:
        rows = await db_task
        db_ok = True
    except Exception:
        db_ok = False
    if journal is None and not db_ok:
        return paused("Trades can't be read right now")
    merged = {}
    for r in rows:
        merged[str(r["order_id"])] = trade_json(
            {**dict(r), "order_id": str(r["order_id"]), "created_at": r["created_at"].isoformat()}, TRADING.host)
    waiting = 0
    for oid, rec in (journal or {}).items():
        if oid not in merged:
            merged[oid] = trade_json(rec, None)
            waiting += 1
    trades = sorted(merged.values(), key=lambda t: t["created_at"], reverse=True)[:20]
    return {"trades": trades, "db": TRADING.host if db_ok else None, "waiting_for_db": waiting}


@app.websocket("/ws/market")
async def market_websocket(websocket: WebSocket):
    await websocket.accept()
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
    CLIENTS.add(queue)
    try:
        await websocket.send_json({"type": "hello", "api": INSTANCE_NAME, "region": REGION, "simulated": True} | status())
        next_status = loop_time() + 1
        while True:
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=max(0.05, next_status - loop_time()))
                await websocket.send_text(payload)
            except TimeoutError:
                pass
            if loop_time() >= next_status:
                # Once a second: can this server take orders? (The page enables Buy/Sell from this.)
                await websocket.send_json({"type": "status", "api": INSTANCE_NAME, "region": REGION} | status())
                next_status = loop_time() + 1
    except (WebSocketDisconnect, RuntimeError, OSError):
        pass
    finally:
        CLIENTS.discard(queue)


STATIC = Path(__file__).parent / "static"


@app.get("/")
async def homepage():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
async def service_worker():
    # Keeps a copy of the page in the browser, so a reload works even while a VM is dying.
    return FileResponse(STATIC / "sw.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})
