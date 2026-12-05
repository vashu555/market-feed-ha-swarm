"""Read-only tools for the market-lab agents.

Everything comes from the web control panel's state API (http://127.0.0.1:8766/api/state by default), which already
streams each VM's state over SSH. The agents get no SSH keys, no panel token and no buttons: they can look, not touch.
IP addresses are masked before anything reaches a model.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from adk import requires
from labchecks import check, mask, resource_issues

PANEL_URL = os.environ.get("PANEL_URL", "http://127.0.0.1:8766").rstrip("/")
RESULTS_DIR = Path(os.environ.get("LOADTEST_RESULTS", Path(__file__).resolve().parent.parent / "loadtest" / "results"))
IST = timezone(timedelta(hours=5, minutes=30))
def ist(ts: float) -> str:
    return datetime.fromtimestamp(ts, IST).strftime("%H:%M:%S")


class PanelDown(RuntimeError):
    pass


def panel_state(timeout: float = 5) -> dict:
    try:
        with urllib.request.urlopen(PANEL_URL + "/api/state", timeout=timeout) as r:
            return json.load(r)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise PanelDown(f"The control panel is not answering at {PANEL_URL} ({e}). Start it with start-panel.cmd.") from e


def resource_text(machine: dict) -> str:
    r = (machine.get("frame") or {}).get("resources") or {}
    if not r.get("observed_at"):
        return "VM resources: readings unavailable."
    age = max(0, time.time() - r["observed_at"])
    stale = machine.get("link") != "live" or machine.get("age") is None or machine["age"] > 15 or age > 15
    pct = lambda n: f"{n:.1f}%" if n is not None else "unknown"
    gib = lambda n: f"{n / 1024**3:.2f} GiB" if n is not None else "unknown"
    mem, swap = r.get("memory") or {}, r.get("swap") or {}
    lines = [f"Host resources (whole VM): observed {datetime.fromtimestamp(r['observed_at'], IST):%Y-%m-%d %H:%M:%S} IST; "
             f"{age:.0f} s old at tool read; {'STALE, not current' if stale else 'fresh at tool read'}.",
             f"CPU {pct(r.get('cpu_percent'))}, {r.get('cores', '?')} logical CPUs, "
             f"sample {r.get('cpu_sample_seconds', '?')} s; load 1/5/15 min {r.get('load', 'unknown')}; "
             f"uptime {r.get('uptime_seconds', '?')} s.",
             f"RAM {pct(mem.get('used_percent'))}: {gib(mem.get('used_bytes'))} used / {gib(mem.get('total_bytes'))} total, "
             f"{gib(mem.get('available_bytes'))} available (Linux MemAvailable).",
             "Swap: not configured." if swap.get('total_bytes') == 0 else
             f"Swap {pct(swap.get('used_percent'))}: {gib(swap.get('used_bytes'))} used / {gib(swap.get('total_bytes'))} total."]
    for d in r.get("disks", []):
        lines.append(f"Storage {d['mount']} ({d['filesystem']}): {pct(d['used_percent'])}, "
                     f"{gib(d['used_bytes'])} used / {gib(d['total_bytes'])} total; "
                     f"{gib(d['available_bytes'])} available; inodes {pct(d.get('inode_percent'))}.")
    if not r.get("disks"):
        lines.append("Storage readings unavailable.")
    return "\n".join(lines)


# ---------- tools the agents may call ----------
@requires("lab:read")
def lab_health() -> str:
    """Check the whole market lab against fixed rules and list every problem (crit = users or orders affected)."""
    problems = check(panel_state())
    if not problems:
        return "All checks pass: both VMs serving, one synchronous Postgres primary with a streaming standby, 3 journals."
    return "\n".join(f"[{p['level']}] {p['text']}" for p in problems)


@requires("lab:read")
def lab_status() -> str:
    """The current state of each machine: Swarm nodes, services, HAProxy, tunnels, prices and Postgres."""
    state = panel_state()
    lines = []
    for m in state.get("machines", []):
        f = m.get("frame") or {}
        lines.append(f"== {m['name']} (link {m.get('link')}, {m.get('age')} s old)")
        if not f:
            continue
        lines.append(f"docker {f.get('docker')}; crashed {f.get('crashed')}; HAProxy {f.get('lb')!r}; "
                     f"tunnel links {f.get('tunnel')}{' (paused)' if f.get('tunnel_paused') else ''}")
        if f.get("feed"):
            lines.append(f"served by {f['feed'].get('api')} on {f['feed'].get('region')}, tick {f['feed'].get('tick')}")
        if f.get("pg"):
            p = f["pg"]
            lines.append(f"postgres {p['name']}: {p['role']}, read-only {p['ro']}, sync {p['sync']!r}, "
                         f"standbys streaming {p['streaming']}, trades {p['trades']}, receiver {p['recv']!r}")
        lines.append(resource_text(m))
        lines.append("containers: " + ", ".join(f"{c['name']} {c['status']}" for c in f.get("containers", [])))
    first = next((m["frame"] for m in state.get("machines", []) if m.get("frame")), None)
    if first:
        lines.append("== Swarm")
        lines.append("nodes: " + ", ".join(f"{n['host']} {n['status']}/{n['avail']}/{n['manager']}" for n in first["nodes"]))
        lines.append("services: " + ", ".join(f"{s['name']} {s['replicas']}" for s in first["services"]))
        lines.append(f"pg-primary label on: {first.get('pg_label')}")
    return mask("\n".join(lines))


@requires("lab:read")
def vm_resources(machine: str = "all") -> str:
    """Latest host CPU, RAM, swap, storage, inodes, load and uptime for all VMs or mumbai/hyderabad/micro. No remote command."""
    if machine not in ("all", "mumbai", "hyderabad", "micro"):
        return "Choose all, mumbai, hyderabad or micro."
    machines = [m for m in panel_state().get("machines", []) if machine == "all" or m["id"] == machine]
    return mask("\n\n".join(f"== {m['name']}\n{resource_text(m)}" for m in machines)) or "No VM readings available."


@requires("lab:read")
def lab_events(minutes: int = 30) -> str:
    """What happened in the last N minutes (IST): button presses in the panel and the guards' own log lines."""
    state = panel_state()
    since = time.time() - max(1, min(int(minutes), 24 * 60)) * 60
    rows = [e for e in state.get("log", []) if (e.get("start") or 0) >= since]
    if not rows:
        return f"Nothing logged in the last {minutes} minutes."
    return mask("\n".join(f"{ist(e['start'])} {e['label']} [{e['status']}]: {e.get('out', '')}"[:600] for e in rows))


ALERTS_LOG = Path(__file__).resolve().parent / "alerts.log"


@requires("lab:read")
def lab_alerts(minutes: int = 60) -> str:
    """The watcher's alerts and recoveries in the last N minutes (IST). Kept on disk, so it covers panel restarts."""
    if not ALERTS_LOG.is_file():
        return "The watcher has not written any alerts (agents/alerts.log does not exist; is watch.cmd running?)."
    since = datetime.now(IST) - timedelta(minutes=max(1, min(int(minutes), 7 * 24 * 60)))
    rows = []
    for line in ALERTS_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            at = datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
        except ValueError:
            if rows:
                rows.append(line)            # continuation of an explanation
            continue
        if at >= since:
            rows.append(line)
    return mask("\n".join(rows)[-12000:]) if rows else f"No alerts in the last {minutes} minutes."


@requires("lab:read")
def site_check() -> str:
    """Load each public address's /health once and report the status code and time taken."""
    urls = panel_state().get("urls") or []
    out = []
    for base in urls:
        t = time.perf_counter()
        try:
            req = urllib.request.Request(base.rstrip("/") + "/health", headers={"User-Agent": "market-lab-agent"})
            with urllib.request.urlopen(req, timeout=8) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        except (urllib.error.URLError, OSError) as e:
            code = f"no answer ({type(e).__name__})"
        out.append(f"{base}/health -> {code} in {(time.perf_counter() - t) * 1000:.0f} ms")
    return "\n".join(out) or "No public addresses are configured in the panel (PUBLIC_URLS)."


@requires("results:read")
def list_results() -> str:
    """List the load-test result folders, newest first."""
    if not RESULTS_DIR.is_dir():
        return f"No results folder at {RESULTS_DIR.name}."
    runs = sorted((p for p in RESULTS_DIR.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
    return "\n".join(p.name for p in runs[:30]) or "No load-test runs yet."


@requires("results:read")
def read_result(run: str = "latest") -> str:
    """Read one load-test run's summary.json and report.md ('latest' for the newest)."""
    if not RESULTS_DIR.is_dir():
        return "No results folder."
    runs = sorted((p for p in RESULTS_DIR.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
    by_name = {p.name: p for p in runs}                    # only real run folders: no paths, no '..'
    pick = runs[0] if run == "latest" and runs else by_name.get(run)
    if pick is None:
        return f"No run named {run!r}. Use list_results."
    parts = []
    for name in ("summary.json", "report.md"):
        f = pick / name
        if f.is_file():
            parts.append(f"--- {name}\n{f.read_text(encoding='utf-8', errors='replace')[:15000]}")
    return mask(f"run {pick.name}\n" + "\n".join(parts)) if parts else f"{pick.name} has no summary.json or report.md."


# ---------- the timeline: panel events + watcher alerts, with durations worked out in code ----------
# (start pattern, end pattern, what the period means). Group 1 names the VM / thing so starts and ends pair up.
PAIRS = [
    (r"^Crash (\w+) \(lab only\)", r"^Bring (\w+) back from the crash", "{0} cut off from the Swarm (crash test)"),
    (r"^Lose (\w+)$", r"^Bring (\w+) back$", "{0} drained (its market containers moved away)"),
    (r"^(\w+): freeze HAProxy", r"^(\w+): unfreeze HAProxy", "HAProxy on {0} frozen"),
    (r"^(Stop) the voter", r"^(Start) the voter", "voter (micro-lb-2) stopped"),
    (r"Guard on (\w+) VM: .*-> ASYNCHRONOUS", r"Guard on (\w+) VM: .*-> SYNCHRONOUS",
     "database on {0} ran alone (async: trades on one VM only)"),
    # Paused on one VM, resumed on either (a promotion on the other VM also ends it): one key for both.
    (r"(Guard) on \w+ VM: .*made read-only", r"(Guard) on \w+ VM: .*(writes allowed|PROMOTED)",
     "database writes paused (orders still confirmed by the journals)"),
]


def _events(minutes: int) -> list[tuple[float, str]]:
    """(epoch, text) from the panel's log and the watcher's alerts, oldest first."""
    since = time.time() - minutes * 60
    rows: list[tuple[float, str]] = []
    try:
        for e in panel_state().get("log", []):
            if (e.get("start") or 0) >= since:
                out = (e.get("out") or "").replace("\n", " ")
                rows.append((e["start"], f"{e['label']}: {out}" if e.get("status") == "guard"
                             else f"{e['label']} [{e.get('status')}]: {out}"))
    except PanelDown as e:
        rows.append((time.time(), f"(panel not answering: {e})"))
    if ALERTS_LOG.is_file():
        for line in ALERTS_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                at = datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST).timestamp()
            except ValueError:
                continue
            if at >= since and " EXPLAIN " not in line[:40]:
                rows.append((at, "Watcher " + " ".join(line[25:].split(None, 2)[:1]) + ": " + line[41:].strip()))
    return sorted(rows, key=lambda r: r[0])   # by time only: same-second lines keep the order they were logged in


def _fmt_dur(s: float) -> str:
    s = int(round(s))
    return f"{s} s" if s < 120 else f"{s // 60} min {s % 60} s" if s < 7200 else f"{s / 3600:.1f} h"


def timeline_text(minutes: int) -> str:
    rows = _events(minutes)
    if not rows:
        return f"Nothing logged in the last {minutes} minutes (panel events and watcher alerts both empty)."
    open_: dict[tuple, float] = {}
    periods = []
    for at, text in rows:
        for i, (start, end, what) in enumerate(PAIRS):
            m = re.search(end, text)
            if m and (i, m.group(1)) in open_:
                t0 = open_.pop((i, m.group(1)))
                periods.append(f"- {what.format(m.group(1))}: {ist(t0)} -> {ist(at)} = {_fmt_dur(at - t0)}")
                continue
            m = re.search(start, text)
            if m:
                open_.setdefault((i, m.group(1)), at)
        if text.startswith("Watcher ALERT"):
            open_.setdefault(("alert", text[15:]), at)
        elif text.startswith("Watcher RECOVERED") and ("alert", text[19:]) in open_:
            t0 = open_.pop(("alert", text[19:]))
            periods.append(f"- alert '{text[19:]}': {ist(t0)} -> {ist(at)} = {_fmt_dur(at - t0)}")
    for key, t0 in open_.items():
        label = PAIRS[key[0]][2].format(key[1]) if key[0] != "alert" else f"alert '{key[1]}'"
        periods.append(f"- {label}: since {ist(t0)}, NOT ended yet ({_fmt_dur(time.time() - t0)} so far)")
    day = lambda t: datetime.fromtimestamp(t, IST).strftime("%m-%d %H:%M:%S")
    return mask("Durations (worked out from the logs; use these, never estimate):\n" + ("\n".join(periods) or "- none")
                + "\n\nEvents, oldest first (IST):\n" + "\n".join(f"{day(t)} {x}"[:500] for t, x in rows[-120:]))


@requires("lab:read")
def lab_timeline(minutes: int = 60) -> str:
    """Everything that happened in the last N minutes, oldest first, from the panel (button presses, the guards'
    database decisions) and the watcher (alerts, recoveries), with how long each outage lasted already worked out."""
    return timeline_text(max(1, min(int(minutes), 7 * 24 * 60)))


# ---------- deeper read-only tools, run by the panel over SSH (fixed commands only) ----------
def panel_get(path: str, **params) -> str:
    try:
        port, token = (Path(__file__).resolve().parent / ".state" / "panel-read-token").read_text().split()
    except (OSError, ValueError):
        return "The panel has not shared its read token: restart start-panel.cmd."
    url = f"http://127.0.0.1:{port}{path}?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"X-Read-Token": token}), timeout=60) as r:
            return mask(json.load(r).get("text", ""))[-14000:]
    except urllib.error.HTTPError as e:
        return mask(e.read().decode("utf-8", "replace"))[:500]
    except (urllib.error.URLError, OSError) as e:
        return f"The panel is not answering ({e})."


@requires("lab:read")
def service_logs(service: str, minutes: int = 30) -> str:
    """The last log lines (UTC timestamps) of one Swarm service, e.g. api, haproxy, guard, tunnel, pg_mumbai,
    pg_hyderabad, journal_mumbai, journal_hyderabad, redis_mumbai, generator_hyderabad, vmtunnel_mumbai."""
    return panel_get("/api/logs", service=service, minutes=minutes)


@requires("lab:read")
def sudo_log(machine: str, minutes: int = 1440) -> str:
    """Commands people ran with sudo on one machine (mumbai, hyderabad or micro): who restarted or stopped what.
    The panel's own read-only queries are left out."""
    raw = panel_get("/api/sudolog", machine=machine, minutes=minutes)
    # 2026-12-01T03:42:27+00:00 host sudo[1]:   ubuntu : PWD=... ; COMMAND=/usr/bin/bash /var/tmp/mkt-crash.sh crash
    #   -> 12-01 09:12:27 IST  ubuntu: bash /var/tmp/mkt-crash.sh crash     (converted in code, so the model needn't)
    out = []
    for line in raw.splitlines():
        m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)([+-]\d\d:?\d\d)\s+\S+\s+sudo\[\d+\]:\s+(\S+)\s*:.*?COMMAND=(.*)$", line)
        if not m:
            out.append(line)
            continue
        at = datetime.fromisoformat(m.group(1) + m.group(2)).astimezone(IST)
        cmd = re.sub(r"^/usr/s?bin/|^/bin/", "", m.group(4))
        out.append(f"{at:%m-%d %H:%M:%S} IST  {m.group(3)}: {cmd}")
    note = "\n(mkt-crash.sh crash = the panel's 'Crash' button; it undoes itself after 15 minutes unless restored earlier.)" \
        if "mkt-crash.sh" in raw else ""
    return "\n".join(out) + note


@requires("lab:read")
def db_check() -> str:
    """Ask both Postgres servers directly: which is primary, trade counts, the last trade, and replication."""
    return panel_get("/api/dbcheck")


# ---------- memory: the incident notebook ----------
INCIDENTS = Path(__file__).resolve().parent / "incidents.md"


@requires("lab:read")
def past_incidents(days: int = 30) -> str:
    """Short notes about earlier incidents (what happened, cause, recovery), newest last. Use it to spot repeats."""
    if not INCIDENTS.is_file():
        return "No incident notes yet."
    since = (datetime.now(IST) - timedelta(days=max(1, min(int(days), 365)))).strftime("%Y-%m-%d")
    blocks = [b for b in INCIDENTS.read_text(encoding="utf-8", errors="replace").split("\n## ") if b.strip()]
    keep = [b for b in blocks if b.lstrip("# ")[:10] >= since]
    return mask("\n## ".join(keep)[-8000:]) if keep else f"No incident notes in the last {days} days."


# ---------- actions: proposed only; a person clicks Yes in the panel ----------
SAFE_ACTIONS = {
    "unfreeze:mumbai": "Unfreeze HAProxy on Mumbai", "unfreeze:hyderabad": "Unfreeze HAProxy on Hyderabad",
    "uncrash:mumbai": "Bring Mumbai back from a crash test", "uncrash:hyderabad": "Bring Hyderabad back from a crash test",
    "activate:mumbai": "Bring Mumbai back after 'Lose Mumbai'", "activate:hyderabad": "Bring Hyderabad back after 'Lose Hyderabad'",
    "voter_on": "Start the voter (micro-lb-2) again",
}
PROPOSALS: list[dict] = []


def precondition(action: str) -> str:
    """'' if the step fits the lab's state right now, else why it would not help. Checked in code, not by the model."""
    try:
        s = panel_state()
    except PanelDown as e:
        return str(e)
    machines = {m["id"]: m for m in s.get("machines", [])}
    kind, _, vm = action.partition(":")
    f = (machines.get(vm) or {}).get("frame") or {}
    nodes = next((m["frame"]["nodes"] for m in machines.values() if m.get("frame") and m["frame"].get("nodes")), [])
    if kind == "unfreeze":
        return "" if not str(f.get("lb", "")).startswith("ok") or f.get("tunnel_paused") else \
            f"HAProxy on {vm} is answering ({f.get('lb')!r}), so it is not frozen."
    if kind == "uncrash":
        return "" if f.get("crashed") else f"No crash test is active on {vm}."
    if kind == "activate":
        node = (machines.get(vm) or {}).get("node")
        drained = any(n.get("host") == node and n.get("avail") == "Drain" for n in nodes)
        return "" if drained else f"{vm} is not drained ('Bring back' only undoes 'Lose {vm.title()}')."
    if action == "voter_on":
        micro = machines.get("micro") or {}
        node = next((n for n in nodes if n.get("host") == micro.get("node")), {})
        up = micro.get("link") == "live" and (micro.get("frame") or {}).get("docker") == "active" and node.get("status") == "Ready"
        return "" if not up else "The voter is already running."
    return "Unknown action."


@requires("lab:propose")
def propose_action(action: str, reason: str) -> str:
    """Suggest ONE recovery step to the person. It does NOT run: they get a Yes button. Allowed actions:
    unfreeze:mumbai, unfreeze:hyderabad, uncrash:mumbai, uncrash:hyderabad, activate:mumbai, activate:hyderabad,
    voter_on."""
    if action not in SAFE_ACTIONS:
        return f"Not allowed: {action!r}. Only these can be proposed: {', '.join(SAFE_ACTIONS)}. Describe other steps in words."
    why_not = precondition(action)
    if why_not:
        return f"Not proposed: {why_not} Describe the right step in words instead."
    if action not in [p["action"] for p in PROPOSALS]:
        PROPOSALS.append({"action": action, "reason": reason[:300]})
    return f"Proposed '{SAFE_ACTIONS[action]}'. NOTHING has run: the person sees a Yes button and decides."


LAB_TOOLS = [lab_health, lab_status, vm_resources, lab_timeline, lab_events, lab_alerts, site_check, service_logs, sudo_log, db_check,
             past_incidents, propose_action]
RESULT_TOOLS = [list_results, read_result]
