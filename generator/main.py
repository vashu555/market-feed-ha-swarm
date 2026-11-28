"""Completely fabricated tick feed. NOT exchange data or trading advice.

Deterministic, so EVERY VM can run its own copy and they all print the same prices:
  * tick number N = UTC time / 0.25 s. Tick N is published at that moment, on every VM.
  * the price path is a seeded random walk that starts again at 00:00 UTC each day, so tick N
    always has the same symbol, price and quantity, whichever VM computes it, with no
    communication between the VMs.
The browser listens to two VMs at once and shows each tick number once, so a dead VM causes no gap.
"""
import asyncio
import json
import os
import random
import time
from datetime import datetime, timezone

import redis.asyncio as redis
from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
CHANNEL = os.getenv("MARKET_CHANNEL", "market.ticks")
TICK = float(os.getenv("TICK_INTERVAL_SECONDS", "0.25"))
SEQ_KEY = os.getenv("MARKET_SEQ_KEY", "market.last_seq")
# Same seed on every VM = same prices. Change it and every VM's prices change together.
SEED = os.getenv("MARKET_SEED", "market-feed-1")
START = {"NIFTY": 25900.0, "BANKNIFTY": 59300.0, "RELIANCE": 1480.0}
SYMBOLS = list(START)
DAY = 86400


def first_tick_of_day(day: int) -> int:
    return int(day * DAY / TICK)


class Walk:
    """The day's price path, computed tick by tick from 00:00 UTC. Only ever moves forward."""

    def __init__(self, day: int):
        self.day = day
        self.rng = random.Random(f"{SEED}:{day}")
        self.n = first_tick_of_day(day)          # the next tick this walk will compute
        self.prices = START.copy()
        self.last = None

    def at(self, n: int):
        """(symbol, price, qty) of tick n. Ticks between are computed too (same order, same numbers)."""
        while self.n <= n:
            symbol = SYMBOLS[self.n % len(SYMBOLS)]
            reference = START[symbol]
            step = self.rng.gauss(0, reference * 0.00008)
            qty = self.rng.randrange(1, 500)
            self.prices[symbol] = max(1.0, self.prices[symbol] + step)
            self.last = (symbol, self.prices[symbol], qty)
            self.n += 1
        return self.last


def tick_message(n: int, symbol: str, raw_price: float, qty: int) -> str:
    reference = START[symbol]
    price = round(raw_price, 2)
    spread = max(0.05, reference * 0.000004)
    tick = {
        "type": "tick",
        "simulated": True,
        "source": "dummy-generator",
        "sequence": n,
        "symbol": symbol,
        "price": price,
        "bid": round(price - spread / 2, 2),
        "ask": round(price + spread / 2, 2),
        "change_pct": round((price / reference - 1) * 100, 3),
        "last_trade_qty": qty,
        # The tick's own moment, not "now": identical on every VM.
        "time_utc": datetime.fromtimestamp(n * TICK, timezone.utc).isoformat(),
    }
    return json.dumps(tick, separators=(",", ":"))


async def main():
    conn = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
    n = int(time.time() / TICK) + 1
    started = time.monotonic()
    walk = Walk(int(n * TICK // DAY))
    walk.at(n - 1)                                # catch up from 00:00 UTC (well under a second)
    print(f"SIMULATED publisher connected to {CHANNEL}, interval={TICK}s, seed={SEED}, "
          f"starting at tick {n} (caught up in {time.monotonic() - started:.2f}s)", flush=True)
    published = 0
    try:
        while True:
            wait = n * TICK - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            elif wait < -2:
                # Far behind (the VM was frozen or the process paused): skip to now. The other VM
                # covered these ticks; publishing old ones late would only be noise.
                n = int(time.time() / TICK)
                continue
            day = int(n * TICK // DAY)
            if day != walk.day:
                walk = Walk(day)
            symbol, price, qty = walk.at(n)
            try:
                async with conn.pipeline(transaction=False) as pipe:
                    pipe.publish(CHANNEL, tick_message(n, symbol, price, qty))
                    # Expires so a stopped generator doesn't leave an old number behind.
                    pipe.set(SEQ_KEY, n, ex=30)
                    await pipe.execute()
            except (RedisConnectionError, RedisTimeoutError) as exc:
                print(f"Redis unavailable; retrying: {exc}", flush=True)
                await asyncio.sleep(0.5)
                n = int(time.time() / TICK) + 1
                continue
            published += 1
            if published % 240 == 0:
                print(f"Published tick {n}; last={symbol} {round(price, 2)}", flush=True)
            n += 1
    finally:
        await conn.aclose()


if __name__ == "__main__":
    asyncio.run(main())
