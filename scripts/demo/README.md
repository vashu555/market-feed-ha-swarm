# Live demo: watch Swarm repair things

Opens four windows on a Windows PC: a live view of each machine (Mumbai VM, Hyderabad VM, the micro VM), plus a control panel that breaks things on purpose.

**One click:** double-click `start-demo.cmd` in the repo root. It finds 64-bit PowerShell itself and checks that `scripts/.env` exists.

Or by hand:

```powershell
# 64-bit Windows PowerShell, from the repo root (needs scripts/.env filled in)
powershell -ExecutionPolicy Bypass -File scripts\demo\open-views.ps1
```

| File | What it does |
|---|---|
| `mkt-view.sh` | Read-only snapshot from one machine: managers, services, every API copy, containers on this machine, which API slots this VM's HAProxy sees UP, the live feed, recent events, NetBird peers. Redraws the whole screen every second (`loop` mode); Ctrl+C refreshes instead of closing. |
| `open-views.ps1` | Copies `mkt-view.sh` to `/var/tmp` on all three machines and opens the windows side by side. |
| `set-tunnel-token.ps1` | One-time setup: asks for the Cloudflare Tunnel token at a hidden prompt and stores it as the Swarm secret `cf_tunnel_token` (see docs/CLOUDFLARE-TUNNEL.md). |
| `control-panel.ps1` | Menu. **S** status (managers, leader, placement); **D** open the dashboards (`PUBLIC_URLS`, including https://market.<your-domain>); **1–5** stop api-3, api-1, the generator, Redis, or Hyderabad's HAProxy; **6** rolling restart; **T** stop Mumbai's Cloudflare Tunnel connector (the HTTPS name keeps working via Hyderabad); **7/8** drain or reactivate Hyderabad (a lost VM); **9/10** stop or start the voter's Docker (2 of 3 managers still form a majority). Swarm commands go to whichever manager answers first, so the panel still works if Mumbai is down. Touches only the market lab. |
| `common.ps1` | Reads `scripts/.env` and defines the SSH helpers. |
| `web/panel.py` | **Web version** of the views + control panel, in one browser page (`start-panel.cmd` in the repo root). Runs on your PC only, at http://127.0.0.1:8765 (next free port if that one is taken). Python standard library, nothing to install. Keeps one SSH connection open per machine and shows a card per machine, updated every second. Buttons: the **same set for Mumbai and for Hyderabad** (stop one API, both APIs, HAProxy, the tunnel connector, Redis, the generator; lose the VM / bring it back), plus the voter and a rolling restart. Redis and the generator run on one VM at a time, so their buttons are enabled only on the VM that has them. Losing a VM and stopping the voter ask first. |
| `web/mkt-state.sh` | The machine-readable twin of `mkt-view.sh` (same read-only checks, tab-separated). `panel.py` copies it to `/var/tmp` on each machine and streams it. |
| `web/index.html` | The page. Reads `/api/state` every second; buttons post to `/api/action`. Each VM card shows whether HAProxy uses its own APIs or the backup ones, and whether the guard has paused that VM's tunnel connector. **Freeze / Unfreeze HAProxy** simulate a hung (not crashed) HAProxy: Swarm doesn't restart it, so the guard pauses the tunnel connector and Cloudflare moves users to the other VM. |
| Trades database (web panel) | The top row shows which VM's Postgres takes trades and whether it copies synchronously; each VM card shows its own Postgres (PRIMARY / standby, read-only, receiving changes, trade count). The card also shows the **last failover** with the guard's own measurement (e.g. "0.85 s"; hover for the Swarm and label timings). Buttons: **Stop Postgres** on a VM (the primary: the standby takes over in ~1 s and trades sent meanwhile wait instead of failing, then the old one re-copies as the standby; the standby: Swarm restarts it in ~10 s with the same data), **Failover test (measured)** (stops the primary's Postgres while sending a test trade every 0.25 s for 12 s through `PUBLIC_URLS`, then reports the takeover time, trades sent/confirmed/failed, the slowest click, and whether every confirmed trade is in the new primary; asks first), **Switch the database primary** (planned move, the same steps as `scripts/pg-switchover.sh`, asks first), **Place a test trade** (one BUY NIFTY through `PUBLIC_URLS`, under the panel's own test trader id `…00ff`; shows which API and database took it). **Crash** or **Lose** the VM holding the primary to watch a real failover. The guard's database decisions (read-only, synchronous on/off, promoted, re-copy) appear in "What happened" with their time. |

**Web panel safety:** it listens on 127.0.0.1 only, never sends key paths to the browser, rejects any other Host header, and only accepts a button press carrying a random token generated at each start and embedded in the page, so another website open in your browser can't press the buttons.

Needs `MICRO_KEY`/`MICRO_HOST` in `scripts/.env`. Optional keys: `MUMBAI_NODE`, `HYDERABAD_NODE`, `MICRO_NODE` (Swarm hostnames).

Tips:

- **Maximise the windows.** The view trims itself to the window size, so a bigger window simply shows more.
- **Read "Containers ON THIS MACHINE" per window.** Redis and the generator appear only in the window of the VM they're on.
- The HAProxy section lists only the 4 API slots. HAProxy never talks to Redis.
