# Trades in Postgres: one primary, one standby, automatic failover

The dashboard has a **Trade** tab: one card per instrument with **BUY** and **SELL**. A click stores
one trade (no quantity) in Postgres. This page explains how that is kept safe when a VM fails.

> **Since release 1.6 (2026-11-28) an order is confirmed by the order journals, not by Postgres:**
> 2 of 3 small journals (Mumbai, Hyderabad, micro-lb-2) save it to disk first, and the APIs copy it into
> this Postgres right after. Users never wait for a failover described below. See [NO-GAP.md](NO-GAP.md).
> Also since 2026-11-28: `wal_retrieve_retry_interval` = 200 ms (`scripts/pg-tune.sh`), so a promotion
> takes ~0.6 s instead of up to 5.4 s.

## In one paragraph

Two Postgres servers, one per VM. The **primary** takes every trade and streams it to the
**standby** on the other VM; a trade is confirmed to the user only once it is on **both** disks.
If the primary stops, the standby is promoted the moment Swarm confirms it is gone: **about 1 s**
after a stopped Postgres, and trades sent meanwhile are retried by the API instead of failing.
Who may promote is decided by the **Swarm majority** (3 managers), so no extra coordinator (etcd,
Patroni) is needed. If a whole VM fails or is cut off, trading pauses until Swarm marks it Down
(~15–20 s, ~45 s if it was the Swarm Leader; see the tests); **the price feed never depends on Postgres**.

```
            Hyderabad VM                                   Mumbai VM
   ┌──────────────────────────┐   every change,     ┌──────────────────────────┐
   │ pg_hyderabad  PRIMARY    │ ── synchronous ───► │ pg_mumbai     STANDBY    │
   │ guard                    │                     │ guard                    │
   └──────────────────────────┘                     └──────────────────────────┘
          ▲  the 4 APIs try both names and use the one that accepts writes  ▲
   Referee: Swarm's 3 managers (Mumbai, Hyderabad, micro VM). Node label pg-primary=yes marks
   the primary's VM; only the side with 2 of 3 votes can move it.
```

## The parts

| Part | Job |
|---|---|
| [swarm/stack.yaml](../swarm/stack.yaml) `pg_hyderabad`, `pg_mumbai` | `postgres:16.15-alpine`, each pinned to its VM (its data is on that VM's disk), internal network only, 512 MB limit |
| [swarm/pg-start.sh](../swarm/pg-start.sh) | Runs on every start, before Postgres: become primary, become standby, or throw away an out-of-date copy and copy fresh from the primary (`pg_basebackup`) |
| [swarm/pg-init.sh](../swarm/pg-init.sh) | Once, on the very first start: users, the `trades` table, who may connect, settings |
| [swarm/guard.sh](../swarm/guard.sh) part 3 | Every second on each VM: allow writes, make read-only, switch synchronous on/off, promote |
| [api/app.py](../api/app.py) | `POST /api/trades`, `GET /api/trades`; finds the writable server; fills the price itself |
| [api/static/index.html](../api/static/index.html) | Trade tab: cards, BUY/SELL, "My trades", the "Trading database" status card |
| [scripts/pg-setup.sh](../scripts/pg-setup.sh) | Once, before the first deploy: 2 random secrets, label `pg-primary=yes` on Hyderabad |
| [scripts/pg-switchover.sh](../scripts/pg-switchover.sh) | Move the primary on purpose (e.g. back after a failover); ~2 s pause, nothing lost |

## The table

`trades`: `id`, `order_id` (UNIQUE), `trader_id`, `symbol`, `side`, `price`, `tick_seq`, `tick_time`,
`shown_price`, `api`, `region`, `created_at`. The API's database user may only `SELECT` and `INSERT`.

| Rule | Why |
|---|---|
| **The server sets the price**: BUY at the ask, SELL at the bid of the latest tick this API received (max 5 s old) | A price sent by the browser could be edited. The page's price is kept as `shown_price`, for comparison only |
| **`order_id` is made by the browser per click and is UNIQUE** | A double-click or a retry after a timeout (even to the other VM) returns the same trade (`200`, `"new": false`) instead of a second one |
| **The answer comes after the commit** | "My trades", read right after, always shows the new trade |
| **The page sends each click once** (until v1.5): on any failure it shows **FAILED** and never retries on its own | The **API** retries with the same `order_id` for up to 6 s while the database switches over, so a click during a failover is slower, not failed |
| `trader_id`: a random id kept in the browser | A label for "my trades", **not a login** |

## The guard's Postgres rules (its own fast loop on each VM: 0.2 s, a healthy primary 0.5 s)

| This VM's Postgres is… | And… | The guard |
|---|---|---|
| primary | the label `pg-primary` is on this VM | allows writes; **synchronous** while the standby streams |
| primary | the standby is gone **and Swarm confirms it** (its VM Down, or its task not running) | switches to **asynchronous**, so trading continues on one VM |
| primary | the standby is only unreachable (a broken link) | stays synchronous: trading pauses rather than confirming trades only one VM has |
| primary | the label is on the **other** VM | makes it read-only at once; restarts it once the other one is primary, so it re-copies as standby |
| primary | **no Swarm Leader for 5 s** (this VM is cut off) | makes it read-only (and after 20 s stops Redis/the generator, as before) |
| standby | its link to the primary drops (watched inside Postgres every 0.05 s) **and Swarm confirms** the primary is gone (its task not running, or its VM Down). No answer from Swarm = not confirmed | moves the label here, makes itself asynchronous, then **promotes** (~1 s after a stopped primary) |
| standby | the link still looks alive, but **Swarm marks the primary's VM Down** (a crashed or cut-off VM closes no connection, so Postgres itself would only notice after 60 s; asked every second) | the same: label, asynchronous, **promote** (~0.4 s after Swarm marks it Down) |
| standby | the link drops but Swarm says the primary is still running | **does not promote** (a broken link, or a restart Swarm hasn't reported yet); the link reconnects by itself |
| standby | it is not receiving changes for 60 s (it was away too long) | restarts it to copy everything again |

**Why no two primaries:** a cut-off primary is read-only after 5 s (plus the time to notice the lost
Leader), while promotion on the other side needs 30 s+. And even before that, a cut-off primary
is synchronous and cannot confirm anything without its standby.

## Tested (2026-11-25, a 3-node Swarm on Docker-in-Docker on the PC, the real stack.yaml)

Trades every 0.5 s during each test. "Lost" = confirmed to the client (HTTP 201/200) but not in the
database afterwards.

| Test | Trading paused | Confirmed trades lost | Duplicates | Two writable primaries |
|---|---|---|---|---|
| Primary's VM switched off (it was also the Swarm Leader) | ~44 s | 0 of 219 | 0 | no |
| It comes back | re-copied itself (46 MB) and was a synchronous standby again ~26 s after starting | 0 | 0 | no |
| Planned switchover (`pg-switchover.sh`) | ~2 s | 0 | 0 | no |
| Primary's VM cut off the network | ~27 s on the other VM | 0 of 280 | 0 | 0 s (read-only 13 s after the cut) |
| Primary's VM cut off, its own users still sending trades into it | ~30 s on the other VM; the cut-off side confirmed **0** | 0 of 193 | 0 | 0 s |
| Same, and that VM was **also the Swarm Leader** | ~44 s on the other VM; the cut-off side confirmed **0** | 0 of 156 | 0 | 0 s (read-only 26 s after the cut, promotion on the other side at 45 s) |

The prices also paused in the first test because the generator was on the switched-off VM
(a Swarm move, unrelated to Postgres).

**Bug found by these tests and fixed:** after a network cut, the "Trading database" card kept
flipping between "Paused" and "pg_mumbai" every few seconds. One of the 4 APIs (api-1) answered
`trading: false` for good: its 2-second status check was waiting for a database connection from a
pool that a failing trade had just closed, and that wait had no time limit. Trades through api-1
still worked (tested: saved in 0.2 s); only its status was stuck. Now every status check is limited
to 5 s, borrowing a connection to 3 s, and a stored trade also marks trading as live. Repeated
test: all 4 APIs report the new primary after the cut.

### Repeated 2026-11-26 with promotion after 5 s instead of 30 s (`market_guard_v3`)

| Test | Primary promoted after | Trading back after | Confirmed trades lost | Duplicates | Two writable primaries |
|---|---|---|---|---|---|
| Primary's VM switched off | 13 s | ~13–22 s | 0 of 263 | 0 | no |
| It comes back | re-copied itself as standby | – | 0 | 0 | no |
| Planned switchover | – | ~2 s | 0 | 0 | no |
| Primary's VM cut off the network | 12 s | ~12 s | 0 | 0 | 0 s |
| Primary's VM cut off, its own users still sending trades into it (it was the Swarm Leader) | 44 s | ~45–53 s | 0 of 137 | 0 | 0 s |
| Primary's VM cut off, also the Swarm Leader | 42 s | ~42–51 s | 0 of 157 | 0 | 0 s |
| **"Stop Postgres" on the primary** (a restart) | 7 s: **now a failover**; the old primary re-copied as standby | ~7 s | 0 of 118 | 0 | no |

"Trading back after" ranges: the test loop sends one trade at a time, and one trade sent at the
wrong moment waits up to 6 s for an answer. **When the lost VM was also the Swarm Leader, 5 s gains
almost nothing:** Swarm first elects a new Leader and then needs ~30–40 s to mark the lost VM Down,
and the guard never promotes before Swarm agrees (that rule is what keeps one primary).

The prices also paused in the first test because the generator was on the switched-off VM
(a Swarm move, unrelated to Postgres).

**Bug found by these tests and fixed:** after a network cut, the "Trading database" card kept
flipping between "Paused" and "pg_mumbai" every few seconds. One of the 4 APIs (api-1) answered
`trading: false` for good: its 2-second status check was waiting for a database connection from a
pool that a failing trade had just closed, and that wait had no time limit. Trades through api-1
still worked (tested: saved in 0.2 s); only its status was stuck. Now every status check is limited
to 5 s, borrowing a connection to 3 s, and a stored trade also marks trading as live. Repeated
test: all 4 APIs report the new primary after the cut.

### 2026-11-27: promotion the moment Swarm confirms (`market_guard_v4` + API 1.4)

Why "Stop Postgres" still took 10–15 s with v3 (read from the cloud logs): the guard waited 5 s on
purpose; each of its checks then took 5 s, not 1 s, because looking up the name of a stopped
container hangs ~5–10 s on the VMs (Docker's DNS answers SERVFAIL on the internal network and the
Alpine resolver keeps retrying); `pg_promote` itself waited 3.4 s for Postgres's replication
client, stuck in that same lookup; and the APIs checked every 2 s, trying the dead server first.
The promotion itself took 0.1 s. v4 removes the wait (Swarm's confirmation is the proof), watches
the replication link inside Postgres, never looks up the dead name before promoting, and the APIs
ask both servers at once every 0.5 s and retry a trade instead of failing it.

Lab (3-node Swarm on Docker-in-Docker), a trade every 0.2 s:

| Test | Primary writable again | Trades failed | Slowest click | Confirmed trades lost / duplicates |
|---|---|---|---|---|
| "Stop Postgres" on the primary (Hyderabad) | 0.81–1.06 s after its link dropped (Swarm confirmed at ~0.35 s, label moved at ~0.42 s) | 0 of 75 | 2.2 s | 0 / 0 |
| Same, the other way (Mumbai) | 0.90 s | 0 of 74 | 1.0 s | 0 / 0 |
| "Stop Postgres" on the standby | – (the primary goes asynchronous) | 0 of 74 | 0.54 s | 0 / 0 |
| Replication link cut 4 times while the primary runs | **not promoted** (Swarm: still running); the link reconnected by itself | – | – | – |

The old primary re-copied itself and was a synchronous standby again ~8 s after the stop.

### 2026-11-27: a crashed VM (`market_guard_v5` + API 1.5, live on the cloud since 16:53 IST)

**Found on the cloud with v4:** "Crash Hyderabad" (the panel) while Hyderabad held the primary:
Mumbai promoted only **65 s** later. A crashed VM closes no connection, so Mumbai's Postgres kept
its replication link "streaming" until its own 60 s timeout (`wal_receiver_timeout`), and v4 waited
for that before asking Swarm, although Swarm had marked Hyderabad Down long before. Then
`pg_promote` waited another 5 s for the restarted replication client, stuck in the slow name lookup.
(v3 noticed this case sooner: it asked `pg_isready` every second.)
**v5:** while the link looks alive, the standby also asks Swarm every second whether the primary's
VM is Down, and promotes at once if it is (the same rule: the Swarm majority must confirm).

Lab, the primary's whole node frozen (`docker pause`: no process exits, no connection closes, as
when a VM loses power), a trade every 0.25 s to the other node:

| | v4 (cloud, 16:24 IST) | v5 (lab) |
|---|---|---|
| Swarm marks the VM Down | (before the promotion; not measured) | 16.3 s after the freeze |
| Primary promoted | **65 s** after the crash | **17 s** after the freeze (0.43 s after Swarm said Down) |
| Confirmed trades lost / duplicates | 0 / 0 | 0 of 192 / 0 |

Trades sent during those ~17 s waited 6 s each and then failed with "Trading paused" (a VM outage
lasts longer than the API's 6 s retry), and some failed with "No live price" because Redis was on
the frozen node too (prices return when Swarm starts Redis on the survivor, unrelated to Postgres).
The frozen node rejoined after it was unfrozen and re-copied itself as a synchronous standby.

### 2026-11-27: audit of the cloud tests at 16:14–16:30 IST (found three problems)

| IST | What was pressed | What happened |
|---|---|---|
| 16:14:56, 16:21:04 | Stop Postgres on the primary | Failover in 1.76 s each time; old primary re-copied as standby within ~9 s |
| 16:21:35–16:22:34 | **Crash Mumbai** (the standby) | **Trades took ~2 s each and were confirmed with only ONE copy** (problem 1) |
| 16:24:36 | **Crash Hyderabad** (the primary) | Mumbai promoted after **65 s** (problem 2, fixed in v5 above) |
| 16:27:08 | Bring Hyderabad back | Network back at once, but **no Swarm Leader seen from Hyderabad until 16:29:03**; the panel said "Docker is not answering" (problem 3) |
| 16:29:22, 16:29:37 | Stop Postgres on Mumbai, then on Hyderabad | Failovers in 0.41 s and 0.91 s |

**1. Single-copy confirmations while the standby's VM was crashed.** A crashed standby closes no
connection, so the primary kept treating it as "streaming" for 60 s (`wal_sender_timeout`) and each
commit waited for its copy. The API cut that wait short after 2 s (its query time limit); Postgres
had already committed the trade locally ("canceling wait for synchronous replication … already
committed locally", 8 times); the API's retry found the stored row and confirmed it. So 8 trades
were confirmed while on Hyderabad only. None was lost: Mumbai came back and caught up, and all 8
are in today's primary. **Fixed:**
- API: no early time limit on the INSERT; a trade found already stored is confirmed only when
  `trade_copy_safe()` says the standby has it (or the primary is deliberately asynchronous); a trade
  that may be stored but is not confirmed answers "Not confirmed … may still appear in My trades",
  never "try again" (a new click would be a second trade).
- Guard (primary side): when Swarm marks the standby's VM Down, go asynchronous at once instead of
  waiting 60 s for the dead link to time out.
- `trade_copy_safe()`: a function owned by the superuser (the API's user can't read replication
  status), added by `scripts/pg-migrate-copy-check.sh`.

Lab, the standby's node frozen, a trade every 0.25 s to the primary:

| | Before (cloud) | After (lab) |
|---|---|---|
| Trades confirmed with one copy only | 8 (each after ~2 s) | **0** |
| Trading back to normal | after 60 s (`wal_sender_timeout`) | after 13 s (Swarm marked the VM Down) |
| Trades sent meanwhile | confirmed (unsafely) | waited up to 6 s, answered "Not confirmed"; stored, and shown in My trades once the primary went asynchronous |

**3. A VM back from a network cut rejoined the Swarm only after ~2 min.** While cut off,
Hyderabad's Docker kept calling Leader elections (term 208 → 226); after the cut the others ignored
it until the Leader stepped down and a fresh election ran (16:28:46, new Leader at 16:29:03: about
17 s with no Leader for the whole cluster; trading continued). Docker itself was running the whole
time; the panel now says "rejoining the Swarm" instead of "Docker is not answering". A real power
loss does not do this (a switched-off VM calls no elections); a network cut does.

## Honest limits

- **A stopped or crashed Postgres primary is replaced in ~1 s.** Not milliseconds: Swarm must first see the container exit (~0.35 s), the label move is a vote of the 3 managers, and Postgres needs ~0.1–0.5 s to promote.
- **Trading pauses ~15–20 s** when the primary's whole VM fails or is cut off (with `market_guard_v5`; v4 took ~65 s), but **~45–50 s if that VM was also the Swarm Leader** (Swarm must first elect a new Leader and mark the VM Down). Promoting sooner, without Swarm's word, is how two primaries happen.
- **A manager that was cut off can take ~2 min to rejoin** after its network returns (seen on the cloud 2026-11-27: while cut off it kept calling elections, and the others ignored it until a fresh election). Trading is not affected: the other VM is the primary meanwhile.
- **If the standby's VM dies, trading pauses until Swarm marks it Down** (~15–30 s): until then the
  primary waits for it (synchronous). That is the price of "no confirmed trade is ever lost".
- **Each trade waits for the other VM** (one Mumbai ↔ Hyderabad round trip, tens of ms).
- **No automatic switch back** after a failover: run `scripts/pg-switchover.sh`.
- **A re-copy keeps the previous copy once** (`pgdata.old`, ~50 MB now) on that VM's disk.
- **Both VMs down at once:** the one that held the label must come back first; the other waits.
- **No backups yet.** A nightly `pg_dump` is the next step. Replication is not a backup: a bad
  `DELETE` would be copied too (the API's user can't delete, which helps).
- Each trade is a request, so it counts towards the 300 requests / 10 s per visitor limit.
