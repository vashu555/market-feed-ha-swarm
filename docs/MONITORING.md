# Monitoring: the online HA Lab Monitor and the PC panel's monitor

Two ways to watch the lab, built on the same alert engine and the same page
([scripts/demo/web/monitor.py](../scripts/demo/web/monitor.py), [monitor.html](../scripts/demo/web/monitor.html)):

| | Online monitor (`monitoring/`) | PC panel monitor (`start-panel.cmd` → `/monitor`) |
|---|---|---|
| Where it runs | A container on the Mumbai VM, behind nginx and HTTPS at `https://monitoring.<your-domain>` | Your PC only (`http://127.0.0.1:8765`, or the next free port) |
| Who can open it | Anyone with the password, from any browser | Only this PC |
| How it reads the lab | Mumbai's Docker (read-only gate), HTTP checks and host agents over NetBird | One SSH stream per VM (`mkt-state.sh`) |
| Buttons that change the lab | **None** (read-only by design) | The control panel's buttons, on the same page set |

## What it shows

- **Overview**: open problems, and per VM: Docker, containers, HAProxy health, Postgres role, CPU, memory, disk.
- **Containers**: every HA-lab container per VM with its status and a Logs button.
- **Swarm**: nodes, services (running / wanted), running tasks, container starts and stops of the last 3 minutes.
- **Logs**: one container or a whole service (all VMs), time window, line count, *show only lines with* (filtered
  on the server), *hide health checks*, auto-refresh. **Show orders** lists every BUY/SELL (`POST /api/trades`;
  201 = new order, 200 = the same order id sent again). Secrets in log lines are masked.
- **Alerts**: the history of every push summary.
- **Notifications**: this browser's push switch, the subscriber list (on/off, test, delete), and the global
  "push alerts" switch.

## Alerts

Rules are checked every 2 seconds. Every 30 seconds, one push notification gathers everything new
(**NEW: …**) and everything that recovered (**OK again: …**). Problems still open are repeated every 10 minutes.

Checked: machine unreachable, Docker down or out of the Swarm, a container restarting / unhealthy / exited,
the witness journal not answering, a tunnel connector paused by the guard, HAProxy not `ok`, disk ≥ 90 %,
memory ≥ 95 %, a node not Ready, a manager not Leader/Reachable, no Leader, a service short of replicas,
Postgres with no primary or two primaries; online also: trading paused, fewer than 3 journals answering,
a price feed down, an API without its database, the two VMs' APIs on different databases.

Push is standard Web Push (VAPID, RFC 8292; payload encrypted with aes128gcm, RFC 8291). The browser's own push
service (Google, Mozilla, Apple) carries the encrypted message. Works in Chrome, Edge, Firefox and Safari; on an
iPhone or iPad, add the page to the Home Screen first.

## Online monitor: how it is built

```
 browser ──HTTPS──► Cloudflare ──► nginx (Mumbai, :443, Let's Encrypt) ──► hamon-app (127.0.0.1:18090)
                                                                               │  GET only
                                                         hamon-dockerproxy ◄───┘  (private network, no internet)
                                                               │ docker.sock
                                                         Mumbai's Docker (Swarm manager: sees all 3 VMs)
 hamon-app ──NetBird──► each VM's HAProxy :18080 (/lb-health, /whoami)
           ──NetBird──► micro VM's witness journal :16379 (one PING)
           ──NetBird──► hamon-agent :19100 on Hyderabad and micro (CPU, memory, load, disk)
```

| File | What it is |
|---|---|
| [monitoring/server.py](../monitoring/server.py) | The web app: collects state every 2 s, login, the page and its API, logs through the Docker API |
| [monitoring/dockerproxy.py](../monitoring/dockerproxy.py) | Read-only gate: the only container with the Docker socket; allows GET on nodes, services, tasks, task logs, the container list and info; everything else gets 403 |
| [monitoring/hostagent.py](../monitoring/hostagent.py) | Host stats agent for Hyderabad and micro (NetBird address only, numbers only) |
| [monitoring/Dockerfile](../monitoring/Dockerfile) | One image (`python:3.12-slim` + `cryptography`) for the app and the gate |
| [monitoring/deploy.sh](../monitoring/deploy.sh) + [remote-install.sh](../monitoring/remote-install.sh) | Build on Mumbai, (re)create both containers, first time: nginx site + certificate |
| [monitoring/deploy-agents.sh](../monitoring/deploy-agents.sh) | Install or update the host agents |

Security: the app holds no SSH key and no Docker socket; it runs as an unprivileged user with a read-only file
system, no capabilities and a memory cap, and listens on localhost only. Login is one password (PBKDF2 hash,
600 000 rounds) with a signed, HttpOnly, Secure, SameSite=Strict session cookie (7 days); 5 wrong passwords lock
an address out for 15 minutes. Requests for any other host name are refused.

### Commands

```bash
bash monitoring/deploy.sh                 # deploy or update the online monitor (needs MONITOR_DOMAIN in scripts/.env)
bash monitoring/deploy-agents.sh          # install or update the host agents (or: ... MICRO / HYDERABAD)
# on the Mumbai VM, to set or change the password (hidden prompt; signs every browser out):
sudo docker exec -it hamon-app python /app/server.py setpass
```

State (subscribers, push key, password hash) lives in the Docker volume `hamon-state` and survives updates.

### Limits

- It runs on Mumbai: if the Mumbai VM itself goes down, it cannot send that alert. Keep the PC panel as a second watcher.
- The witness journal runs outside the Swarm, so online it is only checked for an answer; its logs are read from the PC panel.
- Postgres is shown as primary/standby (from the Swarm label); replication streaming is checked by the PC panel only.
