"""Pure health checks shared by the watcher, agent and local chat."""
import re
import time

VMS = ("mumbai", "hyderabad")
_IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


_SECRET = re.compile(r"(?i)\b(password|passwd|secret|token|key)\b\s*[=:]\s*\S+|\b[A-Za-z0-9_\-]{40,}\b")


def mask(text: str) -> str:
    """IP addresses and anything that looks like a secret or a long token/id never reach a model."""
    return _SECRET.sub(lambda m: f"{m.group(1)}=<hidden>" if m.group(1) else "<long-id>", _IP.sub("<ip>", text))


def resource_issues(machine: dict) -> list[str]:
    """Capacity warnings only; unavailable readings cannot establish recovery or current health."""
    if not machine.get("frame"):
        return ["resource readings unavailable; current capacity cannot be confirmed"]
    r = (machine.get("frame") or {}).get("resources")
    if r is None:  # Compatibility with older collectors; status still says readings unavailable.
        return []
    age = machine.get("age")
    if (machine.get("link") != "live" or age is None or age > 15
            or time.time() - r.get("observed_at", 0) > 15):
        return ["resource readings unavailable or stale; current capacity cannot be confirmed"]
    issues = []
    values = [("CPU", r.get("cpu_percent")), ("RAM", (r.get("memory") or {}).get("used_percent"))]
    disks = r.get("disks") or []
    if not disks:
        issues.append("storage readings unavailable")
    for disk in disks:
        values.append((f"storage {disk['mount']}", disk.get("used_percent")))
        if disk.get("inode_percent") is not None:
            values.append((f"inodes {disk['mount']}", disk["inode_percent"]))
    for label, value in values:
        if value is None:
            issues.append(f"{label} reading unavailable")
        elif value >= 85:
            issues.append(f"{label} {value:.1f}% used (warning threshold 85%)")
    return issues


# ---------- the rules: plain code, no model ----------
def check(state: dict) -> list[dict]:
    """Every problem in the lab right now, as {key, level, text}. level: crit (users or orders affected) or warn."""
    out: list[dict] = []
    add = lambda key, level, text: out.append({"key": key, "level": level, "text": text})
    machines = {m["id"]: m for m in state.get("machines", [])}
    frames = {}
    for mid, m in machines.items():
        f = m.get("frame") or {}
        capacity = resource_issues(m)
        if capacity:
            add(f"resource:{mid}", "warn", f"{m['name']}: " + "; ".join(capacity))
        if m.get("link") != "live" or not f:
            add(f"link:{mid}", "warn", f"{m['name']}: the panel has no live view of it (link {m.get('link')!r}). "
                                       "The VM may be down, or this PC's connection to it is.")
            continue
        if m.get("age") is not None and m["age"] > 15:
            add(f"stale:{mid}", "warn", f"{m['name']}: last state is {m['age']:.0f} s old.")
        frames[mid] = f
        if f.get("crashed"):
            add(f"crashed:{mid}", "crit", f"{m['name']}: a lab crash test is active (cut off on purpose).")
        if f.get("docker") not in ("active", None):
            add(f"docker:{mid}", "crit", f"{m['name']}: Docker Swarm state is {f.get('docker')!r}.")

    for vm in VMS:
        f = frames.get(vm)
        if not f:
            continue
        name = machines[vm]["name"]
        lb = f.get("lb") or ""
        if not lb.startswith("ok"):
            add(f"lb:{vm}", "crit", f"{name}: HAProxy health is {lb or 'not answering'!r}; this VM can't serve users.")
        else:
            local = re.search(r"local=(\d+)", lb)
            if local and int(local.group(1)) < 2:
                add(f"lblocal:{vm}", "warn", f"{name}: only {local.group(1)} of 2 local APIs healthy ({lb}).")
        if f.get("tunnel_paused"):
            add(f"tunnelpaused:{vm}", "warn", f"{name}: the guard paused this VM's shared tunnel (its HAProxy failed checks).")
        elif f.get("tunnel") is not None and f["tunnel"] < 4:
            add(f"tunnel:{vm}", "warn", f"{name}: {f['tunnel']} of 4 Cloudflare tunnel links up.")
        feed = f.get("feed")
        if not feed:
            add(f"feed:{vm}", "crit", f"{name}: no API answered /whoami through HAProxy.")
        elif feed.get("tick") and f.get("ts"):
            behind = f["ts"] * 4 - int(feed["tick"])        # prices: one tick per 0.25 s since 00:00 UTC
            if behind > 40:
                add(f"tick:{vm}", "warn", f"{name}: prices about {behind / 4:.0f} s behind the clock.")

    cluster = frames.get("hyderabad") or frames.get("mumbai") or frames.get("micro")
    if cluster:
        nodes = cluster.get("nodes", [])
        for n in nodes:
            if n.get("status") != "Ready":
                add(f"node:{n['host']}", "crit", f"Swarm node {n['host']} is {n.get('status')}.")
        if nodes and not any(n.get("manager") == "Leader" for n in nodes):
            add("leader", "crit", "Swarm has no leader: no failover decisions can be made.")
        for s in cluster.get("services", []):
            a, _, b = s.get("replicas", "").partition("/")
            if a.isdigit() and b.isdigit() and int(a) < int(b):
                level = "crit" if s["name"].startswith(("pg", "journal", "api", "haproxy")) else "warn"
                add(f"svc:{s['name']}", level, f"Service {s['name']} has {s['replicas']} replicas running.")

    pgs = {vm: frames[vm].get("pg") for vm in VMS if vm in frames and frames[vm].get("pg")}
    primaries = [vm for vm, p in pgs.items() if p.get("role") == "primary"]
    if len(pgs) == 2 and len(primaries) != 1:
        add("pg:primaries", "crit", f"Postgres has {len(primaries)} primaries ({', '.join(primaries) or 'none'}): "
                                    "trades stay in the journals until there is exactly one.")
    for vm in primaries:
        p = pgs[vm]
        if p.get("ro") == "on":
            add("pg:readonly", "crit", f"The Postgres primary on {vm} is read-only (fenced): database writes are paused; "
                                       "orders still confirm in the journals.")
        if p.get("sync") != "*":
            add("pg:async", "warn", f"The primary on {vm} is not synchronous: a trade is on one VM only until copied.")
    for vm, p in pgs.items():
        if p.get("role") == "standby" and p.get("recv") != "streaming":
            add("pg:standby", "warn", f"The standby on {vm} is not streaming (receiver {p.get('recv') or 'stopped'!r}).")
    counts = [p.get("trades") for p in pgs.values() if p.get("trades") is not None]
    if len(counts) == 2 and abs(counts[0] - counts[1]) > 5:
        add("pg:lag", "warn", f"Trade counts differ between the two databases ({counts[0]} vs {counts[1]}).")

    micro = frames.get("micro")
    if micro is not None:
        journal = [c for c in micro.get("containers", []) if "journal" in c.get("name", "")]
        if not journal or not str(journal[0].get("status", "")).startswith("Up"):
            add("journal:micro", "crit", "Journal 3 on micro-lb-2 is not running: orders need both VM journals now.")
    return out


