"""Answer standalone live-status questions from the panel snapshot."""
import re
from datetime import datetime, timedelta, timezone

from labchecks import check, mask

IST = timezone(timedelta(hours=5, minutes=30))
HEALTH = re.compile(r"(?:how is the lab(?: doing)?|is the lab healthy|(?:show(?: me)? |check )?(?:(?:current|live|overall) )?lab (?:status|health)|(?:current |live )?status of the lab)(?: (?:right )?now)?")
TUNNELS = re.compile(r"(?:when (?:were (?:the )?tunnels? last checked|(?:were )?(?:the )?tunnels? checked last|last checked (?:for )?(?:the )?tunnels?)|(?:show(?: me)? |check )?(?:(?:current|live) )?tunnel (?:status|health)|(?:are (?:the )?tunnels? (?:up|healthy|connected)))(?: (?:right )?now)?")
METRIC = r"(?:cpu|ram|memory|disk|storage|swap|load|uptime|vm resources|resources)"
VM = r"(?:mumbai|hyderabad|micro(?:-lb-2)?)(?: vm)?"
METRICS = rf"{METRIC}(?:(?:, ?(?:and )?| and | / ){METRIC})*"
MEASUREMENTS = re.compile(
    rf"(?:show(?: me)? |check |what is (?:the )?|tell (?:me )?about |give me )?"
    rf"(?:current |live )?(?:(?P<first>{VM}) )?(?P<metrics>{METRICS})(?: usage| status| readings)?"
    rf"(?: (?:for|on|of) (?P<last>{VM}|all(?: three| 3)?(?: vms| machines)?))?(?: (?:right )?now)?"
)


def fresh(machine):
    age = machine.get("age")
    return machine.get("link") == "live" and age is not None and age <= 15 and bool(machine.get("frame"))


def clock(timestamp):
    return datetime.fromtimestamp(timestamp, IST).strftime("%H:%M:%S IST")


def answer(question, snapshot):
    """Return a live answer, or None to hand the full question to the agent."""
    q = " ".join(question.lower().strip().rstrip("?!. ").split())
    health, tunnel, metrics = HEALTH.fullmatch(q), TUNNELS.fullmatch(q), MEASUREMENTS.fullmatch(q)
    if not (health or tunnel or metrics):
        return None
    if metrics and metrics["first"] and metrics["last"]:
        return None
    state = snapshot()
    machines = state["machines"]
    now = state["now"]
    if health:
        # Unknown and stale frames are excluded from the current health checks.
        current = dict(state, machines=[m if fresh(m) else dict(m, frame=None) for m in machines])
        issues = check(current)
        lines = [f"**Lab status at {clock(now)}**"]
        for m in machines:
            if not fresh(m):
                lines.append(f"- **{m['name']}** — live readings unavailable.")
                continue
            f = m["frame"]
            label = "lab crash test active" if f.get("crashed") else "reporting"
            if m["id"] != "micro":
                label += ". API answered via HAProxy" if f.get("feed") else ". No API response via HAProxy"
            lines.append(f"- **{m['name']}** — {label} · frame received {m['age']:.1f} s ago.")
        if issues:
            lines.append("")
            lines.extend(f"- **{'Alert' if p['level'] == 'crit' else 'Warning'}** — {p['text']}" for p in issues)
        elif machines:
            lines.append("\nNo issues flagged by the panel’s current checks.")
        else:
            lines.append("\nNo VM readings available.")
    elif tunnel:
        lines = ["**Latest shared Cloudflare tunnel readings**"]
        for m in machines:
            if m["id"] == "micro":
                continue
            f = m.get("frame") or {}
            links = f.get("tunnel")
            if links is None or m.get("age") is None:
                lines.append(f"- **{m['name']}** — no tunnel reading available.")
                continue
            when = clock(now - m["age"])
            paused = " · paused by the guard" if f.get("tunnel_paused") else ""
            stale = " · stale" if not fresh(m) else ""
            lines.append(f"- **{m['name']}** — {links} of 4 links up{paused}{stale}. Panel received frame at {when} ({m['age']:.1f} s ago).")
    else:
        scope = metrics["first"] or metrics["last"] or "all"
        if not scope.startswith("all"):
            machines = [m for m in machines if m["id"] == scope.split()[0].removesuffix("-lb-2")]
        names = set(re.findall(METRIC, metrics["metrics"]))
        lines = ["**VM resource readings**"]
        for m in machines:
            r = (m.get("frame") or {}).get("resources") or {}
            observed = r.get("observed_at")
            if not observed:
                lines.append(f"- **{m['name']}** — readings unavailable.")
                continue
            stale = not fresh(m) or now - observed > 15
            lines.append(f"\n**{m['name']}** · measured {clock(observed)}" + (" · stale" if stale else ""))
            lines.extend(resource_lines(r, names))
    return mask("\n".join(lines))


def resource_lines(r, names):
    all_metrics = bool(names & {"resources", "vm resources"})

    def percent(value):
        return "unavailable" if value is None else f"{value:.1f}%"

    def gib(value):
        return f"{value / 1024**3:.2f} GiB"

    if all_metrics or "cpu" in names:
        yield f"- CPU {percent(r.get('cpu_percent'))}"
    if all_metrics or names & {"ram", "memory"}:
        ram = r.get("memory") or {}
        space = f" · {gib(ram['available_bytes'])} available" if "available_bytes" in ram else ""
        yield f"- RAM {percent(ram.get('used_percent'))}{space}"
    if all_metrics or names & {"disk", "storage"}:
        for disk in r.get("disks", []):
            yield f"- Disk {disk['mount']} · {percent(disk['used_percent'])} used · {gib(disk['available_bytes'])} available"
        if not r.get("disks"):
            yield "- Disk readings unavailable"
    if all_metrics or "swap" in names:
        swap = r.get("swap") or {}
        yield "- Swap not configured" if swap.get("total_bytes") == 0 else f"- Swap {percent(swap.get('used_percent'))}"
    if all_metrics or "load" in names:
        load = " / ".join(f"{n:.2f}" for n in r.get("load", [])) or "unavailable"
        yield f"- Load over 1, 5 and 15 minutes · {load}"
    if all_metrics or "uptime" in names:
        uptime = r.get("uptime_seconds")
        yield "- Uptime unavailable" if uptime is None else f"- Uptime {uptime / 86400:.1f} days"
