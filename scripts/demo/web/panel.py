#!/usr/bin/env python3
"""Web control panel for the market lab: the PowerShell control panel and the 3 live views, in one browser page.

    python scripts/demo/web/panel.py          (or double-click start-panel.cmd in the repo root)

Runs on YOUR PC only, at http://127.0.0.1:8765 (or the next free port). Python standard library only, nothing to install.
- Reads scripts/.env (SSH keys and hosts), exactly like control-panel.ps1. Key paths never reach the browser.
- Keeps one SSH connection open per machine, streaming mkt-state.sh frames (read-only) once a second.
- The buttons run the same commands as control-panel.ps1, over SSH. Only the market lab is touched.
Safety: listens on 127.0.0.1 only; rejects other Host headers (DNS rebinding) and button presses that
don't carry the per-run token embedded in the page (so no other website can press the buttons).
"""
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV_FILE = HERE.parent.parent / ".env"
PORT = int(os.environ.get("PANEL_PORT", "8765"))  # first free port from here is used
TOKEN = secrets.token_urlsafe(24)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------- settings (scripts/.env) ----------
def load_env():
    if not ENV_FILE.exists():
        sys.exit("Missing scripts/.env - copy scripts/env.example and fill it in.")
    cfg = {}
    for line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
        m = re.match(r"^\s*([A-Z_]+)=(.*)$", line)
        if m:
            cfg[m.group(1)] = m.group(2).strip().strip('"')
    return cfg


def win_path(p):
    # Git-Bash style /c/Windows/... -> C:/Windows/...
    m = re.match(r"^/([a-zA-Z])/(.*)$", p or "")
    return f"{m.group(1).upper()}:/{m.group(2)}" if m else p


cfg = load_env()
SSH = next((p for p in (win_path(cfg.get("SSH_BIN")),
                        os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe"),
                        shutil.which("ssh")) if p and os.path.exists(p)), None)
if not SSH:
    sys.exit("ssh.exe not found (set SSH_BIN in scripts/.env).")

MACHINES = [  # id, display name, Swarm hostname, .env prefix
    {"id": "mumbai",    "name": "Mumbai VM",    "node": cfg.get("MUMBAI_NODE") or "instance-20260319-0225", "pfx": "MUMBAI"},
    {"id": "hyderabad", "name": "Hyderabad VM", "node": cfg.get("HYDERABAD_NODE") or "oci-hyderabad",         "pfx": "HYDERABAD"},
    {"id": "micro",     "name": "Micro VM",     "node": cfg.get("MICRO_NODE") or "micro-lb-2",                "pfx": "MICRO"},
]
for m in MACHINES:
    m["key"], m["host"] = cfg.get(m["pfx"] + "_KEY"), cfg.get(m["pfx"] + "_HOST")
    if not (m["key"] and m["host"]):
        sys.exit(f"{m['pfx']}_KEY / {m['pfx']}_HOST missing in scripts/.env")
BY_ID = {m["id"]: m for m in MACHINES}
BY_NODE = {m["node"]: m for m in MACHINES}
MUM, HYD, MIC = BY_ID["mumbai"], BY_ID["hyderabad"], BY_ID["micro"]


# ---------- SSH ----------
def ssh_args(m, cmd, keepalive=False):
    a = [SSH, "-i", m["key"], "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    if keepalive:  # notice a dead link within ~15 s
        a += ["-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3"]
    return a + [m["host"], cmd]


def run(m, cmd, timeout=60):
    try:
        p = subprocess.run(ssh_args(m, cmd), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, creationflags=NO_WINDOW)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, f"no answer from {m['name']} within {timeout} s"


# ---------- live state: one streaming SSH per machine ----------
STATE = {m["id"]: {"link": "connecting", "frame": None, "at": 0} for m in MACHINES}
STATE_LOCK = threading.Lock()
CHILDREN = []
STATE_SCRIPT = (HERE / "mkt-state.sh").read_bytes().replace(b"\r", b"")
CRASH_SCRIPT = (HERE / "mkt-crash.sh").read_bytes().replace(b"\r", b"")


def short_name(n):
    # market_api.3.xyz -> api-3 ; market_haproxy.<node>.<task> -> haproxy
    m = re.match(r"^market_([a-z]+)\.(\d+)\.", n + ".")
    if m:
        return f"{m.group(1)}-{m.group(2)}" if m.group(1) == "api" else m.group(1)
    m = re.match(r"^market_([a-z]+)", n)
    return m.group(1) if m else n


def parse(lines):
    f = {"nodes": [], "services": [], "tasks": [], "containers": [], "slots": [], "events": [],
         "tunnel": None, "tunnel_paused": False, "lb": "", "feed": None, "peers": "", "host": "",
         "region": "", "ts": 0, "crashed": False, "pg": None, "pg_label": "", "glog": [], "docker": None}
    for line in lines:
        p = line.split("\t")
        k = p[0]
        try:
            if k == "me":
                f["host"], f["region"], f["ts"] = p[1], p[2], int(p[3] or 0)
            elif k == "docker":
                f["docker"] = p[1]      # Swarm state as Docker reports it; "" = Docker not answering
            elif k == "node":
                f["nodes"].append({"host": p[1], "status": p[2], "avail": p[3], "manager": p[4], "self": p[5] == "true"})
            elif k == "svc":
                f["services"].append({"name": p[1].replace("market_", ""), "mode": p[2],
                                      "replicas": p[3].split(" ")[0]})
            elif k == "task":
                f["tasks"].append({"name": short_name(p[1]), "node": p[2], "state": p[3]})
            elif k == "ctr":
                f["containers"].append({"name": short_name(p[1]), "status": p[2]})
            elif k == "slot":
                # pool: api_local (this VM's APIs, used first) or api_remote (the other VM's, backup)
                f["slots"].append({"name": p[1], "status": p[2], "pool": p[3] if len(p) > 3 else ""})
            elif k == "lb":
                f["lb"] = p[1]          # /lb-health body, e.g. "ok local=2 backup=2"
            elif k == "tunnel":
                f["tunnel"] = int(p[1] or 0)
            elif k == "tunnelpaused":
                f["tunnel_paused"] = True   # the guard paused it: this VM's HAProxy can't serve
            elif k == "feed":
                body = json.loads(p[2]) if len(p) > 2 and p[2].startswith("{") else None
                f["feed"] = {"lb": p[1], "api": body.get("served_by"), "region": body.get("region"),
                             "tick": body.get("last_market_sequence_here")} if body else None
            elif k == "ev":
                f["events"].append({"t": int(p[1]), "action": p[2], "name": short_name(p[3])})
            elif k == "peers":
                f["peers"] = p[1]
            elif k == "crashed":
                f["crashed"] = True
            elif k == "pg":
                # This VM's Postgres: role, read-only, synchronous_standby_names ('*' = waits for the
                # standby on every trade), standbys streaming from it, trade count, WAL receiver status.
                g = p + [""] * 8
                f["pg"] = {"name": g[1].replace("market_", ""), "role": g[2], "ro": g[3], "sync": g[4],
                           "streaming": int(g[5] or 0), "trades": int(g[6] or 0) if g[6].isdigit() else None,
                           "recv": g[7]}
            elif k == "pglabel":
                f["pg_label"] = p[1]       # Swarm hostname of the VM holding pg-primary=yes
            elif k == "glog":
                f["glog"].append(p[1])     # a guard log line about the database
        except (IndexError, ValueError):
            pass
    f["containers"].sort(key=lambda c: c["name"])
    f["tasks"].sort(key=lambda c: c["name"])
    return f


def copy_script(m):
    """Copy mkt-state.sh and mkt-crash.sh to /var/tmp on the machine (fed through ssh's stdin)."""
    ok = True
    for name, data in (("mkt-state.sh", STATE_SCRIPT), ("mkt-crash.sh", CRASH_SCRIPT)):
        try:
            p = subprocess.run(ssh_args(m, f"cat > /var/tmp/{name}.new && mv /var/tmp/{name}.new /var/tmp/{name}"),
                               input=data, capture_output=True, timeout=20, creationflags=NO_WINDOW)
            ok = ok and p.returncode == 0
        except subprocess.TimeoutExpired:
            ok = False
    return ok


def watch(m):
    sid = m["id"]
    while True:
        # (Re)copy the state script each time we connect: cheap, and always the current version.
        if copy_script(m):
            try:
                p = subprocess.Popen(ssh_args(m, "sudo bash /var/tmp/mkt-state.sh loop", keepalive=True),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
                CHILDREN.append(p)
                buf = []
                for line in p.stdout:
                    line = line.rstrip("\r\n")
                    if line == "@@END":
                        frame = parse(buf)
                        with STATE_LOCK:
                            STATE[sid].update(link="live", frame=frame, at=time.time())
                        note_guard(m, frame["glog"])
                        buf = []
                    else:
                        buf.append(line)
                p.wait()
                CHILDREN.remove(p)
            except OSError:
                pass
        with STATE_LOCK:
            STATE[sid]["link"] = "reconnecting"
        time.sleep(3)


# ---------- actions (same commands as control-panel.ps1) ----------
LOG = []           # newest last
RUNNING = set()
LOG_LOCK = threading.Lock()


def log(entry):
    with LOG_LOCK:
        LOG.append(entry)
        del LOG[:-60]


# The guard's database decisions, copied into "What happened" once each. Every frame repeats the
# last 2 minutes of them, so each line is remembered (per VM) for 10 minutes and skipped when seen again.
GUARD_SEEN = {}
GUARD_LOCK = threading.Lock()   # the three machine watchers call note_guard at the same time
GUARD_LINE = re.compile(r"^(\d\d):(\d\d):(\d\d) guard\[[^\]]*\] (.*)$")
# The guard's promotion line (swarm/guard.sh, market_guard_v4), with its own timings:
#   PROMOTED: ... new primary, 850 ms after the link to pg_hyderabad dropped (<why>; Swarm confirmed at 350 ms, label moved at 420 ms)
#   PROMOTED: ... new primary, 400 ms after Swarm marked pg_hyderabad's VM Down (<why>; ...)     (v5, a crashed VM)
PROMOTED = re.compile(r"PROMOTED: .*?(\d+) ms after .*?(pg_[a-z]+).*? \((.*); "
                      r"Swarm confirmed at (\d+) ms, label moved at (\d+) ms\)")
LAST_FAILOVER = None   # the latest promotion a guard reported, shown on the "Trades database" card


def note_guard(m, lines):
    with GUARD_LOCK:
        _note_guard(m, lines)


def _note_guard(m, lines):
    global LAST_FAILOVER
    now = time.time()
    for line in lines:
        key = (m["id"], line)
        if key in GUARD_SEEN:
            continue
        GUARD_SEEN[key] = now
        g = GUARD_LINE.match(line)
        if not g:
            continue
        # The guard logs UTC hh:mm:ss: today's date, or yesterday's just after midnight.
        day = now - now % 86400
        t = day + int(g.group(1)) * 3600 + int(g.group(2)) * 60 + int(g.group(3))
        if t > now + 300:
            t -= 86400
        log({"id": "guard", "label": f"Guard on {m['name']}", "start": t, "end": t, "status": "guard",
             "out": g.group(4)})
        p = PROMOTED.search(g.group(4))
        if p and (not LAST_FAILOVER or t >= LAST_FAILOVER["t"]):
            LAST_FAILOVER = {"vm": m["name"], "t": t, "seen": now, "ms": int(p.group(1)), "old": p.group(2),
                             "why": p.group(3), "swarm_ms": int(p.group(4)), "label_ms": int(p.group(5))}
    for key in [k for k, seen in GUARD_SEEN.items() if now - seen > 600]:
        del GUARD_SEEN[key]


def mgr(cmd):
    """Run a Swarm command on whichever manager answers first (Mumbai, Hyderabad, micro VM)."""
    for m in (MUM, HYD, MIC):
        rc, out = run(m, f"sudo docker node ls -q >/dev/null 2>&1 && {cmd}", timeout=40)
        if rc == 0:
            return True, out
    return False, "No manager answered (is a majority down?)"


def stop_on(machine, svc, label, count=1):
    """Stop `count` running containers of one market service on one VM (0 = all of them there).
    Only containers named market_<svc>.* are matched, so nothing outside the lab is touched.
    Swarm notices and starts replacements by itself."""
    pick = f"head -{count}" if count else "cat"
    cmd = (f"ids=$(sudo docker ps -q -f name=market_{svc}. | {pick}); "
           f"[ -n \"$ids\" ] && sudo docker stop -t 3 $ids >/dev/null && echo $ids | wc -w")
    rc, out = run(machine, cmd)
    if rc == 0 and out.strip().isdigit():
        return True, f"Stopped {label} on {machine['name']}. Swarm will start a replacement."
    return False, f"{label[0].upper() + label[1:]} is not running on {machine['name']} right now."


# The same set of buttons for each VM: "<what>:<vm id>". Since v1.6 every VM runs its own Redis,
# generator and order journal (market_redis_<vm>, ...); "market_redis." matches only that VM's copy.
ACTIONS = {}
for _vm, _other in ((MUM, HYD), (HYD, MUM)):
    _s, _o, _v = _vm["name"].replace(" VM", ""), _other["name"].replace(" VM", ""), _vm["id"]
    ACTIONS.update({
        f"api:{_v}":       (f"{_s}: stop one API", lambda vm=_vm: stop_on(vm, "api", "one API", 1)),
        f"apis:{_v}":      (f"{_s}: stop both APIs", lambda vm=_vm: stop_on(vm, "api", "both APIs", 0)),
        f"haproxy:{_v}":   (f"{_s}: stop HAProxy", lambda vm=_vm: stop_on(vm, "haproxy", "HAProxy")),
        # Freeze = a hung HAProxy: the process exists but answers nothing, so Swarm does NOT restart it.
        # This is the case the guard exists for (it pauses this VM's tunnel connector).
        f"freeze:{_v}":    (f"{_s}: freeze HAProxy", lambda vm=_vm, s=_s: run_ok(vm,
            "ids=$(sudo docker ps -q -f name=market_haproxy. -f status=running); "
            "[ -n \"$ids\" ] && sudo docker pause $ids >/dev/null && "
            f"echo HAProxy on {s} frozen: it answers nothing now. In about 10 s the guard pauses the tunnel connector on {s} "
            "|| { echo HAProxy is not running there, or is already frozen; exit 1; }")),
        f"unfreeze:{_v}":  (f"{_s}: unfreeze HAProxy", lambda vm=_vm, s=_s: run_ok(vm,
            "ids=$(sudo docker ps -q -f name=market_haproxy. -f status=paused); "
            "[ -n \"$ids\" ] && sudo docker unpause $ids >/dev/null && "
            f"echo HAProxy on {s} answers again. The guard resumes the tunnel connector within a few seconds "
            "|| { echo HAProxy on that VM is not frozen; exit 1; }")),
        f"tunnel:{_v}":    (f"{_s}: stop the tunnel connector", lambda vm=_vm: stop_on(vm, "tunnel", "the tunnel connector")),
        f"redis:{_v}":     (f"{_s}: stop Redis", lambda vm=_vm: stop_on(vm, "redis", "Redis")),
        f"generator:{_v}": (f"{_s}: stop the price generator", lambda vm=_vm: stop_on(vm, "generator", "the price generator")),
        f"journal:{_v}":   (f"{_s}: stop the order journal", lambda vm=_vm: stop_on(vm, "journal", "the order journal")),
        f"drain:{_v}":     (f"Lose {_s}", lambda vm=_vm, s=_s, o=_o: mgr(
            f"sudo docker node update --availability drain {vm['node']} >/dev/null && "
            f"echo {s} drained: its market containers move to {o}")),
        f"activate:{_v}":  (f"Bring {_s} back", lambda vm=_vm, s=_s: mgr(
            f"sudo docker node update --availability active {vm['node']} >/dev/null && echo {s} active again")),
    })
# ---- "Crash a VM" for the lab only (mkt-crash.sh) ----
# Cuts the VM off from the other Swarm machines on NetBird and stops its market_* containers.
# Docker keeps running, so nothing else on the VM is touched (website, OpenSearch, n8n, voice services).
def crash_vm(vm, other):
    # Never leave the Swarm without a majority: only one VM crashed at a time, and the voter must be up.
    if run(other, "sudo bash /var/tmp/mkt-crash.sh status")[1].strip() == "crashed":
        return False, f"{other['name']} is already crashed. Bring it back first (two down = no majority)."
    if run(MIC, "systemctl is-active --quiet docker")[0] != 0:
        return False, "The voter (micro VM) is stopped. Start it first, or the Swarm would lose its majority."
    rc, out = run(vm, "sudo bash /var/tmp/mkt-crash.sh crash", timeout=60)
    return rc == 0, out


def uncrash_vm(vm):
    rc, out = run(vm, "sudo bash /var/tmp/mkt-crash.sh restore", timeout=60)
    return rc == 0, out


def voter_off():
    # Same rule as crash_vm: never take the second of three managers away.
    for vm in (MUM, HYD):
        if run(vm, "sudo bash /var/tmp/mkt-crash.sh status")[1].strip() == "crashed":
            return False, f"{vm['name']} is crashed right now. Stopping the voter too would leave 1 of 3 managers: no Leader, no repairs. Bring {vm['name'].replace(' VM', '')} back first."
    return run_ok(MIC, "sudo systemctl stop docker && echo Voter Docker stopped: 2 of 3 managers left, still a majority")


for _vm, _other in ((MUM, HYD), (HYD, MUM)):
    _s, _v = _vm["name"].replace(" VM", ""), _vm["id"]
    ACTIONS[f"crash:{_v}"] = (f"Crash {_s} (lab only)", lambda vm=_vm, o=_other: crash_vm(vm, o))
    ACTIONS[f"uncrash:{_v}"] = (f"Bring {_s} back from the crash", lambda vm=_vm: uncrash_vm(vm))

# ---- Trades database (Postgres: pg_mumbai / pg_hyderabad) ----
def pg_sql(vm, sql, timeout=20, db="postgres"):
    """Run one SQL statement in this VM's Postgres container, as its superuser over the local socket."""
    rc, out = run(vm, f"c=$(sudo docker ps -q --filter name=market_pg_{vm['id']} | head -1); "
                      f"[ -n \"$c\" ] && sudo docker exec -u postgres $c psql -XAtq -d {db} -c \"{sql}\"", timeout)
    return out.strip() if rc == 0 else ""


def pg_stop(vm):
    ok, out = stop_on(vm, f"pg_{vm['id']}", "Postgres")
    if ok:
        out += (" If it was the PRIMARY, the other VM takes over within about 1 s (a failover; trades sent "
                "meanwhile wait a moment instead of failing) and this one re-copies as the standby; if it was "
                "the standby, trading goes on, and Swarm restarts it in about 10 s with the same data.")
    return ok, out


def pg_roles():
    """Who holds the Swarm label pg-primary: (primary VM, standby VM, node rows), or (None, error text, None)."""
    for vm in (MUM, HYD):
        if run(vm, "sudo bash /var/tmp/mkt-crash.sh status")[1].strip() == "crashed":
            return None, f"{vm['name']} is crashed right now. Bring it back first.", None
    ok, out = mgr("sudo docker node ls -q | xargs sudo docker node inspect --format "
                  "'{{index .Spec.Labels \"region\"}} {{.ID}} {{index .Spec.Labels \"pg-primary\"}}'")
    if not ok:
        return None, out, None
    rows = [r.split() for r in out.splitlines() if r.strip()]
    holder = [r for r in rows if len(r) == 3 and r[2] == "yes"]
    if len(holder) != 1 or holder[0][0] not in ("mumbai", "hyderabad"):
        return None, "No VM (or more than one) holds the label pg-primary. Fix that first.", None
    frm = BY_ID[holder[0][0]]
    return frm, HYD if frm is MUM else MUM, rows


def pg_switchover():
    """Planned move of the primary to the other VM: the same steps as scripts/pg-switchover.sh."""
    frm, to, rows = pg_roles()
    if frm is None:
        return False, to
    holder = [r for r in rows if len(r) == 3 and r[2] == "yes"]
    to_id = next((r[1] for r in rows if r and r[0] == to["id"]), None)
    if pg_sql(to, "select pg_is_in_recovery()") != "t":
        return False, f"Postgres on {to['name']} is not a running standby; not switching."
    steps = [f"Switching the primary: {frm['name']} -> {to['name']}"]
    # 1. The label moves; the guard on the old primary's VM makes it read-only within ~1 s.
    ok, out = mgr(f"sudo docker node update --label-rm pg-primary {holder[0][1]} >/dev/null && "
                  f"sudo docker node update --label-add pg-primary=yes {to_id} >/dev/null && echo moved")
    if not ok:
        return False, f"Could not move the label: {out}"
    for _ in range(20):
        if pg_sql(frm, "show default_transaction_read_only") == "on":
            break
        time.sleep(1)
    else:
        mgr(f"sudo docker node update --label-rm pg-primary {to_id} >/dev/null && "
            f"sudo docker node update --label-add pg-primary=yes {holder[0][1]} >/dev/null")
        return False, f"The guard on {frm['name']} did not make its Postgres read-only. Label moved back; nothing changed."
    steps.append(f"1. Label moved; {frm['name']}'s Postgres is read-only (the guard did it)")
    # 2. Wait until the standby has every last change.
    lsn = pg_sql(frm, "select pg_current_wal_lsn()")
    for _ in range(30):
        if lsn and pg_sql(to, f"select pg_last_wal_replay_lsn() >= '{lsn}'::pg_lsn") == "t":
            break
        time.sleep(1)
    else:
        return False, "\n".join(steps + [f"The standby did not catch up to {lsn} in 30 s. Not promoted; check before retrying."])
    steps.append(f"2. {to['name']}'s standby has every change (up to {lsn})")
    # 3. Promote; 4. restart the old primary, which copies the new primary's data and becomes the standby.
    if pg_sql(to, "select pg_promote(true, 30)", 45) != "t":
        return False, "\n".join(steps + ["Promotion failed."])
    steps.append(f"3. {to['name']}'s Postgres is the primary now")
    mgr(f"sudo docker service update --force --detach market_pg_{frm['id']} >/dev/null")
    steps.append(f"4. {frm['name']}'s Postgres restarts and re-copies itself as the standby (a few seconds)")
    return True, "\n".join(steps)


PANEL_TRADER = "00000000-0000-4000-8000-0000000000ff"   # the panel's own "browser": test trades only


def post_trade(base, order_id, timeout=10):
    """One BUY NIFTY through the public site, exactly like a browser click: (True, trade) or (False, why)."""
    body = json.dumps({"order_id": order_id, "symbol": "NIFTY", "side": "BUY"}).encode()
    req = urllib.request.Request(base.rstrip("/") + "/api/trades", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "X-Trader-Id": PANEL_TRADER,
                                          "User-Agent": "market-lab-panel/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read() or b"{}").get("detail")
        except ValueError:
            detail = None
        return False, f"HTTP {e.code}: {detail or e.reason}"
    except Exception as e:  # noqa: BLE001 - shown to the user as is
        return False, f"no answer from {base}: {e}"


def test_trade():
    urls = [u for u in cfg.get("PUBLIC_URLS", "").split() if u]
    if not urls:
        return False, "PUBLIC_URLS is not set in scripts/.env."
    t0 = time.time()
    ok, x = post_trade(urls[0], str(uuid.uuid4()))
    if not ok:
        return False, x
    where = BY_NODE.get(x.get("region"), {}).get("name", x.get("region"))
    saved = (f"saved on {x['copies']} of {x['journals_total']} order journals (copied into Postgres right after)"
             if x.get("copies") else f"stored on {x.get('db')}")
    return True, (f"Bought NIFTY at {x['price']:,.2f} (the ask) · taken by {x['api']} on {where} · "
                  f"{saved} · {time.time() - t0:.2f} s round trip")


FAILTEST_SECONDS = 12   # test trades are sent for this long; the primary is stopped 3 s in


def failover_test():
    """Stop the primary's Postgres while sending test trades through the public site, then report the
    guard's measured promotion time and whether every confirmed trade is in the new primary."""
    urls = [u for u in cfg.get("PUBLIC_URLS", "").split() if u]
    if not urls:
        return False, "PUBLIC_URLS is not set in scripts/.env."
    frm, to, _ = pg_roles()
    if frm is None:
        return False, to
    if pg_sql(to, "select status from pg_stat_wal_receiver") != "streaming":
        return False, f"The standby on {to['name']} is not receiving changes right now, so it is not ready to take over. Not testing."
    sent = []   # (order_id, confirmed, seconds, detail)

    def trader():
        end = time.time() + FAILTEST_SECONDS
        while time.time() < end:
            t0, oid = time.time(), str(uuid.uuid4())
            ok, x = post_trade(urls[0], oid)
            sent.append((oid, ok, time.time() - t0, "" if ok else x))
            time.sleep(max(0.0, 0.25 - (time.time() - t0)))

    th = threading.Thread(target=trader, daemon=True)
    th.start()
    time.sleep(3)
    t_stop = time.time()
    ok, out = stop_on(frm, f"pg_{frm['id']}", "Postgres")
    th.join()
    if not ok:
        return False, out
    # The guard's PROMOTED line arrives with the next frame from the new primary's VM (about every second).
    fo = None
    for _ in range(20):
        f = LAST_FAILOVER
        if f and f["seen"] >= t_stop and f["vm"] == to["name"]:
            fo = f
            break
        time.sleep(1)
    confirmed = [s[0] for s in sent if s[1]]
    ids = ",".join(f"'{i}'" for i in confirmed)
    stored = 0
    # Since v1.6 an order is confirmed by the journals and copied into Postgres right after: allow a
    # few seconds for the copy to catch up with the new primary.
    for _ in range(10):
        stored = int(pg_sql(to, f"select count(*) from trades where order_id in ({ids})", db="trades") or -1) if confirmed else 0
        if stored == len(confirmed):
            break
        time.sleep(1)
    times = sorted(s[2] for s in sent)
    lines = [f"Stopped the primary's Postgres on {frm['name']} while sending a test trade every 0.25 s for {FAILTEST_SECONDS} s."]
    if fo:
        lines.append(f"{to['name']} PROMOTED {fo['ms']} ms after its link to the primary dropped "
                     f"(Swarm confirmed at {fo['swarm_ms']} ms, label moved at {fo['label_ms']} ms).")
    else:
        lines.append(f"No promotion reported by {to['name']}'s guard within 20 s: see 'What happened' and the guard log.")
    lines.append(f"Trades: {len(sent)} sent, {len(confirmed)} confirmed, {len(sent) - len(confirmed)} failed · "
                 f"slowest click {times[-1]:.2f} s · typical {times[len(times) // 2]:.2f} s." if sent else "Trades: none sent.")
    fails = sorted({s[3] for s in sent if not s[1]})
    if fails:
        lines.append("Failures: " + "; ".join(fails[:3]))
    if stored == len(confirmed):
        lines.append(f"All {len(confirmed)} confirmed trades are in the new primary: none lost (order_id is unique, so no duplicates).")
    else:
        lines.append(f"CHECK: only {stored} of {len(confirmed)} confirmed trades found in {to['name']}'s Postgres.")
    lines.append(f"{frm['name']}'s Postgres now re-copies itself as the standby (about 10 s). "
                 "'Switch the database primary' moves the primary back.")
    return bool(fo) and len(confirmed) == len(sent) and stored == len(confirmed), "\n".join(lines)


for _vm in (MUM, HYD):
    ACTIONS[f"pgstop:{_vm['id']}"] = (f"{_vm['name'].replace(' VM', '')}: stop Postgres", lambda vm=_vm: pg_stop(vm))
ACTIONS.update({
    "pgswitch": ("Switch the database primary to the other VM", pg_switchover),
    "trade": ("Place a test trade", test_trade),
    "failtest": ("Failover test: stop the primary's Postgres and measure", failover_test),
})

ACTIONS.update({
    "rolling": ("Restart all APIs, one by one", lambda: mgr("sudo docker service update --force --detach market_api >/dev/null && echo Started: the 4 APIs are replaced one at a time")),
    "voter_off": ("Stop the voter", lambda: voter_off()),
    "voter_on":  ("Start the voter", lambda: run_ok(MIC, "sudo systemctl start docker && echo Voter Docker running: it rejoins as a follower", 120)),
})


def run_ok(m, cmd, timeout=60):
    rc, out = run(m, cmd, timeout)
    return rc == 0, out


def do_action(aid):
    label, fn = ACTIONS[aid]
    entry = {"id": aid, "label": label, "start": time.time(), "status": "running", "out": ""}
    log(entry)
    try:
        ok, out = fn()
        entry.update(status="ok" if ok else "failed", out=out)
    except Exception as e:  # never kill the server over one button
        entry.update(status="failed", out=str(e))
    entry["end"] = time.time()
    with LOG_LOCK:
        RUNNING.discard(aid)


# ---------- HTTP ----------
def state_json():
    now = time.time()
    with STATE_LOCK:
        machines = []
        for m in MACHINES:
            s = STATE[m["id"]]
            machines.append({"id": m["id"], "name": m["name"], "node": m["node"], "link": s["link"],
                             "age": round(now - s["at"], 1) if s["at"] else None, "frame": s["frame"]})
    with LOG_LOCK:
        lg, running = list(LOG), sorted(RUNNING)
    urls = [u for u in cfg.get("PUBLIC_URLS", "").split() if u]
    return {"now": now, "machines": machines, "log": lg, "running": running, "urls": urls,
            "actions": {k: v[0] for k, v in ACTIONS.items()}, "failover": LAST_FAILOVER}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet console
        pass

    def host_ok(self):
        return self.headers.get("Host", "") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.host_ok():
            return self.send(403, '{"error":"bad host"}')
        if self.path in ("/", "/index.html"):
            html = (HERE / "index.html").read_text(encoding="utf-8").replace("__PANEL_TOKEN__", TOKEN)
            return self.send(200, html, "text/html")
        if self.path == "/api/state":
            return self.send(200, json.dumps(state_json()))
        self.send(404, '{"error":"not found"}')

    def do_POST(self):
        if not self.host_ok() or self.headers.get("X-Panel-Token") != TOKEN:
            return self.send(403, '{"error":"forbidden"}')
        if self.path != "/api/action":
            return self.send(404, '{"error":"not found"}')
        try:
            aid = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}").get("id")
        except ValueError:
            aid = None
        if aid not in ACTIONS:
            return self.send(400, '{"error":"unknown action"}')
        with LOG_LOCK:
            if aid in RUNNING:
                return self.send(409, '{"error":"already running"}')
            RUNNING.add(aid)
        threading.Thread(target=do_action, args=(aid,), daemon=True).start()
        self.send(202, '{"ok":true}')


class Server(ThreadingHTTPServer):
    # Claim the port for ourselves. Python's default (SO_REUSEADDR) lets Windows share a port that
    # another program (e.g. WSL's relay) already uses, and requests then go to the wrong program.
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def bind_free_port():
    global PORT
    for port in range(PORT, PORT + 20):
        try:
            srv = Server(("127.0.0.1", port), Handler)
            PORT = port
            return srv
        except OSError:
            continue
    sys.exit(f"No free port between {PORT} and {PORT + 19}.")


def main():
    srv = bind_free_port()
    for m in MACHINES:
        threading.Thread(target=watch, args=(m,), daemon=True).start()
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Market lab control panel: {url}   (Ctrl+C to stop)", flush=True)
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for p in list(CHILDREN):
            p.kill()


if __name__ == "__main__":
    main()
