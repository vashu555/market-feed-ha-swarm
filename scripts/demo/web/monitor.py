"""Lab monitor for the web panel: failure detection, a 30-second push digest, browser push subscriptions,
and read-only log access for the HA-lab containers on all three machines.

Runs inside panel.py (same process) and reads the state frames the panel already streams from each machine,
so it adds no SSH connections and changes nothing on any VM. Rule-based only: no model is needed to alert.

Push: standard Web Push (VAPID, RFC 8292) with an encrypted payload (aes128gcm, RFC 8291), built on the
`cryptography` package. The browser's own push service (Google for Chrome/Edge, Mozilla, Apple) carries
the encrypted message; nothing readable leaves this PC. Keys and the subscriber list stay in
scripts/demo/web/monitor-state/ (git-ignored).
"""
import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    CRYPTO = True
except ImportError:          # push is switched off; everything else still works
    CRYPTO = False

DIGEST_EVERY = 30            # seconds: one notification gathers everything new in this window
REMIND_EVERY = 600           # seconds: problems still open are repeated this often
LINK_GRACE = 15              # seconds without a frame before a machine counts as unreachable
DISK_WARN = 90               # percent
CONTAINER_RE = re.compile(r"^market_[A-Za-z0-9_.-]{1,120}$")

STATE_DIR = Path(os.environ.get("MONITOR_STATE_DIR") or Path(__file__).resolve().parent / "monitor-state")
SUBS_FILE = STATE_DIR / "subscribers.json"
SETTINGS_FILE = STATE_DIR / "settings.json"
HISTORY_FILE = STATE_DIR / "history.json"
VAPID_FILE = STATE_DIR / "vapid-private.pem"

LOCK = threading.Lock()
CTX = {}                     # filled by start(): state_json, run, machines
PROBLEMS = {}                # key -> {"text", "since", "machine"}
PENDING = {"new": [], "resolved": []}
HISTORY = []                 # newest last: digests and events
DIGEST = {"last": 0.0, "last_sent": None, "next": 0.0, "last_reminder": 0.0}
SEEN_EVENTS = {}             # (machine, t, name, action) -> first seen
STARTED = time.time()


# ------------------------------------------------------------------ small file store
def _load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save(path, data):
    STATE_DIR.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


def settings():
    s = {"push_enabled": True}
    s.update(_load(SETTINGS_FILE, {}))
    return s


def set_setting(key, value):
    with LOCK:
        s = settings(); s[key] = value; _save(SETTINGS_FILE, s)
        return s


def subscribers():
    return _load(SUBS_FILE, [])


def _save_subs(subs):
    _save(SUBS_FILE, subs)


# ------------------------------------------------------------------ Web Push (RFC 8291 + RFC 8292)
def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def vapid_key():
    if not CRYPTO:
        return None
    if VAPID_FILE.exists():
        return serialization.load_pem_private_key(VAPID_FILE.read_bytes(), password=None)
    STATE_DIR.mkdir(exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    VAPID_FILE.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()))
    try:
        os.chmod(VAPID_FILE, 0o600)
    except OSError:
        pass
    return key


def public_raw(key):
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def vapid_public():
    k = vapid_key()
    return b64u(public_raw(k)) if k else None


def _hkdf_extract(salt, ikm):
    return hmac.new(salt, ikm, hashlib.sha256).digest()


def _hkdf_expand(prk, info, length):
    out, t, i = b"", b"", 1
    while len(out) < length:
        t = hmac.new(prk, t + info + bytes([i]), hashlib.sha256).digest()
        out += t; i += 1
    return out[:length]


def encrypt(payload: bytes, p256dh: str, auth: str):
    """aes128gcm content coding for Web Push (RFC 8291), one record."""
    ua_pub = unb64u(p256dh); auth_secret = unb64u(auth)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub)
    as_priv = ec.generate_private_key(ec.SECP256R1())
    as_pub = public_raw(as_priv)
    shared = as_priv.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf_expand(_hkdf_extract(auth_secret, shared), b"WebPush: info\x00" + ua_pub + as_pub, 32)
    salt = os.urandom(16)
    prk = _hkdf_extract(salt, ikm)
    cek = _hkdf_expand(prk, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf_expand(prk, b"Content-Encoding: nonce\x00", 12)
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + (4096).to_bytes(4, "big") + bytes([len(as_pub)]) + as_pub + body


def vapid_header(endpoint):
    key = vapid_key()
    u = urllib.parse.urlsplit(endpoint)
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    claims = b64u(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + 12 * 3600,
                              "sub": os.environ.get("MONITOR_VAPID_SUB") or "mailto:ha-lab-monitor@localhost"}).encode())
    signing = f"{head}.{claims}".encode()
    r, s = decode_dss_signature(key.sign(signing, ec.ECDSA(hashes.SHA256())))
    jwt = f"{head}.{claims}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    return f"vapid t={jwt}, k={b64u(public_raw(key))}"


def push_one(sub, message):
    """Send one encrypted push. Returns (ok, http status or error text)."""
    data = json.dumps(message).encode()
    body = encrypt(data, sub["keys"]["p256dh"], sub["keys"]["auth"])
    req = urllib.request.Request(sub["endpoint"], data=body, method="POST", headers={
        "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream", "TTL": "600",
        "Urgency": "high", "Authorization": vapid_header(sub["endpoint"])})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return True, r.status
    except urllib.error.HTTPError as e:
        return False, e.code
    except (urllib.error.URLError, OSError) as e:
        return False, str(e)[:120]


def send_all(message, only_id=None):
    """Push to every enabled subscriber (or one). Drops subscriptions the push service says are gone."""
    if not CRYPTO:
        return {"sent": 0, "failed": 0, "error": "the cryptography package is missing"}
    with LOCK:
        subs = subscribers()
    sent = failed = 0; keep = []
    for s in subs:
        target = (s["id"] == only_id) if only_id else (s.get("enabled", True))
        if not target:
            keep.append(s); continue
        ok, code = push_one(s, message)
        s["last_status"] = code; s["last_try"] = time.time()
        if ok:
            sent += 1; s["last_ok"] = time.time(); s["failures"] = 0; keep.append(s)
        elif code in (404, 410):
            failed += 1   # the browser removed this subscription: drop it
            _history("subscriber", f"Removed '{s.get('label')}': its browser no longer accepts pushes ({code})")
        else:
            failed += 1; s["failures"] = s.get("failures", 0) + 1; keep.append(s)
    with LOCK:
        current = {x["id"]: x for x in subscribers()}
        merged = [dict(current.get(s["id"], s), **{k: s[k] for k in ("last_status", "last_try", "last_ok", "failures") if k in s})
                  for s in keep if s["id"] in current]
        _save_subs(merged)
    return {"sent": sent, "failed": failed}


def add_subscriber(sub, user_agent):
    if not (isinstance(sub, dict) and str(sub.get("endpoint", "")).startswith("https://")
            and isinstance(sub.get("keys"), dict) and sub["keys"].get("p256dh") and sub["keys"].get("auth")):
        raise ValueError("not a push subscription")
    with LOCK:
        subs = subscribers()
        for s in subs:
            if s["endpoint"] == sub["endpoint"]:
                s.update(keys=sub["keys"], enabled=True)
                _save_subs(subs); return s
        s = {"id": uuid.uuid4().hex[:10], "endpoint": sub["endpoint"], "keys": {"p256dh": sub["keys"]["p256dh"], "auth": sub["keys"]["auth"]},
             "label": browser_label(user_agent), "created": time.time(), "enabled": True}
        subs.append(s); _save_subs(subs)
    _history("subscriber", f"New subscriber: {s['label']}")
    return s


def update_subscriber(sid, enabled=None, delete=False, endpoint=None):
    with LOCK:
        subs = subscribers()
        hit = [s for s in subs if s["id"] == sid or (endpoint and s["endpoint"] == endpoint)]
        if not hit:
            return None
        if delete:
            subs = [s for s in subs if s not in hit]
        elif enabled is not None:
            for s in hit:
                s["enabled"] = bool(enabled)
        _save_subs(subs)
    return hit[0]


def public_subscribers():
    return [{k: s.get(k) for k in ("id", "label", "created", "enabled", "last_ok", "last_status", "failures")}
            | {"service": urllib.parse.urlsplit(s["endpoint"]).netloc} for s in subscribers()]


def browser_label(ua):
    ua = ua or ""
    b = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"),
                             ("Safari/", "Safari")) if k in ua), "Browser")
    o = next((n for k, n in (("Windows", "Windows"), ("Mac OS X", "macOS"), ("iPhone", "iPhone"), ("iPad", "iPad"),
                             ("Android", "Android"), ("Linux", "Linux")) if k in ua), "unknown OS")
    return f"{b} on {o}"


# ------------------------------------------------------------------ detection
def _history(kind, text, items=None):
    with LOCK:
        HISTORY.append({"t": time.time(), "kind": kind, "text": text, "items": items or []})
        del HISTORY[:-500]
        _save(HISTORY_FILE, HISTORY)


def _frames():
    st = CTX["state_json"]()
    return st["now"], {m["id"]: m for m in st["machines"]}


def current_problems():
    """Every problem visible right now: key -> (machine, text). Read-only; from the panel's frames."""
    now, ms = _frames()
    out = {}
    names = {"mumbai": "Mumbai", "hyderabad": "Hyderabad", "micro": "Micro (witness)"}
    for mid, m in ms.items():
        vm = names.get(mid, mid)
        f = m.get("frame")
        if m["link"] != "live" or not f or (m.get("age") or 0) > LINK_GRACE:
            if now - STARTED > LINK_GRACE:
                out[f"link:{mid}"] = (mid, f"{vm}: no data from the machine for over {LINK_GRACE} s (SSH link {m['link']})")
            continue
        if f.get("crashed"):
            out[f"crashed:{mid}"] = (mid, f"{vm}: cut off from the cluster by a crash test")
        if not f.get("docker"):
            out[f"docker:{mid}"] = (mid, f"{vm}: Docker is not answering")
        elif f["docker"] != "active":
            out[f"swarm:{mid}"] = (mid, f"{vm}: not in the Swarm (Docker says '{f['docker']}')")
        for c in f.get("containers", []):
            st = c.get("status", "")
            if re.search(r"Restarting|unhealthy|Exited|Dead|Created", st) or (st.startswith("Up") and "Paused" in st and "tunnel" not in c["name"]):
                out[f"ctr:{mid}:{c.get('full', c['name'])}"] = (mid, f"{vm}: container {c['name']} is {st}")
        if mid == "micro" and not any(c.get("full", "").startswith("market_journal_micro") or c["name"] == "journal" for c in f.get("containers", [])):
            out["micro:journal"] = ("micro", "Micro (witness): the third order journal is not running")
        if f.get("tunnel_paused"):
            out[f"tunnel:{mid}"] = (mid, f"{vm}: tunnel paused by the guard (its HAProxy can't serve)")
        if mid in ("mumbai", "hyderabad") and f.get("docker") == "active":
            lb = f.get("lb") or ""
            if not lb.startswith("ok"):
                out[f"lb:{mid}"] = (mid, f"{vm}: HAProxy health '{lb or 'no answer'}'")
        for d in (f.get("resources") or {}).get("disks", []):
            if d.get("used_percent", 0) >= DISK_WARN:
                out[f"disk:{mid}:{d['mount']}"] = (mid, f"{vm}: disk {d['mount']} {d['used_percent']:.0f}% full")
        mem = (f.get("resources") or {}).get("memory")
        if mem and mem["used_percent"] >= 95:
            out[f"mem:{mid}"] = (mid, f"{vm}: memory {mem['used_percent']:.0f}% used")
        for k, text in f.get("extra_problems", []):   # checks a collector adds (the cloud monitor)
            out[f"x:{mid}:{k}"] = (mid, f"{vm}: {text}")
    # Cluster-wide: take the view of a live manager (Mumbai first)
    view = next((ms[k]["frame"] for k in ("mumbai", "hyderabad", "micro")
                 if k in ms and ms[k].get("frame") and ms[k]["link"] == "live" and ms[k]["frame"].get("nodes")), None)
    if view:
        for n in view["nodes"]:
            if n["status"] != "Ready":
                out[f"node:{n['host']}"] = ("cluster", f"Swarm node {n['host']} is {n['status']}")
            if n["manager"] and n["manager"] not in ("Leader", "Reachable"):
                out[f"mgr:{n['host']}"] = ("cluster", f"Swarm manager {n['host']} is {n['manager']}")
        if not any(n["manager"] == "Leader" for n in view["nodes"]):
            out["leader"] = ("cluster", "The Swarm has no Leader")
        for s in view.get("services", []):
            run, _, want = s["replicas"].partition("/")
            if want and run != want and "tunnel" not in s["name"]:
                out[f"svc:{s['name']}"] = ("cluster", f"Service {s['name']}: {run} of {want} running")
    pgs = [ms[k]["frame"]["pg"] for k in ("mumbai", "hyderabad") if k in ms and ms[k].get("frame") and ms[k]["frame"].get("pg")]
    if len(pgs) == 2:
        prim = [p for p in pgs if p["role"] == "primary"]
        if len(prim) == 0:
            out["pg:none"] = ("cluster", "Trades database: no primary")
        elif len(prim) > 1:
            out["pg:two"] = ("cluster", "Trades database: TWO primaries")
        elif prim[0]["streaming"] == 0:
            out["pg:standby"] = ("cluster", "Trades database: no standby streaming (confirmed trades on one VM only)")
    return out, ms


def _crash_events(ms):
    """Container 'die' events (crashes or stops) not seen before."""
    new = []
    for mid, m in ms.items():
        f = m.get("frame") or {}
        for e in f.get("events", []):
            key = (mid, e["t"], e["name"], e["action"])
            if e["action"] == "die" and key not in SEEN_EVENTS:
                SEEN_EVENTS[key] = time.time()
                if e["t"] >= STARTED - 5:
                    new.append(f"{mid.capitalize()}: container {e['name']} stopped at {time.strftime('%H:%M:%S', time.localtime(e['t']))}")
    for k in [k for k, v in SEEN_EVENTS.items() if time.time() - v > 900]:
        del SEEN_EVENTS[k]
    return new


def detect_loop():
    first = True
    while True:
        time.sleep(2)
        try:
            cur, ms = current_problems()
        except Exception as e:  # noqa: BLE001  never let the detector die
            _history("error", f"detector: {type(e).__name__}: {e}")
            continue
        now = time.time()
        with LOCK:
            for k, (mid, text) in cur.items():
                if k not in PROBLEMS:
                    PROBLEMS[k] = {"text": text, "since": now, "machine": mid}
                    if not first:
                        PENDING["new"].append(text)
                else:
                    PROBLEMS[k]["text"] = text
            for k in [k for k in PROBLEMS if k not in cur]:
                p = PROBLEMS.pop(k)
                PENDING["resolved"].append(f"{p['text']} (for {fmt_dur(now - p['since'])})")
            if first and now - STARTED > LINK_GRACE + 5:
                if PROBLEMS:
                    PENDING["new"] += [p["text"] for p in PROBLEMS.values()]
                first = False
        for text in _crash_events(ms):
            with LOCK:
                PENDING["new"].append(text)


def fmt_dur(s):
    s = int(s)
    return f"{s} s" if s < 90 else f"{s // 60} min {s % 60} s" if s < 3600 else f"{s // 3600} h {s % 3600 // 60} min"


def digest_loop():
    DIGEST["next"] = time.time() + DIGEST_EVERY
    while True:
        time.sleep(max(0.5, DIGEST["next"] - time.time()))
        DIGEST["last"] = time.time(); DIGEST["next"] = DIGEST["last"] + DIGEST_EVERY
        with LOCK:
            new, resolved = PENDING["new"][:], PENDING["resolved"][:]
            PENDING["new"].clear(); PENDING["resolved"].clear()
            open_now = [p["text"] for p in PROBLEMS.values()]
        reminder = False
        if not new and not resolved:
            if open_now and time.time() - DIGEST["last_reminder"] >= REMIND_EVERY and time.time() - STARTED > 60:
                reminder = True
            else:
                continue
        DIGEST["last_reminder"] = time.time()
        lines = [f"NEW: {t}" for t in new] + [f"OK again: {t}" for t in resolved]
        if reminder:
            lines = [f"Still open: {t}" for t in open_now]
        n_open = len(open_now)
        if new:
            title = f"HA Lab: {len(new)} new problem{'s' if len(new) != 1 else ''}"
        elif resolved and not n_open:
            title = "HA Lab: all clear"
        elif resolved:
            title = f"HA Lab: {len(resolved)} fixed, {n_open} still open"
        else:
            title = f"HA Lab: {n_open} problem{'s' if n_open != 1 else ''} still open"
        body = "\n".join(lines[:8]) + (f"\n…and {len(lines) - 8} more" if len(lines) > 8 else "")
        result = {"sent": 0, "failed": 0}
        if settings()["push_enabled"]:
            result = send_all({"title": title, "body": body, "tag": "ha-lab-digest", "url": "/monitor#alerts", "t": time.time()})
        DIGEST["last_sent"] = {"t": time.time(), "title": title, **result}
        _history("digest", title + (f" — pushed to {result['sent']}" if settings()["push_enabled"] else " — push is off"), lines)


# ------------------------------------------------------------------ logs (read-only)
def container_logs(vm_id, container, lines=200, minutes=60):
    ms = _frames()[1]
    m = ms.get(vm_id)
    if not m or not m.get("frame"):
        return 400, {"error": "unknown machine, or no data from it yet"}
    known = {c.get("full") for c in m["frame"].get("containers", [])}
    if not CONTAINER_RE.match(container or "") or container not in known:
        return 400, {"error": "only HA-lab containers currently on that machine can be read"}
    lines = max(20, min(int(lines), 1000)); minutes = max(1, min(int(minutes), 1440))
    if CTX.get("logs"):          # the cloud monitor reads logs through the Docker API, not SSH
        return CTX["logs"](vm_id, container, lines, minutes)
    machine = next(x for x in CTX["machines"] if x["id"] == vm_id)
    rc, out = CTX["run"](machine, f"sudo docker logs --since {minutes}m --tail {lines} --timestamps {container} 2>&1", timeout=40)
    return 200, {"ok": rc == 0, "text": mask(out) or "(no log lines in that window)"}


SECRET_RE = re.compile(r"(?i)\b(password|passwd|secret|token|key|requirepass)\b(\s*[=:]\s*|\s+)\S+")


def mask(text):
    return SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text or "")


def state():
    with LOCK:
        probs = sorted(({"key": k, **v} for k, v in PROBLEMS.items()), key=lambda p: p["since"])
        pending = len(PENDING["new"]) + len(PENDING["resolved"])
    return {"problems": probs, "pending": pending, "digest_every": DIGEST_EVERY, "next_digest": DIGEST["next"],
            "last_digest": DIGEST["last_sent"], "settings": settings(), "push_ready": CRYPTO,
            "subscribers": public_subscribers(), "history": HISTORY[-80:][::-1]}


def start(state_json, run, machines, logs=None):
    CTX.update(state_json=state_json, run=run, machines=machines, logs=logs)
    HISTORY.extend(_load(HISTORY_FILE, [])[-500:])
    if CRYPTO:
        vapid_key()
    threading.Thread(target=detect_loop, daemon=True).start()
    threading.Thread(target=digest_loop, daemon=True).start()
