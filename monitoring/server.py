"""HA Lab Monitor, cloud edition: the same dashboard, alert rules and push digest as the PC panel's
/monitor page, running as its own container on the Mumbai VM behind nginx.

Where the PC panel reads each VM over SSH, this reads:
  * the Swarm (nodes, services, tasks, task logs) from Mumbai's Docker, through the read-only gate
    in dockerproxy.py (GET on a short allowlist; it holds the Docker socket, this container does not);
  * each VM's HAProxy (/lb-health, /whoami) and the witness journal's port, over NetBird;
  * Mumbai's own CPU, memory and disk from /proc and statfs.
No SSH key, no Docker socket and no write access to anything in the lab.

Login: one shared password, stored as a PBKDF2 hash in the state volume. Set or change it with
    sudo docker exec -it hamon-app python /app/server.py setpass
(typed at a hidden prompt; changing it signs every browser out).
"""
import base64
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = Path(os.environ.get("MONITOR_STATE_DIR", "/state"))
os.environ.setdefault("MONITOR_STATE_DIR", str(STATE))
DOCKER = os.environ.get("DOCKER_API", "http://dockerproxy:2375").rstrip("/")
HOST = os.environ.get("MONITOR_HOST", "")            # public hostname; requests for any other Host get 403
PORT = 8080
JOURNAL_PORT = int(os.environ.get("JOURNAL_MICRO_PORT", "16379"))
AGENT_PORT = int(os.environ.get("HOST_AGENT_PORT", "19100"))
COLLECT_EVERY = 2
SESSION_DAYS = 7
AUTH_FILE, KEY_FILE = STATE / "auth.json", STATE / "session.key"
COOKIE = "hamon_s"

MACHINES = [
    {"id": "mumbai", "name": "Mumbai VM", "node": os.environ.get("MUMBAI_NODE", "instance-20260319-0225")},
    {"id": "hyderabad", "name": "Hyderabad VM", "node": os.environ.get("HYDERABAD_NODE", "oci-hyderabad")},
    {"id": "micro", "name": "Micro VM", "node": os.environ.get("MICRO_NODE", "micro-lb-2")},
]
SERVICES = ["api", "haproxy", "guard", "tunnel", "vmtunnel_mumbai", "vmtunnel_hyderabad", "generator_mumbai",
            "generator_hyderabad", "redis_mumbai", "redis_hyderabad", "journal_mumbai", "journal_hyderabad",
            "pg_mumbai", "pg_hyderabad"]


# ================================================================== Docker API (through the gate)
def dget(path, raw=False, timeout=8):
    with urllib.request.urlopen(DOCKER + path, timeout=timeout) as r:
        body = r.read()
    return body if raw else json.loads(body)


def q(filters):
    return urllib.parse.quote(json.dumps(filters))


def ts(s):
    """Docker time ('2026-12-05T08:12:33.123456789Z') -> unix seconds."""
    if not s or s.startswith("0001"):
        return 0
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?", s)
    return datetime.fromisoformat(m.group(1) + "+00:00").timestamp() + float(m.group(2) or 0) if m else 0


def dur(sec):
    sec = max(0, int(sec))
    for n, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if sec >= n:
            v = sec // n
            return f"{v} {unit}{'s' if v != 1 else ''}"
    return f"{sec} seconds"


def short_name(n):
    m = re.match(r"^market_([a-z_]+)\.(\d+)\.", n + ".")
    if m:
        return f"{m.group(1)}-{m.group(2)}" if m.group(1) == "api" else m.group(1)
    m = re.match(r"^market_([a-z_]+)", n)
    return m.group(1) if m else n


def demux(raw):
    """Docker's multiplexed log stream (8-byte header per chunk) -> text. Falls back to raw text."""
    out, i = [], 0
    while i + 8 <= len(raw) and raw[i] in (0, 1, 2) and raw[i + 1:i + 4] == b"\0\0\0":
        n = int.from_bytes(raw[i + 4:i + 8], "big")
        out.append(raw[i + 8:i + 8 + n]); i += 8 + n
    return (b"".join(out) if out and i == len(raw) else raw).decode("utf-8", "replace")


# ================================================================== probes over NetBird
def http_text(url, timeout=1.5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read(4096).decode("utf-8", "replace").strip(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.read(4096).decode("utf-8", "replace").strip() or f"HTTP {e.code}", dict(e.headers or {})
    except (OSError, ValueError):
        return None, {}


def redis_alive(addr, port):
    """Any Redis answer (PONG, or NOAUTH because it wants the password) means the journal is up."""
    try:
        with socket.create_connection((addr, port), timeout=1.5) as s:
            s.sendall(b"PING\r\n")
            s.settimeout(1.5)
            a = s.recv(64)
        return a.startswith((b"+PONG", b"-NOAUTH", b"-ERR", b"-WRONGPASS"))
    except OSError:
        return False


# ================================================================== Mumbai's own resources
CPU_PREV = {}


def resources():
    r = {"disks": []}
    try:
        with open("/proc/stat") as f:
            p = [int(x) for x in f.readline().split()[1:9]]
        total, idle = sum(p), p[3] + p[4]
        if CPU_PREV:
            d, di = total - CPU_PREV["t"], idle - CPU_PREV["i"]
            r["cpu_percent"] = round(100 * (d - di) / d, 1) if d > 0 else None
        CPU_PREV.update(t=total, i=idle)
        with open("/proc/loadavg") as f:
            r["load"] = [float(x) for x in f.read().split()[:3]]
        r["cores"] = os.cpu_count()
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k] = int(v.split()[0]) * 1024
        tot, av = mem["MemTotal"], mem["MemAvailable"]
        r["memory"] = {"total_bytes": tot, "available_bytes": av, "used_bytes": tot - av, "used_percent": 100 * (tot - av) / tot}
        # The container's root is an overlay on Docker's data disk, which on Mumbai is the root disk.
        st = os.statvfs("/")
        used, avail = (st.f_blocks - st.f_bfree) * st.f_frsize, st.f_bavail * st.f_frsize
        r["disks"].append({"mount": "/", "total_bytes": st.f_blocks * st.f_frsize, "used_bytes": used,
                           "available_bytes": avail, "used_percent": -(-100 * used // (used + avail)) if used + avail else 0})
        r["observed_at"] = time.time()
    except (OSError, ValueError, KeyError, ZeroDivisionError):
        pass
    return r


# ================================================================== one collection pass -> panel-shaped frames
SNAP = {"at": 0.0, "frames": {}, "error": None}
SNAP_LOCK = threading.Lock()
POOL = ThreadPoolExecutor(8)


def empty_frame():
    return {"nodes": [], "services": [], "tasks": [], "containers": [], "slots": [], "events": [], "tunnel": None,
            "tunnel_paused": False, "lb": "", "feed": None, "peers": "", "host": "", "region": "", "ts": int(time.time()),
            "crashed": False, "pg": None, "pg_label": "", "glog": [], "docker": None, "resources": {}, "extra_problems": []}


def collect():
    now = time.time()
    info = dget("/info")
    self_id = (info.get("Swarm") or {}).get("NodeID", "")
    nodes = dget("/nodes")
    services = [s for s in dget("/services?status=true") if s["Spec"]["Name"].startswith("market_")]
    svc_name = {s["ID"]: s["Spec"]["Name"] for s in services}
    tasks = [t for t in dget("/tasks") if t.get("ServiceID") in svc_name]
    local = {c["Names"][0].lstrip("/"): c for c in dget("/containers/json?all=1&filters=" + q({"name": ["market_"]}))}
    by_host = {n["Description"]["Hostname"]: n for n in nodes}
    host_of = {n["ID"]: n["Description"]["Hostname"] for n in nodes}

    def node_row(n):
        ms = n.get("ManagerStatus")
        mgr = "" if not ms else "Leader" if ms.get("Leader") else (ms.get("Reachability") or "").capitalize()
        return {"host": n["Description"]["Hostname"], "status": n["Status"]["State"].capitalize(),
                "avail": n["Spec"]["Availability"].capitalize(), "manager": mgr, "self": n["ID"] == self_id}

    node_rows = sorted((node_row(n) for n in nodes), key=lambda x: x["host"])
    svc_rows = []
    for s in services:
        st = s.get("ServiceStatus") or {}
        mode = "global" if "Global" in s["Spec"].get("Mode", {}) else "replicated"
        svc_rows.append({"name": s["Spec"]["Name"].replace("market_", ""), "mode": mode,
                         "replicas": f"{st.get('RunningTasks', '?')}/{st.get('DesiredTasks', '?')}"})
    svc_rows.sort(key=lambda x: x["name"])

    def cname(t):
        slot = t.get("Slot") or t.get("NodeID")
        return f"{svc_name[t['ServiceID']]}.{slot}.{t['ID']}"

    running = [t for t in tasks if t.get("DesiredState") == "running"]
    task_rows = sorted(({"name": short_name(cname(t)), "node": host_of.get(t.get("NodeID"), "?"),
                         "state": f"{t['Status']['State'].capitalize()} {dur(now - ts(t['Status'].get('Timestamp')))} ago"}
                        for t in running), key=lambda x: x["name"])
    pg_primary = next((n["Description"]["Hostname"] for n in nodes if (n["Spec"].get("Labels") or {}).get("pg-primary") == "yes"), "")

    # probes, in parallel: HAProxy health + whoami on both VMs, the witness journal's port
    addr = {m["id"]: (by_host.get(m["node"]) or {}).get("Status", {}).get("Addr") for m in MACHINES}
    jobs = {}
    for vm in ("mumbai", "hyderabad"):
        if addr[vm]:
            jobs[vm + ":lb"] = POOL.submit(http_text, f"http://{addr[vm]}:18080/lb-health")
            jobs[vm + ":who"] = POOL.submit(http_text, f"http://{addr[vm]}:18080/whoami")
    if addr["micro"]:
        jobs["micro:journal"] = POOL.submit(redis_alive, addr["micro"], JOURNAL_PORT)
    for vm in ("hyderabad", "micro"):            # host stats agents (monitoring/hostagent.py), NetBird only
        if addr[vm]:
            jobs[vm + ":res"] = POOL.submit(http_text, f"http://{addr[vm]}:{AGENT_PORT}/")
    res = {k: f.result() for k, f in jobs.items()}

    frames, dbs = {}, {}
    for m in MACHINES:
        f = empty_frame()
        n = by_host.get(m["node"])
        f["host"] = m["node"]
        f["region"] = ((n or {}).get("Spec", {}).get("Labels") or {}).get("region", "")
        f["docker"] = "active" if n and n["Status"]["State"] == "ready" else ""
        f["nodes"], f["services"], f["tasks"] = node_rows, svc_rows, task_rows
        f["pg_label"] = pg_primary
        nid = (n or {}).get("ID")
        for t in running:
            if t.get("NodeID") != nid:
                continue
            full, state = cname(t), t["Status"]["State"]
            since = now - ts(t["Status"].get("Timestamp"))
            if full in local:                       # Mumbai: Docker's own status, with health and pause
                status = local[full]["Status"]
            elif state == "running":
                status = f"Up {dur(since)}"
            elif state in ("failed", "rejected", "orphaned", "shutdown", "complete"):
                status = f"Exited ({state}{': ' + t['Status'].get('Err', '') if t['Status'].get('Err') else ''})"
            else:
                status = f"starting ({state} for {dur(since)})"
            f["containers"].append({"name": short_name(full), "full": full, "status": status, "task": t["ID"]})
        for t in tasks:                              # starts and stops in the last 3 minutes
            if t.get("NodeID") != nid:
                continue
            t_at = ts(t["Status"].get("Timestamp"))
            if now - t_at > 180:
                continue
            state = t["Status"]["State"]
            action = "start" if state == "running" else "die" if state in ("failed", "rejected", "shutdown", "complete", "orphaned") else None
            if action:
                f["events"].append({"t": int(t_at), "action": action, "name": short_name(cname(t))})
        f["events"].sort(key=lambda e: e["t"])
        if m["id"] == "mumbai":
            f["resources"] = resources()
        elif res.get(m["id"] + ":res", (None,))[0]:
            try:
                r = json.loads(res[m["id"] + ":res"][0])
                f["resources"] = r if isinstance(r, dict) and time.time() - r.get("observed_at", 0) < 30 else {}
            except ValueError:
                pass
            tun = [c for name, c in local.items() if name.startswith("market_tunnel.")]
            f["tunnel_paused"] = any(c.get("State") == "paused" for c in tun)
        if m["id"] in ("mumbai", "hyderabad"):
            if any(c["full"].startswith(f"market_pg_{m['id']}.") for c in f["containers"]):
                f["pg"] = {"name": f"pg_{m['id']}", "role": "primary" if pg_primary == m["node"] else "standby",
                           "streaming": None, "ro": "", "sync": "", "trades": None, "recv": ""}
            lb = res.get(m["id"] + ":lb", (None, {}))[0]
            f["lb"] = lb or ""
            body, hdr = res.get(m["id"] + ":who", (None, {}))
            try:
                w = json.loads(body) if body and body.startswith("{") else None
            except ValueError:
                w = None
            if w:
                lbnode = next((v for k, v in hdr.items() if k.lower() == "x-lb-node"), "")
                f["feed"] = {"lb": lbnode, "api": w.get("served_by"), "region": w.get("region"), "tick": w.get("last_market_sequence_here")}
                if w.get("trading") is False:
                    f["extra_problems"].append(("trading", f"trading is paused (order journals answering: {w.get('journals_up')})"))
                elif isinstance(w.get("journals_up"), int) and w["journals_up"] < 3:
                    f["extra_problems"].append(("journals", f"only {w['journals_up']} of 3 order journals answer"))
                if isinstance(w.get("feeds_up"), int) and isinstance(w.get("feeds_total"), int) and w["feeds_up"] < w["feeds_total"]:
                    f["extra_problems"].append(("feeds", f"price feeds: {w['feeds_up']} of {w['feeds_total']} connected"))
                if not w.get("trading_db"):
                    f["extra_problems"].append(("db", "the API has no trades database"))
                dbs[m["id"]] = w.get("trading_db")
        if m["id"] == "micro":
            alive = res.get("micro:journal")
            f["containers"].append({"name": "journal", "full": "market_journal_micro",
                                    "status": "Up (answers on its port)" if alive else f"Exited (no answer on port {JOURNAL_PORT})"})
        f["containers"].sort(key=lambda c: c["name"])
        frames[m["id"]] = f
    if len(dbs) == 2 and all(dbs.values()) and dbs["mumbai"] != dbs["hyderabad"]:
        frames["mumbai"]["extra_problems"].append(("dbsplit", "the Mumbai and Hyderabad APIs write to different trades databases"))
    return frames


def collect_loop():
    while True:
        t0 = time.time()
        try:
            frames = collect()
            with SNAP_LOCK:
                SNAP.update(at=time.time(), frames=frames, error=None)
        except Exception as e:  # noqa: BLE001  keep collecting; the age of the data shows the gap
            with SNAP_LOCK:
                SNAP["error"] = f"{type(e).__name__}: {e}"[:200]
        time.sleep(max(0.2, COLLECT_EVERY - (time.time() - t0)))


def state_json():
    now = time.time()
    with SNAP_LOCK:
        at, frames, err = SNAP["at"], SNAP["frames"], SNAP["error"]
    age = round(now - at, 1) if at else None
    link = "live" if at and now - at < 15 else ("lost" if at else "connecting")
    return {"now": now, "error": err,
            "machines": [{"id": m["id"], "name": m["name"], "node": m["node"], "link": link, "age": age,
                          "frame": frames.get(m["id"])} for m in MACHINES]}


# ================================================================== logs (Docker API, read-only)
def task_log(task_id, lines, minutes):
    raw = dget(f"/tasks/{task_id}/logs?stdout=1&stderr=1&timestamps=1&tail={lines}&since={int(time.time() - minutes * 60)}",
               raw=True, timeout=30)
    return demux(raw)


HEALTH_RE = re.compile(r'"(GET|HEAD) /(health|lb-health|whoami)[ ?]')
SCAN = 5000          # lines read per container when filtering, before the filter keeps the newest matches


def filt(text, grep, hide_health, keep):
    out = text.splitlines()
    if hide_health:
        out = [x for x in out if not HEALTH_RE.search(x)]
    if grep:
        g = grep.lower()
        out = [x for x in out if g in x.lower()]
    return "\n".join(out[-keep:])


def container_logs(vm_id, container, lines, minutes, grep="", hide_health=True):
    if vm_id not in [m["id"] for m in MACHINES]:
        return 400, {"error": "unknown machine"}
    f = (state_json()["machines"][[m["id"] for m in MACHINES].index(vm_id)]["frame"]) or {}
    c = next((x for x in f.get("containers", []) if x["full"] == container), None)
    if not c or not c.get("task"):
        return 200, {"ok": False, "text": "The witness journal is a plain container on micro-lb-2, outside the Swarm, so the "
                                          "cloud monitor can't read its logs (it only checks that it answers). "
                                          "Use the PC control panel for this one."}
    try:
        raw = task_log(c["task"], SCAN if (grep or hide_health) else lines, minutes)
        return 200, {"ok": True, "text": filt(raw, grep, hide_health, lines) or "(no matching log lines in that window)"}
    except (OSError, ValueError) as e:
        return 502, {"error": f"could not read the logs: {type(e).__name__}"}


def service_logs(svc, minutes, grep="", hide_health=True, keep=300):
    if svc not in SERVICES:
        return 400, {"error": "unknown service"}
    try:
        sid = next((s["ID"] for s in dget("/services") if s["Spec"]["Name"] == "market_" + svc), None)
        if not sid:
            return 404, {"error": "no such service in the stack"}
        nodes = {n["ID"]: n["Description"]["Hostname"] for n in dget("/nodes")}
        tasks = [t for t in dget("/tasks?filters=" + q({"service": [sid]}))
                 if t.get("DesiredState") == "running" or time.time() - ts(t["Status"].get("Timestamp")) < minutes * 60]
        tasks = sorted(tasks, key=lambda t: ts(t["Status"].get("Timestamp")))[-8:]
        rows = []
        for t in tasks:
            who = f"{short_name('market_' + svc + '.' + str(t.get('Slot') or '') + '.')}@{nodes.get(t.get('NodeID'), '?')}"
            n = SCAN if (grep or hide_health) else max(20, keep // max(1, len(tasks)))
            for line in filt(task_log(t["ID"], n, minutes), grep, hide_health, n).splitlines():
                rows.append((line[:35], f"{who} | {line}"))
        rows.sort(key=lambda r: r[0])
        return 200, {"ok": True, "text": "\n".join(r[1] for r in rows[-keep:]) or "(no matching log lines in that window)"}
    except (OSError, ValueError) as e:
        return 502, {"error": f"could not read the logs: {type(e).__name__}"}


# ================================================================== login
def _key():
    if not KEY_FILE.exists():
        KEY_FILE.write_bytes(secrets.token_bytes(32)); os.chmod(KEY_FILE, 0o600)
    return KEY_FILE.read_bytes()


def password_set():
    return AUTH_FILE.exists()


def check_password(pw):
    try:
        a = json.loads(AUTH_FILE.read_text())
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(a["salt"]), a["iter"])
        return hmac.compare_digest(got, base64.b64decode(a["hash"]))
    except (OSError, ValueError, KeyError):
        return False


def setpass():
    pw = getpass.getpass("New monitor password (10+ characters): ")
    if len(pw) < 10:
        sys.exit("Too short; nothing changed.")
    if getpass.getpass("Again: ") != pw:
        sys.exit("The two entries differ; nothing changed.")
    salt, it = secrets.token_bytes(16), 600_000
    STATE.mkdir(exist_ok=True)
    AUTH_FILE.write_text(json.dumps({"salt": base64.b64encode(salt).decode(), "iter": it,
                                     "hash": base64.b64encode(hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, it)).decode()}))
    os.chmod(AUTH_FILE, 0o600)
    KEY_FILE.write_bytes(secrets.token_bytes(32)); os.chmod(KEY_FILE, 0o600)   # signs every browser out
    print("Password saved. Every browser that was signed in has to sign in again.")


def new_session():
    msg = f"{int(time.time()) + SESSION_DAYS * 86400}.{secrets.token_hex(8)}"
    return msg + "." + hmac.new(_key(), msg.encode(), hashlib.sha256).hexdigest()


def session_ok(value):
    try:
        exp, nonce, sig = value.split(".")
        good = hmac.new(_key(), f"{exp}.{nonce}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except (ValueError, AttributeError):
        return False


FAILS, FAIL_LOCK = {}, threading.Lock()


def login_blocked(ip):
    cut = time.time() - 900
    with FAIL_LOCK:
        for k in list(FAILS):
            FAILS[k] = [t for t in FAILS[k] if t > cut]
            if not FAILS[k]:
                del FAILS[k]
        return len(FAILS.get(ip, [])) >= 5 or sum(map(len, FAILS.values())) >= 40


def note_fail(ip):
    with FAIL_LOCK:
        FAILS.setdefault(ip, []).append(time.time())


LOGIN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>HA Lab Monitor: sign in</title><style>
:root{--bg:#f5f6f8;--card:#fff;--ink:#1b1f24;--muted:#5f6b7a;--line:#dfe3e8;--accent:#2f5fb3;--bad:#c23b32}
@media (prefers-color-scheme:dark){:root{--bg:#111418;--card:#1a1e24;--ink:#e6e9ed;--muted:#a3aebb;--line:#2b313a;--accent:#86aef0;--bad:#f07a70}}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--ink);font:15px/1.5 "Segoe UI",system-ui,sans-serif}
form{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:26px 28px;width:min(360px,90vw);display:grid;gap:12px}
h1{font-size:20px;margin:0}p{margin:0;color:var(--muted);font-size:14px}
input{font:inherit;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink)}
button{font:inherit;padding:8px;border-radius:8px;border:0;background:var(--accent);color:#fff;cursor:pointer}
.err{color:var(--bad);font-size:14px}</style></head><body>
<form method="post" action="/login"><h1>HA Lab Monitor</h1><p>Sign in to see the lab and manage push alerts.</p>
__MSG__<input type="password" name="password" autocomplete="current-password" placeholder="Password" autofocus required>
<button type="submit">Sign in</button></form></body></html>"""

MANIFEST = json.dumps({"name": "HA Lab Monitor", "short_name": "HA Monitor", "start_url": "/monitor",
                       "display": "standalone", "background_color": "#111418", "theme_color": "#2f5fb3"})


# ================================================================== HTTP
TOKEN = secrets.token_urlsafe(24)       # POST header token, only inside the page a signed-in user gets
sys.path.insert(0, str(HERE))
import monitor as MONITOR  # noqa: E402  (after MONITOR_STATE_DIR is set)


def page():
    html = (HERE / "monitor.html").read_text(encoding="utf-8").replace("__PANEL_TOKEN__", TOKEN)
    html = html.replace('<a href="/">Control panel</a>', '<a href="/logout">Sign out</a>')
    html = html.replace("Works in Chrome, Edge and Firefox on this PC. Other devices can subscribe once they can open this page over HTTPS.",
                        "Works in Chrome, Edge, Firefox and Safari on any computer or Android phone. On an iPhone or iPad, "
                        "first add this page to the Home Screen (Share, Add to Home Screen), open it from there, then turn notifications on.")
    html = html.replace("Checked every 2 seconds on all three machines.", "Checked every 2 seconds from the Mumbai VM.")
    html = html.replace('<title>HA Lab Monitor</title>', '<title>HA Lab Monitor</title><link rel="manifest" href="/manifest.webmanifest">')
    return html


class Handler(BaseHTTPRequestHandler):
    server_version = "hamon"
    sys_version = ""

    def log_message(self, *a):
        pass

    def ip(self):
        return self.headers.get("X-Real-IP") or self.client_address[0]

    def host_ok(self):
        return not HOST or self.headers.get("Host", "") == HOST

    def authed(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and session_ok(v):
                return True
        return False

    def send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; form-action 'self'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, where, cookie=None):
        self.send(303, "", "text/plain", {"Location": where, **({"Set-Cookie": cookie} if cookie else {})})

    def login_page(self, msg="", code=200):
        self.send(code, LOGIN_HTML.replace("__MSG__", f'<div class="err">{msg}</div>' if msg else ""), "text/html")

    def do_GET(self):
        if not self.host_ok():
            return self.send(403, '{"error":"bad host"}')
        path, _, query = self.path.partition("?")
        if path == "/monitor-sw.js":
            return self.send(200, (HERE / "monitor-sw.js").read_text(encoding="utf-8"), "text/javascript")
        if path == "/manifest.webmanifest":
            return self.send(200, MANIFEST, "application/manifest+json")
        if path == "/login":
            return self.login_page("" if password_set() else
                                   "No password has been set yet. On the Mumbai VM run: sudo docker exec -it hamon-app python /app/server.py setpass")
        if path == "/logout":
            return self.redirect("/login", f"{COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0")
        if not self.authed():
            if path.startswith("/api/"):
                return self.send(401, '{"error":"sign in first"}')
            return self.redirect("/login")
        if path in ("/", "/monitor"):
            return self.send(200, page(), "text/html")
        if path == "/api/state":
            return self.send(200, json.dumps(state_json()))
        if path == "/api/mon/state":
            return self.send(200, json.dumps(MONITOR.state()))
        if path == "/api/mon/vapid":
            return self.send(200, json.dumps({"key": MONITOR.vapid_public()}))
        if path in ("/api/mon/logs", "/api/mon/svclogs"):
            qs = urllib.parse.parse_qs(query)
            try:
                minutes = max(1, min(int(qs.get("minutes", ["60"])[0]), 1440))
                lines = max(20, min(int(qs.get("lines", ["200"])[0]), 1000))
                grep = qs.get("grep", [""])[0][:100]
                hide = qs.get("hidehealth", ["1"])[0] != "0"
                if path == "/api/mon/svclogs":
                    code, body = service_logs(qs.get("service", [""])[0], minutes, grep, hide, lines)
                else:
                    code, body = container_logs(qs.get("vm", [""])[0], qs.get("container", [""])[0], lines, minutes, grep, hide)
            except ValueError:
                code, body = 400, {"error": "lines and minutes must be numbers"}
            if body.get("text"):
                body["text"] = MONITOR.mask(body["text"])
            return self.send(code, json.dumps(body))
        self.send(404, '{"error":"not found"}')

    def do_POST(self):
        if not self.host_ok():
            return self.send(403, '{"error":"bad host"}')
        length = min(int(self.headers.get("Content-Length", 0) or 0), 200_000)
        raw = self.rfile.read(length)
        if self.path == "/login":
            ip = self.ip()
            if login_blocked(ip):
                return self.login_page("Too many wrong passwords. Try again in 15 minutes.", 429)
            pw = urllib.parse.parse_qs(raw.decode("utf-8", "replace")).get("password", [""])[0]
            if password_set() and check_password(pw):
                return self.redirect("/monitor", f"{COOKIE}={new_session()}; Path=/; HttpOnly; Secure; SameSite=Strict; "
                                                 f"Max-Age={SESSION_DAYS * 86400}")
            note_fail(ip)
            time.sleep(1)
            return self.login_page("Wrong password." if password_set() else "No password has been set yet.", 401)
        if not self.authed() or self.headers.get("X-Panel-Token") != TOKEN:
            return self.send(403, '{"error":"forbidden (sign in again or reload the page)"}')
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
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
            r = MONITOR.send_all({"title": "HA Lab: test notification", "tag": "ha-lab-test", "url": "/monitor#notify",
                                  "body": "Push alerts work in this browser. This is a test; nothing failed."}, only_id=body.get("id") or None)
            return self.send(200, json.dumps(r))
        if p == "/api/mon/settings":
            if type(body.get("push_enabled")) is not bool:
                return self.send(400, '{"error":"expected push_enabled boolean"}')
            return self.send(200, json.dumps(MONITOR.set_setting("push_enabled", body["push_enabled"])))
        return self.send(404, '{"error":"not found"}')


class Server(ThreadingHTTPServer):
    daemon_threads = True


def main():
    if sys.argv[1:] == ["setpass"]:
        return setpass()
    threading.Thread(target=collect_loop, daemon=True).start()
    MONITOR.start(state_json, None, MACHINES, logs=container_logs)
    print(f"HA Lab Monitor on :{PORT} (host {HOST or 'any'}); password {'set' if password_set() else 'NOT set yet'}", flush=True)
    Server(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
