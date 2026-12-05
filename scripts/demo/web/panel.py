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
import importlib.util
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
import urllib.parse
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


def parse_resources(lines):
    """Validate TSV resource readings. Missing/invalid values remain unknown, never healthy zeroes."""
    import math

    def number(value, ceiling=None):
        n = float(value)
        if not math.isfinite(n) or n < 0 or (ceiling is not None and n > ceiling):
            raise ValueError("invalid resource reading")
        return n

    r = {"disks": []}
    for line in lines:
        p = line.split("\t")
        try:
            if p[0] == "resource_at":
                r["observed_at"] = number(p[1])
            elif p[0] == "resource_cpu":
                cpu = number(p[1], 100) if p[1] else None
                window, cores = number(p[2]), int(p[3])
                loads = [number(v) for v in p[4:7]]
                uptime = number(p[7])
                if cores < 1 or len(loads) != 3:
                    raise ValueError("invalid CPU metadata")
                r.update(cpu_percent=cpu if window > 0 else None, cpu_sample_seconds=window,
                         cores=cores, load=loads, uptime_seconds=uptime)
            elif p[0] == "resource_mem":
                total, available, swap, free = [int(v) * 1024 for v in p[1:5]]
                if total <= 0 or not 0 <= available <= total or not 0 <= free <= swap:
                    raise ValueError("invalid memory reading")
                r["memory"] = {"total_bytes": total, "available_bytes": available,
                               "used_bytes": total - available, "used_percent": 100 * (total - available) / total}
                r["swap"] = {"total_bytes": swap, "used_bytes": swap - free,
                             "used_percent": 100 * (swap - free) / swap if swap else None}
            elif p[0] == "resource_disk":
                total, used, available = [int(v) * 1024 for v in p[2:5]]
                # GNU df rounds Use% upward; reserved blocks are excluded from available space.
                percent = number(p[5], 100)
                inodes = number(p[6], 100) if p[6] != "-" else None
                if total <= 0 or not 0 <= used <= total or not 0 <= available <= total or not p[7].startswith("/"):
                    raise ValueError("invalid filesystem reading")
                r["disks"].append({"mount": p[7], "filesystem": p[1], "total_bytes": total,
                                   "used_bytes": used, "available_bytes": available,
                                   "used_percent": percent, "inode_percent": inodes})
        except (IndexError, ValueError, OverflowError):
            continue
    return r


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
                f["containers"].append({"name": short_name(p[1]), "full": p[1], "status": p[2]})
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
    f["resources"] = parse_resources(lines)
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


LOG_FILE = HERE / "panel-log.json"   # "What happened" survives a panel restart (git-ignored; local only)


def log(entry):
    with LOG_LOCK:
        # After a restart the guards' last 2 minutes of lines arrive again: skip ones the saved log already has.
        if entry.get("id") == "guard" and any(e.get("id") == "guard" and e.get("start") == entry.get("start")
                                               and e.get("out") == entry.get("out") for e in LOG[-60:]):
            return
        LOG.append(entry)
        del LOG[:-200]


def load_log():
    try:
        saved = json.loads(LOG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    with LOG_LOCK:
        for e in saved[-200:]:
            if isinstance(e, dict) and "start" in e:
                if e.get("status") == "running":      # the panel stopped while it ran: no result known
                    e.update(status="failed", out=(e.get("out") or "") + " (panel restarted before it finished)")
                LOG.append(e)


def save_log_loop():
    """Write the log to disk whenever it changes (button results are filled in after the entry is added)."""
    last = None
    while True:
        with LOG_LOCK:
            snap = json.dumps(LOG)
        if snap != last:
            try:
                tmp = LOG_FILE.with_suffix(".tmp")
                tmp.write_text(snap, encoding="utf-8")
                tmp.replace(LOG_FILE)
                last = snap
            except OSError:
                pass
        time.sleep(3)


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


# ---------- AI agents (agents/: read-only, run in their own Python environment) ----------
REPO = HERE.parents[2]
AGENTS_DIR = REPO / "agents"
# Local helpers use only the standard library; the panel needs no ADK imports.
sys.path.append(str(AGENTS_DIR))
from panel_answers import answer as live_answer
import monitor as MONITOR   # failure detection, 30 s push digest, logs (monitor.py)

_desktop_spec = importlib.util.spec_from_file_location("ha_desktop", AGENTS_DIR / "desktop_notify.py")
DESKTOP = importlib.util.module_from_spec(_desktop_spec)
_desktop_spec.loader.exec_module(DESKTOP)
AGENT_PY = AGENTS_DIR / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
HEARTBEAT = AGENTS_DIR / ".state" / "watch.heartbeat"
ALERTS_LOG = AGENTS_DIR / "alerts.log"
CHAT_SLOTS = threading.Semaphore(2)     # at most 2 questions at a time (free-tier rate limits)
WATCHER = {"proc": None, "started_here": False}


def agents_ready():
    return AGENT_PY.exists() and (AGENTS_DIR / "ask.py").exists()


def watcher_alive():
    try:
        return time.time() - HEARTBEAT.stat().st_mtime < 90
    except OSError:
        return False


def start_watcher():
    """Start agents/watch.py in the background unless one already runs (it ends when this panel ends)."""
    if not agents_ready() or watcher_alive():
        return
    WATCHER["proc"] = subprocess.Popen([str(AGENT_PY), "watch.py", "--parent-pid", str(os.getpid())], cwd=AGENTS_DIR,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    WATCHER["started_here"] = True
    CHILDREN.append(WATCHER["proc"])


def watcher_keeper():
    """Keep one watcher running: after a panel restart the old one stops (its panel is gone) a little later."""
    while True:
        time.sleep(60)
        if not watcher_alive():
            try:
                start_watcher()
            except OSError:
                pass


def agent_provider():
    """Which model provider agents/.env selects (never the key)."""
    try:
        for line in (AGENTS_DIR / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("LAB_AGENT_PROVIDER="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def read_alerts(limit=40):
    """agents/alerts.log, newest first: {at, event, level, text}. Explanations' extra lines join their entry."""
    try:
        lines = ALERTS_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
    except OSError:
        return []
    out = []
    for line in lines:
        if re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d IST  ", line):
            rest = line[25:]
            out.append({"at": line[11:19], "day": line[:10], "event": rest[:9].strip(), "level": rest[10:14].strip(),
                        "text": rest[16:]})
        elif out and line.strip():
            out[-1]["text"] += "\n" + line.strip()
    return out[::-1][:limit]


# Read-only token for the agents' tools (logs, sudo log, database check). It can only read; button presses need
# TOKEN, which never leaves the page. Written to agents/.state on start, so the agents' Python can find it.
READ_TOKEN = secrets.token_urlsafe(24)
READ_TOKEN_FILE = AGENTS_DIR / ".state" / "panel-read-token"
LOG_SERVICES = {"api", "haproxy", "guard", "tunnel"} | {f"{s}_{v}" for s in ("generator", "redis", "journal", "pg", "vmtunnel")
                                                       for v in ("mumbai", "hyderabad")}
# The panel's own constant read-only queries, left out of the sudo log so people's commands stand out.
SUDO_LAB = r"docker|market|mkt-|netbird|iptables|origin-lock|reboot|shutdown|poweroff|systemctl (start|stop|restart) docker"
# Also Oracle Cloud's own agent (snap_daemon) and these log queries themselves.
SUDO_NOISE = (r"mkt-state|docker (ps|node ls|service ls|service ps|service logs|inspect|info|exec -u postgres)|psql -XAtq|"
              r"pam_unix|session (opened|closed)|snap_daemon|oracle-cloud-agent|journalctl _COMM=sudo")
# Actions the AI may PROPOSE (a person still clicks Yes): only undo / recovery steps, nothing that breaks.
SAFE_ACTIONS = {"unfreeze:mumbai", "unfreeze:hyderabad", "uncrash:mumbai", "uncrash:hyderabad",
                "activate:mumbai", "activate:hyderabad", "voter_on"}


def write_read_token():
    try:
        READ_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        READ_TOKEN_FILE.write_text(f"{PORT} {READ_TOKEN}", encoding="utf-8")
    except OSError:
        pass


def minutes_arg(q, default=60):
    try:
        return max(1, min(int(q.get("minutes", [default])[0]), 1440))
    except ValueError:
        return default


def read_logs(q):
    svc = q.get("service", [""])[0]
    if svc not in LOG_SERVICES:
        return 400, {"error": f"service must be one of: {', '.join(sorted(LOG_SERVICES))}"}
    ok, out = mgr(f"sudo docker service logs --since {minutes_arg(q)}m --timestamps --no-trunc market_{svc} 2>&1 | tail -n 150")
    return 200, {"ok": ok, "text": out or "(no log lines in that window)"}


def read_sudo_log(q):
    m = {"mumbai": MUM, "hyderabad": HYD, "micro": MIC}.get(q.get("machine", [""])[0])
    if not m:
        return 400, {"error": "machine must be mumbai, hyderabad or micro"}
    # Only lab-related commands: the VMs also host other projects, whose commands must not reach a model.
    rc, out = run(m, f"sudo journalctl _COMM=sudo --since '-{minutes_arg(q)}min' --no-pager -o short-iso 2>/dev/null "
                     f"| grep -E '{SUDO_LAB}' | grep -Ev '{SUDO_NOISE}' | tail -n 80", timeout=40)
    return 200, {"ok": rc in (0, 1), "text": out or "(no sudo commands in that window, apart from the panel's own reads)"}


def read_db_check(q):
    lines = []
    for vm in (MUM, HYD):
        row = pg_sql(vm, "select pg_is_in_recovery(), (select count(*) from trades), (select max(created_at) from trades), "
                         "(select count(*) from trades where created_at > now() - interval '1 hour')", db="trades")
        if not row:
            lines.append(f"{vm['name']}: no answer from its Postgres")
            continue
        rec, total, last, hour = (row.split("|") + ["", "", "", ""])[:4]
        lines.append(f"{vm['name']}: {'standby' if rec == 't' else 'PRIMARY'}; {total} trades; last at {last} UTC; "
                     f"{hour} in the last hour")
        if rec == "f":
            rep = pg_sql(vm, "select application_name, state, sync_state, coalesce(replay_lag::text, '0') from pg_stat_replication")
            lines.append("  replication from it: " + ("; ".join(r.replace("|", " ") for r in rep.splitlines()) or "NO standby connected"))
    return 200, {"ok": True, "text": "\n".join(lines)}


READ_ROUTES = {"/api/logs": read_logs, "/api/sudolog": read_sudo_log, "/api/dbcheck": read_db_check}


def agents_json():
    return {"desktop": DESKTOP.status(), "ready": agents_ready(), "watcher": watcher_alive(), "watcher_here": WATCHER["started_here"],
            "provider": agent_provider(), "alerts": read_alerts()}


def ask_agent(question, history, loadtest):
    """One question to agents/ask.py. Earlier turns of this chat go in as context, so follow-ups work."""
    question = question.strip()[:2000]
    if not loadtest:
        local = live_answer(question, state_json)
        if local is not None:
            return {"ok": True, "answer": local, "model": "Local panel", "proposals": []}
    if not agents_ready():
        return {"ok": False, "answer": "The agents are not installed: run agents\\setup.cmd once."}
    text = question
    turns = [h for h in history if isinstance(h, dict)][-3:]
    if turns:
        text = ("Earlier in this conversation:\n" +
                "\n".join(f"Q: {str(h.get('q', ''))[:500]}\nA: {str(h.get('a', ''))[:1500]}" for h in turns) +
                f"\n\nNow answer this (check your tools for current facts): {question}")
    if not CHAT_SLOTS.acquire(blocking=False):
        return {"ok": False, "answer": "Two questions are already running. Wait for one to finish."}
    try:
        cmd = [str(AGENT_PY), "ask.py"] + (["--loadtest"] if loadtest else []) + [text]
        p = subprocess.run(cmd, cwd=AGENTS_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=240, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return {"ok": False, "answer": "No answer within 4 minutes (the model provider may be slow or rate-limited)."}
    finally:
        CHAT_SLOTS.release()
    model = re.search(r"\(model: ([^)]+)\)", p.stderr or "")
    proposals = []
    for line in (p.stderr or "").splitlines():
        if line.startswith("(proposal: ") and line.endswith(")"):
            try:
                x = json.loads(line[11:-1])
            except ValueError:
                continue
            aid = str(x.get("action", ""))
            if aid in SAFE_ACTIONS and aid in ACTIONS and aid not in [y["id"] for y in proposals]:
                proposals.append({"id": aid, "label": ACTIONS[aid][0], "reason": str(x.get("reason", ""))[:300]})
    err = "\n".join(l for l in (p.stderr or "").splitlines() if not l.startswith(("(model:", "(proposal:"))).strip()
    answer = (p.stdout or "").strip() or err or "(no answer)"
    return {"ok": p.returncode == 0, "answer": answer, "model": model.group(1) if model else "", "proposals": proposals}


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
        if self.path == "/api/agents":
            return self.send(200, json.dumps(agents_json()))
        path, _, query = self.path.partition("?")
        # ---- monitor (read-only) ----
        if path == "/monitor":
            html = (HERE / "monitor.html").read_text(encoding="utf-8").replace("__PANEL_TOKEN__", TOKEN)
            return self.send(200, html, "text/html")
        if path == "/monitor-sw.js":
            return self.send(200, (HERE / "monitor-sw.js").read_text(encoding="utf-8"), "text/javascript")
        if path == "/api/mon/state":
            return self.send(200, json.dumps(MONITOR.state()))
        if path == "/api/mon/vapid":
            return self.send(200, json.dumps({"key": MONITOR.vapid_public()}))
        if path in ("/api/mon/logs", "/api/mon/svclogs"):
            q = urllib.parse.parse_qs(query)
            if path == "/api/mon/svclogs":
                code, body = read_logs(q)
            else:
                try:
                    code, body = MONITOR.container_logs(q.get("vm", [""])[0], q.get("container", [""])[0],
                                                        q.get("lines", ["200"])[0], q.get("minutes", ["60"])[0])
                except ValueError:
                    code, body = 400, {"error": "lines and minutes must be numbers"}
            if body.get("text"):
                body["text"] = MONITOR.mask(body["text"])
            return self.send(code, json.dumps(body))
        if path in READ_ROUTES:
            if self.headers.get("X-Read-Token") != READ_TOKEN:
                return self.send(403, '{"error":"forbidden"}')
            code, body = READ_ROUTES[path](urllib.parse.parse_qs(query))
            return self.send(code, json.dumps(body))
        self.send(404, '{"error":"not found"}')

    def do_POST(self):
        if not self.host_ok() or self.headers.get("X-Panel-Token") != TOKEN:
            return self.send(403, '{"error":"forbidden"}')
        if self.path not in ("/api/action", "/api/chat", "/api/watcher", "/api/desktop") and not self.path.startswith("/api/mon/"):
            return self.send(404, '{"error":"not found"}')
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 200_000)) or b"{}")
        except ValueError:
            body = {}
        if self.path.startswith("/api/mon/"):
            return self.monitor_post(body if isinstance(body, dict) else {})
        if self.path == "/api/desktop":
            if not isinstance(body, dict):
                return self.send(400, '{"error":"expected an object"}')
            if type(body.get("enabled")) is bool:
                try:
                    return self.send(200, json.dumps(DESKTOP.set_enabled(body["enabled"])))
                except OSError:
                    return self.send(500, '{"error":"could not save notification setting"}')
            if body.get("test") is True:
                accepted = DESKTOP.notify("HA Lab: test notification", "Desktop alerts are enabled. This is a test; no VM outage was detected.")
                return self.send(202 if accepted else 409, json.dumps({"ok": accepted}))
            return self.send(400, '{"error":"expected enabled boolean or test=true"}')
        if self.path == "/api/chat":
            q = str(body.get("q", ""))
            if not q.strip():
                return self.send(400, '{"error":"empty question"}')
            hist = body.get("history") if isinstance(body.get("history"), list) else []
            return self.send(200, json.dumps(ask_agent(q, hist, bool(body.get("loadtest")))))
        if self.path == "/api/watcher":
            start_watcher()
            return self.send(202, '{"ok":true}')
        aid = body.get("id") if isinstance(body, dict) else None
        if aid not in ACTIONS:
            return self.send(400, '{"error":"unknown action"}')
        with LOG_LOCK:
            if aid in RUNNING:
                return self.send(409, '{"error":"already running"}')
            RUNNING.add(aid)
        threading.Thread(target=do_action, args=(aid,), daemon=True).start()
        self.send(202, '{"ok":true}')

    def monitor_post(self, body):
        p = self.path
        if p == "/api/mon/subscribe":
            try:
                s = MONITOR.add_subscriber(body.get("subscription"), self.headers.get("User-Agent", ""))
            except ValueError as e:
                return self.send(400, json.dumps({"error": str(e)}))
            return self.send(200, json.dumps({"id": s["id"], "label": s["label"]}))
        if p == "/api/mon/whoami":
            s = next((x for x in MONITOR.subscribers() if x["endpoint"] == body.get("endpoint")), None)
            return self.send(200, json.dumps({"id": s["id"], "label": s["label"], "enabled": s.get("enabled", True)} if s else {}))
        if p == "/api/mon/subscriber":
            enabled = body.get("enabled") if type(body.get("enabled")) is bool else None
            s = MONITOR.update_subscriber(str(body.get("id", "")), enabled=enabled, delete=body.get("delete") is True,
                                          endpoint=body.get("endpoint"))
            return self.send(200 if s else 404, json.dumps({"ok": bool(s)}))
        if p == "/api/mon/test":
            sid = body.get("id") or None
            r = MONITOR.send_all({"title": "HA Lab: test notification", "tag": "ha-lab-test", "url": "/monitor#notify",
                                  "body": "Push alerts work in this browser. This is a test; nothing failed."}, only_id=sid)
            return self.send(200, json.dumps(r))
        if p == "/api/mon/settings":
            if type(body.get("push_enabled")) is not bool:
                return self.send(400, '{"error":"expected push_enabled boolean"}')
            return self.send(200, json.dumps(MONITOR.set_setting("push_enabled", body["push_enabled"])))
        return self.send(404, '{"error":"not found"}')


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
    write_read_token()
    load_log()
    threading.Thread(target=save_log_loop, daemon=True).start()
    for m in MACHINES:
        threading.Thread(target=watch, args=(m,), daemon=True).start()
    MONITOR.start(state_json, run, MACHINES)
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Market lab control panel: {url}   (Ctrl+C to stop)", flush=True)
    start_watcher()
    threading.Thread(target=watcher_keeper, daemon=True).start()
    if WATCHER["started_here"]:
        print("Lab watcher started in the background (agents/watch.py); alerts go to agents/alerts.log.", flush=True)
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
