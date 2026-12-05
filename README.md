# HA Market Feed on Docker Swarm (Oracle Cloud: Mumbai + Hyderabad + a micro VM)

> **SIMULATED DATA ONLY. NOT an NSE feed and NOT investment advice.** All prices are made up.

A live price dashboard that keeps working, **with no visible gap**, when a container or a whole server fails.
Each VM runs its own generator and Redis; both generators compute the **same** price for the same
tick number from the clock, and the page keeps **one live connection to each VM** (market-a / market-b),
showing each tick once. Four API servers push the prices over WebSockets behind an HAProxy on each VM.
A **Trade** tab confirms a BUY/SELL once **2 of 3 order journals** (Mumbai, Hyderabad, micro-lb-2) have
saved it, then copies it into Postgres (primary + synchronous standby, failover decided by the Swarm
majority). Docker Swarm runs it all and replaces anything that dies. How it works and the crash tests:
[docs/NO-GAP.md](docs/NO-GAP.md).

To build the cluster from nothing, see [SETUP.md](SETUP.md).

## Read more

| Doc | For |
|---|---|
| [docs/NO-GAP.md](docs/NO-GAP.md) | v1.6: no gap in prices or trading when a whole VM dies (two feeds, order journals), with crash-test results |
| [docs/WRITEUP.md](docs/WRITEUP.md) | One-page overview with failure scenarios: start here |
| [docs/CONCEPTS.md](docs/CONCEPTS.md) | Docker, Swarm, NetBird, health checks and Redis, explained plainly |
| [docs/TESTS-AND-INCIDENTS.md](docs/TESTS-AND-INCIDENTS.md) | What was broken on purpose, what happened, and one real incident |
| [docs/CLOUDFLARE-TUNNEL.md](docs/CLOUDFLARE-TUNNEL.md) | One HTTPS address for both VMs: setup steps, every code change and why |
| [docs/TRADING-DB.md](docs/TRADING-DB.md) | The Trade tab's Postgres: primary + standby, how failover works without etcd, test results |
| [docs/TRADING-SYSTEM-CAPACITY.md](docs/TRADING-SYSTEM-CAPACITY.md) | Could this grow into a live options-trading system? |
| [docs/MONITORING.md](docs/MONITORING.md) | The online HA Lab Monitor (dashboard, logs, push alerts) and the PC panel's monitor |
| [docs/HA-LAB-AGENT.md](docs/HA-LAB-AGENT.md) | The lab agents: rule-based watcher, lab-doctor and load-test analyst ([agents/](agents/)) |
| [docs/explainer.html](docs/explainer.html) | The longer illustrated explainer (download and open in a browser) |
| [scripts/demo/](scripts/demo/) | Live demo: three machine views + a control panel that breaks things (terminal windows, or one web page) |

## The three machines

| Machine | Swarm role | Runs | Public IP | NetBird IP | Oracle VCN IP |
|---|---|---|---|---|---|
| **Mumbai** VM (`instance-20260319-0225`, label `region=mumbai`) | Manager (normally **Leader**) | HAProxy, api-1, api-2, its own generator + Redis + order journal, Postgres | 155.248.248.83 | 100.93.145.73 | 10.0.0.182 |
| **Hyderabad** VM (`oci-hyderabad`, label `region=hyderabad`) | Manager | HAProxy, api-3, api-4, its own generator + Redis + order journal, Postgres | 129.225.106.211 | 100.93.253.177 | 10.0.0.31 |
| **Micro VM** (`micro-lb-2`, Oracle Linux 9, x86_64, 1 GB, label `role=voter`) | Manager, **drained** | No Swarm task (it votes); one plain container: the 3rd order journal ([scripts/journal-micro.sh](scripts/journal-micro.sh)) | 130.210.102.140 | 100.93.99.47 | 10.0.0.217 |

## All addresses

| Address | What it is | Reachable from |
|---|---|---|
| **https://market.<your-domain>** | Dashboard via Cloudflare Tunnel: one name, HTTPS, served by whichever VM is alive | Internet |
| `<VM>:18080` | Each VM's HAProxy (the tunnel's target) | **Closed to the internet** ([scripts/origin-lock.sh](scripts/origin-lock.sh)); the VM itself and NetBird only |
| 130.210.102.140 | Micro VM (SSH only; it serves nothing) | Internet, SSH key required |
| `<VM>:18404` | HAProxy stats (`/stats`) and Prometheus metrics (`/metrics`) | Only on the VM itself (use an SSH tunnel) |
| 100.93.145.73 / 100.93.253.177 / 100.93.99.47 | NetBird VPN addresses. Swarm runs only on these (ports 2377, 7946, 4789). | Only machines inside the NetBird group `ha-swarm` |
| 10.0.0.182 / 10.0.0.31 / 10.0.0.217 | Oracle VCN private IPs. Mumbai and micro share one VCN; Hyderabad's is a separate network in another region. | Same VCN only |
| 10.200.0.0/16 | Swarm's address pool (`--default-addr-pool`) | Inside containers only |
| 10.200.0.0/24 | `ingress` overlay (unused: HAProxy publishes in host mode) | Inside Swarm |
| 10.200.1.0/24 | `market_data_net` (internal): generator ↔ Redis ↔ APIs | Inside containers only |
| 10.200.2.0/24 | `market_frontend_net`: HAProxy ↔ APIs | Inside containers only |
| 10.200.1.9 | Service VIP of `redis`. It stays the same when Redis moves between VMs. | Inside containers only |
| 10.200.1.16, 10.200.2.15 | Service VIPs of `market_api` (one per network) | Inside containers only |

SSH users: `ubuntu` on both VMs, `opc` on the micro VM. Keys are not in this repo. Users reach the lab only through Cloudflare: the tunnel connects outwards, so no lab port is open to the internet (port 18080 was closed on 2026-11-21 so nobody can bypass Cloudflare).

- Both VMs: Oracle Cloud, Ubuntu 24.04, ARM64, 4 CPU / 23 GB. Both also run other, unrelated production services.
- **NetBird** (a WireGuard VPN) links the three machines privately. All Swarm traffic travels over it, never over the open internet.
- **Why three managers:** Swarm only acts when a **majority** (2 of 3) agree. The micro VM is the always-on tie-breaker, so if one VM dies the other VM plus the micro VM can still make decisions. (Until 2026-11-19 a home PC did this job; it was replaced because a PC that sleeps forces re-elections when it wakes. See docs/TESTS-AND-INCIDENTS.md.)
- **Same-region caveat:** the micro VM is in Mumbai (a different fault domain from the Mumbai VM). A Mumbai **region** outage would take 2 of 3 voters, leaving Hyderabad unable to repair anything, although its running containers keep serving.
- Where Redis and the generator run is Swarm's choice and can change. Run `scripts/status.sh` to see the current placement.

```
                        Users ──► https://market.<your-domain> (Cloudflare)
                    ┌──────────── tunnel (outbound links) ────────────┐
              cloudflared (Mumbai)                       cloudflared (Hyderabad)  mode: global, 1 per VM
                    │ localhost:18080                         │ localhost:18080
     guard: pauses this connector              guard (same, on Hyderabad)     mode: global, 1 per VM
     if HAProxy here can't serve
                    │                                     │
             HAProxy (Mumbai)                     HAProxy (Hyderabad)        mode: global, 1 per VM
                    │  ╲....... backup only ..........╱ │
                    ▼   own VM's APIs first (leastconn)     ▼
              api-1   api-2                           api-3   api-4           replicas: 4, max 2 per VM
                    ╲      ╲                         ╱      ╱
                     ╲──────╲─────── Redis ─────────╱──────╱                  Pub/Sub, replicas: 1
                                       ▲
                                   generator                                  replicas: 1, 4 ticks/s
   ════════════ overlay networks (10.200.x.x) over NetBird (100.93.x.x) ════════════
   micro VM (Mumbai): 3rd manager, votes only
```

## Folder layout

| Path | What it is |
|---|---|
| [api/](api/) | FastAPI app: `/ws/market` (WebSocket prices), `/health` (checks Redis; used by HAProxy; never checks Postgres), `/whoami` (who answered; used by Swarm's container check), `/api/trades` (BUY/SELL, my trades), and the dashboard page `static/index.html` (tabs: Live prices, Trade) |
| [generator/](generator/) | The fake "exchange": publishes one price every 0.25 s to the Redis channel `market.ticks` |
| [swarm/stack.yaml](swarm/stack.yaml) | The whole system for Swarm: services, copies, placement rules, networks, health checks |
| [swarm/haproxy-swarm.cfg](swarm/haproxy-swarm.cfg) | HAProxy settings: finds APIs through Docker DNS (`tasks.market_api`), checks `/health` every 2 s, uses its own VM's APIs first and the other VM's as backup, limits each visitor to 300 requests / 10 s |
| [swarm/guard.sh](swarm/guard.sh) | The guard (one per VM): pauses that VM's tunnel connector while its HAProxy can't serve, stops Redis/the generator on a VM that has lost contact with the Swarm, and runs the Postgres failover (read-only, synchronous on/off, promote) |
| [swarm/pg-start.sh](swarm/pg-start.sh) / [swarm/pg-init.sh](swarm/pg-init.sh) | Postgres start (primary, standby, or re-copy) and first-time setup (users, `trades` table) |
| [scripts/pg-setup.sh](scripts/pg-setup.sh) | Once, before the first deploy with Postgres: 2 random secrets, label `pg-primary=yes` on Hyderabad |
| [scripts/pg-switchover.sh](scripts/pg-switchover.sh) | Move the Postgres primary to the other VM on purpose (~2 s pause, nothing lost) |
| [scripts/origin-lock.sh](scripts/origin-lock.sh) | Run once per VM: closes ports 18080/18404 to the internet, so nobody can bypass Cloudflare |
| [scripts/status.sh](scripts/status.sh) | Read-only health check of everything |
| [scripts/live-logs.sh](scripts/live-logs.sh) / [live-logs.cmd](live-logs.cmd) | Live logs from all three machines in one window: every service on both VMs, Swarm events, elections. Read-only; Ctrl+C stops |
| [scripts/db-watch.sh](scripts/db-watch.sh) / [db-watch.cmd](db-watch.cmd) | The trades databases live in three windows: PRIMARY (top-left), REPLICA (top-right), and per trade the time from commit on the primary to visible on the replica (bottom). Finds which VM is primary by itself. Read-only |
| [scripts/release.sh](scripts/release.sh) | Build once on Mumbai, copy to Hyderabad, deploy |
| [scripts/deploy.sh](scripts/deploy.sh) | Apply `stack.yaml` / HAProxy config changes without rebuilding (keeps the running version) |
| [scripts/demo/](scripts/demo/) | Live views and a control panel for demos |
| [monitoring/](monitoring/) | The online HA Lab Monitor: web app, read-only Docker gate, host stats agent, deploy scripts ([docs/MONITORING.md](docs/MONITORING.md)) |
| [agents/](agents/) | Lab agents for the PC panel: watcher (rules), lab-doctor and load-test analyst (model) |
| [cloudflare/edge-worker.js](cloudflare/edge-worker.js) | Prepared Cloudflare Worker for one public name in front of both per-VM names (not in the live path yet) |
| [docs/](docs/) | Write-up, concepts, test results |
| `scripts/.env` | Your SSH keys and IPs for the scripts (not shared; template: [scripts/env.example](scripts/env.example)) |

On both VMs the same files live in `~/market-ha/` (api, generator, swarm).

## Opening it

| What | Where |
|---|---|
| Dashboard | **https://market.<your-domain>** (either VM, automatic) |
| Which API answered | `/whoami`; refresh to see it alternate between the 2 APIs of the VM that answered |
| Is this VM's HAProxy usable | `/lb-health` returns `ok local=2 backup=2` (200) or `no-backends` (503). The guard reads it. |
| Which HAProxy answered | Response header `X-LB-Node` (browser F12 → Network), also shown on the dashboard |
| HAProxy stats | Port 18404 is closed to the internet. Tunnel it: `ssh -i <key> -L 18404:127.0.0.1:18404 ubuntu@<VM IP>`, then open http://localhost:18404/stats |

The real IPs are in `scripts/.env`. No lab port is open to the internet: 18080 and 18404 are closed by `origin-lock.sh`, and the Swarm ports travel over NetBird.

## Live demo (one click)

Double-click **`start-demo.cmd`** (or run it from any terminal). It opens a live view of each machine (Mumbai, Hyderabad, micro VM) side by side, plus a control panel to break things and watch Swarm repair them. Running it again replaces the old windows. Details: [scripts/demo/](scripts/demo/).

Prefer a browser? Double-click **`start-panel.cmd`**: the same live views and buttons on one web page, served from your PC only (http://127.0.0.1:8765). Needs Python 3, nothing to install.

## Day-to-day

Run these from Git Bash on Windows, WSL, Linux or macOS:

```bash
bash scripts/status.sh            # nodes, services, placement, public checks, image fingerprints
bash scripts/live-logs.sh         # live merged logs (add --since 10m, --all, or service names: guard tunnel ...)
bash scripts/release.sh 1.1       # ship a code change as version 1.1
bash scripts/deploy.sh            # apply stack.yaml / HAProxy config changes, same version
bash scripts/pg-switchover.sh     # move the Postgres primary to the other VM (planned)
```

On any manager (either VM, or the micro VM):

```bash
sudo docker node ls                                          # 3 managers
sudo docker service ls                                       # 4 services and their copy counts
sudo docker stack ps market --filter desired-state=running   # which container is on which VM
sudo docker service logs -f market_api                       # logs from all 4 APIs together
sudo docker service scale market_api=4                       # change the number of APIs (max 2 per VM)
```

`docker ps` on the micro VM shows nothing, because it runs no containers. Use the `service` and `stack` commands instead.

## Rules that matter

1. **Build once, copy, never build on each VM.** Separate builds give slightly different images. `release.sh` builds on Mumbai and copies the result with `docker save | docker load`.
2. **Compare images by layer fingerprint, not image ID.** Hyderabad's Docker (29.10, containerd image store) computes IDs differently from Mumbai's (29.1, overlay2), so the IDs differ even when the contents are identical. `status.sh` prints the layer fingerprints.
3. **The stack name must be `market`.** HAProxy looks up `tasks.market_api`.
4. **HAProxy config is a Swarm "config", and configs can't be changed in place.** If you edit `haproxy-swarm.cfg`, also bump its name in `stack.yaml` (now `market_haproxy_v2` → `v3`), then deploy. Same for `guard.sh` (`market_guard_v2` → `v3`), `pg-start.sh` and `pg-init.sh` (`market_pg_start_v1`, `market_pg_init_v1`).
5. **Mumbai is the main production server.** Its website owns ports 80/443. Don't restart Docker there casually: n8n, OpenSearch and others restart with it. Never power it off without stopping the crawler first.
6. **The micro VM is tiny (1 GB, 1/8 CPU).** Never run `dnf` on it (it froze the VM once), and keep it drained so Swarm never places containers there. Its only container is the 3rd order journal (`market_journal_micro`, about 10 MB, listening on its NetBird address only), started outside Swarm by `scripts/journal-micro.sh`.
7. **NetBird must be up before Docker starts.** A systemd drop-in on each VM ensures it (see SETUP.md). NetBird also adds the firewall rule that allows traffic on `wt0` each time it starts.

## What happens when something fails

| Event | What users see | What Swarm does | Status |
|---|---|---|---|
| **Since v1.6 (2026-11-28), see [docs/NO-GAP.md](docs/NO-GAP.md):** | | | |
| All market containers of one VM hang (like a dead VM) | **No missing tick** (longest gap 0.36–0.55 s); every order confirmed (219/219, 220/220) | Nothing needs to move: the other VM's feed and journals are already running | **Tested on the cloud** both VMs, 30 s each |
| Postgres primary stops | Nothing: orders are confirmed by the journals, copied into Postgres right after | The guard promotes the standby in 0.59 s | **Tested on the cloud** |
| One VM's Redis, generator or journal stops | Nothing: the other VM's identical feed / 2 other journals | Restarts it | By design |
| **Before v1.6 (history):** | | | |
| One API container stops | Up to ~6 s of occasional failed or slow requests; WebSockets on that API reconnect after 2 s | Starts a replacement on the same VM (max 2 per VM) | **Tested 2026-11-18:** replacement serving in ~10 s; 2 of 71 test requests failed |
| Generator stops | No prices for ~3 s, then prices restart from their starting values | Starts a new generator (usually on the VM with fewer Swarm containers) | **Tested 2026-11-18** (`docker stop` takes 10 s because the generator ignores SIGTERM) |
| Redis stops | No prices for 5–9 s | Restarts it, possibly on the other VM; the name `redis` keeps the same address | **Tested** (Mumbai → Hyderabad) |
| A tunnel connector stops | Nothing: Cloudflare uses the other VM's connector | Restarts it | Control panel option T |
| A whole VM dies | https://market.<your-domain> keeps working via the other VM; that VM's own IP stops answering | Moves Redis/generator if they were there; the dead VM's 2 APIs wait as Pending | **Simulated** by draining Hyderabad |
| A voter wakes after being offline | Nothing | Possible 15 s leader re-election | **Seen** 2026-11-19 with the old PC voter |
| Two of the three managers are down | Running containers keep serving, but nothing is repaired | No majority, so no decisions | Expected |
| NetBird link between the VMs breaks | Prices freeze for everyone (the generator and Redis are on different VMs) | Nothing it can fix | Expected; see "Next steps" |
| Postgres primary's VM dies or is cut off | Prices: as above. Trading: "paused" for ~30–45 s, then works on the other VM. No confirmed trade lost | The guard promotes the standby (Swarm majority decides); the old primary re-copies itself as standby when back | **Tested 2026-11-25** on a local 3-node Swarm (docs/TRADING-DB.md) |
| Postgres standby's VM dies | Trading pauses until Swarm marks that VM Down (~15–30 s), then continues on the primary alone | The guard switches the primary to asynchronous | By design (synchronous: no trade on one disk only) |

## Next steps (not done yet)

- **HAProxy:** `option redispatch` + `retries`, so a request that hits a dead API is retried on another one; prefer the APIs on the HAProxy's own VM.
- **Generator:** exit cleanly on SIGTERM, and continue from the last prices after a restart.
- **Third voter outside Mumbai** (another region or provider), so one region outage can't take 2 of 3 votes.
- **An image registry** instead of copying images through the release machine.
- **Clean up:** Hyderabad still has the old, separately built images on disk (unused).
