# No gap when a VM dies (release 1.6)

**Goal:** when a whole VM dies, users see **no gap** in prices and can keep placing orders, with each
order confirmed in under a second. The database may take a few seconds to switch over, but nobody waits for it.

## The idea

Before 1.6 there was one generator and one Redis. When their VM died, Swarm first had to notice
(13–16 s, about 45 s if it was the Leader), then start replacements: 30–50 s of frozen prices. Trades
waited for the Postgres primary, so they paused while it switched over.

Fast failover never comes from the orchestrator. It comes from **two copies already running**, so
nothing has to move:

```
                 Browser: one live connection to EACH VM
           ┌──────────── market-a.<domain> ───┐   ┌──── market-b.<domain> ─────────┐
           ▼                                   │   ▼                                │
   MUMBAI VM                                       HYDERABAD VM                  micro-lb-2
   generator (same prices as Hyderabad)            generator (same prices)
   Redis (prices)                                  Redis (prices)
   API x2 ─┐                                       API x2 ─┐
           ├── each order -> all 3 journals, confirmed when ANY 2 have it on disk ──► journal 3
   journal 1 ◄─────────────────────────────────────────► journal 2
   APIs copy journal orders -> Postgres primary ◄─ sync replication ─► Postgres standby
```

| Layer | How a dead VM is survived |
|---|---|
| **Prices** | Each VM's generator computes tick N (= UTC time / 0.25 s) from a seeded random walk that restarts at 00:00 UTC. Same seed, same image, same clock (NTP) = **identical ticks on both VMs**, with no communication. Every API listens to both Redis servers and forwards each tick number once. The page keeps a connection to each VM and shows each tick number once, from whichever arrives first. |
| **Orders** | The API writes each order to 3 small Redis "journals" at once (one per VM + one on micro-lb-2; every write fsync'd before the answer) and confirms when **2 of 3** have it. No leader, no vote: one dead journal changes nothing. The page sends the order to the freshest VM; with no answer in 0.3 s it sends the **same order id** to the other VM. Each journal keeps one copy per order id, so it can't be stored twice. |
| **Fill price** | The order carries the tick number the user saw. Both VMs have that tick, so the price is the same whichever VM takes the order. |
| **Postgres** | Each API copies journal orders into the primary (a Redis consumer group shares the work; an order is acknowledged only once Postgres has it). While Postgres switches over or is down, orders wait in the journals. After every change of primary, the last 15 minutes of orders are re-inserted (duplicates skipped), so a trade the old primary hadn't copied yet is never lost. |
| **My trades** | Postgres rows + journal orders not yet copied, merged by order id. |
| **Page reload** | A service worker keeps the last good copy of the page; a reload while a VM is dying shows it at once. |

Swarm still deploys, restarts, rolls releases and keeps secrets. It is simply no longer on the path of any switch.
The guard (v6) no longer stops Redis/the generator on a cut-off VM: two identical feeds are the design.
It still fences a cut-off Postgres primary.

## What was added

| Part | Where |
|---|---|
| Generator per VM (deterministic) | `generator/main.py`; services `generator_mumbai`, `generator_hyderabad` |
| Redis per VM | services `redis_mumbai`, `redis_hyderabad` |
| Order journals | services `journal_mumbai`, `journal_hyderabad`; `market_journal_micro` on micro-lb-2 (plain container, NetBird address only, `scripts/journal-micro.sh`); Swarm secret `journal_password` |
| API: both feeds, journals, ingester, merged My trades, CORS, status on the WebSocket | `api/app.py` |
| Page: two connections, de-duplication, resend after 0.3 s, gap counter | `api/static/index.html`, `api/static/sw.js` |
| Per-VM names | tunnels `market-feed-mumbai` / `market-feed-hyderabad`, services `vmtunnel_*` (docs/CLOUDFLARE-TUNNEL.md) |
| Backup and rollback | `scripts/backup-before-release.sh`, `scripts/rollback.sh <stamp>` |
| Removed | services `redis`, `generator` (by `scripts/lib-stack.sh` once every API runs 1.6) |

## Lab tests (local 3-node Swarm, 2026-11-28)

A browser-like client: two connections, de-duplication, an order every 0.25 s with the same resend rule
as the page. "Freeze" = `docker pause` of the whole node, like a power loss.

| Test | Prices | Orders | Database |
|---|---|---|---|
| Baseline | 100 ticks, 0 missing, gap 0.25 s | 80/80 confirmed, slowest 90 ms | all 80 in Postgres |
| Freeze Hyderabad (DB primary) 40 s | 0 missing during the freeze; 1 tick missing and a 0.51 s gap when it came back | 276/279 confirmed; slowest 1.58 s at the promotion; 3 not confirmed at the unfreeze* | Mumbai promoted 1.35 s after Swarm marked Hyderabad Down; 0 confirmed orders missing |
| Freeze Mumbai (DB primary) 40 s | 301 ticks, **0 missing**, longest gap 0.61 s | **279/279 confirmed**, slowest 889 ms | Hyderabad promoted 0.56 s after Down; all 279 in Postgres |

\* At the unfreeze, Mumbai's API timed out on all three journals at once, including its own and micro's,
which have nothing to do with Hyderabad: the whole lab machine (one WSL VM with 5.7 GB of RAM running
all three "VMs") stalled while the frozen node restarted and re-copied its database. The cloud tests
below run on separate machines.

## Cloud tests (release 1.6, live since 2026-11-28 05:21 UTC / 10:51 IST)

Same client, run from the PC through the real HTTPS names (`market-a` / `market-b` via Cloudflare), an
order every 0.25 s. "Freeze" = `docker pause` of **every** `market_*` container on that VM (HAProxy, APIs,
generator, Redis, journal, Postgres, guard, both tunnel connectors): the app on that VM hangs like a dead
VM, while Docker itself, the website and the voice services are untouched. Before testing: the two
generators published the **same 16 ticks byte for byte** (captured from each VM's Redis at once).

| Test | Prices | Orders | Database |
|---|---|---|---|
| Baseline, 40 s | 159 ticks, **0 missing**, gap 0.255 s | 140/140, typical ~110 ms (PC → Cloudflare → VM) | 140/140 in Postgres |
| **Freeze Hyderabad 30 s** (it held the DB primary) | 239 ticks, **0 missing**, longest gap 0.36 s | **219/219**, slowest 173 ms, none needed a resend | primary frozen: orders waited in the journals, all 219 in Postgres after the unfreeze |
| Stop the primary's Postgres | 180 ticks, 0 missing | 160/160, slowest 415 ms | promoted after **5.4 s** (see the fix below), 160/160 stored |
| Same, after the fix | 181 ticks, 0 missing | 160/160, slowest 164 ms | promoted after **0.59 s**. (The test script also stopped the NEW primary 3 s later: both databases down in turn, still 160/160 confirmed and stored) |
| **Freeze Mumbai 30 s** | 241 ticks, **0 missing**, longest gap 0.55 s | **220/220**; resent ones ~0.45 s*; one at 1.43 s right at the freeze** | 220/220 in Postgres |

\* This client always tries VM A (Mumbai) first and resends after 0.3 s; the page tries the VM whose
connection is alive first, so it would not wait.
\** On the server side every order on Hyderabad in that second took 19–20 ms (HAProxy log); the time was
spent between the PC and Cloudflare (this client opens a new HTTPS connection per order; a browser reuses one).

**Fix found by these tests: `wal_retrieve_retry_interval` 5 s → 200 ms** (`scripts/pg-tune.sh`, reload
only, no restart). The standby got the promote request at 14.859 and acted at 19.861: after losing its
primary it retries for WAL every 5 s by default and only acts on a promote between attempts. Earlier fast
results (0.45 s, 1.76 s) were luck in that 5 s cycle. The setting lives in `postgresql.auto.conf`, which a
re-copied standby takes over (checked: still 200 ms on Mumbai after it re-copied itself).

Not yet run on the cloud: a **real** VM crash (power off, or the control panel's "Crash" that cuts the VM
off NetBird). The freeze tests above cover what users see; a crash also makes Swarm mark the VM Down, which
the lab covers (Postgres promoted 0.56–1.35 s after Down).

## Limits

- **Two of the three VMs down at once:** prices continue from the survivor, orders pause ("the order
  journals do not answer"), because 2 safe copies are impossible.
- **Both main VMs down,** a Cloudflare outage, or the user's own internet.
- **Clocks:** both VMs must keep NTP time. A VM whose clock runs ahead can't block the other (after 1 s
  without a new tick, the page accepts lower tick numbers again), but its ticks would be the ones shown.
- **A held order at the moment of a crash** is confirmed after the 0.3 s resend; that is the minimum,
  since the page can only learn a VM is gone by noticing it didn't answer.

## Undo

`scripts/backup-before-release.sh` was run before the cloud release (backup `20261128-051758`: stack
folder, all service settings, image list, trades database dump; on both VMs and on the PC under `backups/`).
`scripts/rollback.sh 20261128-051758` waits until the journals have handed every order to Postgres,
re-deploys the 1.5 stack, and removes the 1.6-only services. The database is not touched.
