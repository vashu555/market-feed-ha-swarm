"""Host stats agent for the HA Lab Monitor: this VM's CPU, memory, load and disk as JSON.

Runs as a tiny container on the Hyderabad and micro VMs (Mumbai's monitor reads its own host directly),
published on the VM's NetBird address only, so only the lab's machines can reach it. Read-only and
GET-only: it reads /proc (which shows the host's numbers in a container) and the free space of the
disk under Docker's data directory (the container's root), and answers GET / with the numbers.
"""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LAST = {}
PREV = {}


def sample():
    r = {"disks": []}
    with open("/proc/stat") as f:
        p = [int(x) for x in f.readline().split()[1:9]]
    total, idle = sum(p), p[3] + p[4]
    if PREV:
        d, di = total - PREV["t"], idle - PREV["i"]
        r["cpu_percent"] = round(100 * (d - di) / d, 1) if d > 0 else None
    PREV.update(t=total, i=idle)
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
    sw, sf = mem.get("SwapTotal", 0), mem.get("SwapFree", 0)
    r["swap"] = {"total_bytes": sw, "used_bytes": sw - sf, "used_percent": 100 * (sw - sf) / sw if sw else None}
    st = os.statvfs("/")
    used, avail = (st.f_blocks - st.f_bfree) * st.f_frsize, st.f_bavail * st.f_frsize
    r["disks"].append({"mount": "/", "total_bytes": st.f_blocks * st.f_frsize, "used_bytes": used, "available_bytes": avail,
                       "used_percent": -(-100 * used // (used + avail)) if used + avail else 0})
    with open("/proc/uptime") as f:
        r["uptime_seconds"] = float(f.read().split()[0])
    r["observed_at"] = time.time()
    return r


def loop():
    while True:
        try:
            LAST["r"] = sample()
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            pass
        time.sleep(2)


class Handler(BaseHTTPRequestHandler):
    server_version = "hamon-agent"
    sys_version = ""

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps(LAST.get("r") or {}).encode() if self.path == "/" else b'{"error":"not found"}'
        self.send_response(200 if self.path == "/" else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    threading.Thread(target=loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 9100), Handler).serve_forever()
