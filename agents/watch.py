"""Watch the market lab and raise alerts. The rules are plain code (labtools.check), so alerts never depend on a model.

    python watch.py                 check every 30 s until closed
    python watch.py --once          one check, print it, exit (0 = healthy, 1 = problems)

- A problem must be seen on 2 checks in a row before it alerts, and gone on 2 in a row before "recovered" (no flapping).
- Every alert and recovery goes to agents/alerts.log and this window.
- ALERT_WEBHOOK_URL set: each one is also POSTed there as JSON {time, event, level, text} (e.g. an n8n webhook that
  forwards to your phone).
- A model key set: on a new critical problem, the lab-doctor agent writes a short explanation under the alert
  (at most one every 5 minutes, so a bad hour can't run up a bill).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from desktop_notify import VMNotifications, delivery_log
from ask import load_env_file
from labtools import IST, PanelDown, check, panel_state

load_env_file()                          # agents/.env: model keys, ALERT_WEBHOOK_URL
HERE = Path(__file__).resolve().parent
LOG = HERE / "alerts.log"
INTERVAL = float(os.environ.get("WATCH_SECONDS", "30"))
CONFIRM = 2
EXPLAIN_EVERY = 300
WEBHOOK = os.environ.get("ALERT_WEBHOOK_URL", "").strip()


def now() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def record(event: str, level: str, text: str, log: Path | None = None) -> None:
    line = f"{now()}  {event:<9} {level:<4}  {text}"
    print(line, flush=True)
    with (log or LOG).open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    if WEBHOOK:
        body = json.dumps({"time": now(), "event": event, "level": level, "text": text}).encode()
        req = urllib.request.Request(WEBHOOK, data=body, method="POST", headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=10).close()
        except OSError as e:
            print(f"{now()}  (webhook failed: {e})", flush=True)


def current() -> list[dict]:
    try:
        return check(panel_state())
    except PanelDown as e:
        return [{"key": "panel", "level": "warn", "text": str(e)}]


class Watcher:
    def __init__(self) -> None:
        self.seen: dict[str, int] = {}       # key -> consecutive checks it was present
        self.gone: dict[str, int] = {}       # key -> consecutive checks an active one was absent
        self.active: dict[str, dict] = {}
        self.desktop = VMNotifications()
        self.last_explain = 0.0
        self.incident: dict | None = None    # open while any critical alert is active: {start, alerts}

    def check_desktop(self) -> None:
        # A second small local API read keeps desktop monitoring independent of model explanations.
        try:
            self.desktop.observe(panel_state())
        except PanelDown:
            self.desktop.observe(None)
        except (OSError, ValueError, KeyError, TypeError) as e:
            delivery_log("MONITOR FAILED: " + type(e).__name__)

    def step(self) -> None:
        self.check_desktop()
        problems = {p["key"]: p for p in current()}
        new_crit = []
        for key, p in problems.items():
            self.gone.pop(key, None)
            self.seen[key] = self.seen.get(key, 0) + 1
            if key not in self.active and self.seen[key] >= CONFIRM:
                self.active[key] = p
                record("ALERT", p["level"], p["text"])
                if p["level"] == "crit":
                    new_crit.append(p)
        for key in list(self.seen):
            if key not in problems:
                self.seen.pop(key)
        for key in list(self.active):
            if key in problems:
                continue
            self.gone[key] = self.gone.get(key, 0) + 1
            if self.gone[key] >= CONFIRM:
                record("RECOVERED", self.active[key]["level"], self.active.pop(key)["text"])
                self.gone.pop(key)
        if new_crit:
            if self.incident is None:
                self.incident = {"start": time.time(), "alerts": []}
            self.incident["alerts"] += [p["text"] for p in new_crit]
            self.explain(new_crit)
        if self.incident and not any(p["level"] == "crit" for p in self.active.values()):
            inc, self.incident = self.incident, None
            self.note_incident(inc["start"], time.time(), inc["alerts"])

    def note_incident(self, start: float, end: float, alerts: list[str]) -> None:
        """Memory: one short note per incident in incidents.md, which the lab-doctor reads (past_incidents)."""
        from labtools import INCIDENTS, _fmt_dur, ist, timeline_text
        incidents, log = INCIDENTS, LOG     # fixed now: the note is written later, from a thread
        head = (f"## {datetime.fromtimestamp(start, IST):%Y-%m-%d} {ist(start)} -> {ist(end)} IST "
                f"({_fmt_dur(end - start)}): {alerts[0]}")
        minutes = int((time.time() - start) // 60) + 10

        def run() -> None:
            body = ""
            try:
                from ask import ask, model_configured
                if model_configured():
                    ok, answer = ask("lab-doctor", (
                        f"Write an incident note for the incident from {ist(start)} to {ist(end)} IST. Its alerts: "
                        + "; ".join(alerts) + f". Use lab_timeline({minutes}) and, if it helps, sudo_log. Exactly 5 lines: "
                        "What happened: ... / Impact on users and orders: ... / Cause: ... / How it recovered: ... / "
                        "Follow-up: ... Quote times from the tools."), facts=False)
                    body = answer if ok else ""
            except Exception:  # the note must still be written without a model
                body = ""
            if not body:
                periods = timeline_text(minutes).split("\n\nEvents")[0]
                body = "Alerts: " + "; ".join(alerts) + "\n" + periods
            with incidents.open("a", encoding="utf-8") as f:
                f.write(f"\n{head}\n{body.strip()}\n")
            record("NOTED", "", f"incident note written to {incidents.name}: {head[3:]}", log)

        threading.Thread(target=run, daemon=True).start()

    def explain(self, problems: list[dict]) -> None:
        if time.time() - self.last_explain < EXPLAIN_EVERY:
            return
        try:
            from ask import ask, model_configured
        except ImportError:
            return
        if not model_configured():
            return
        self.last_explain = time.time()
        text = ("These problems were just detected:\n" + "\n".join(f"- {p['text']}" for p in problems) +
                "\nExplain in at most 6 short lines: what users notice, the likely cause (check lab_timeline and sudo_log), what to do. This goes to the alerts list, which "
                "has NO buttons: do not call propose_action or say 'click Yes'; name the panel button to press instead.")

        def run() -> None:
            try:
                ok, answer = ask("lab-doctor", text)
            except Exception as e:  # an explanation must never stop the watcher
                ok, answer = False, f"(lab-doctor failed: {type(e).__name__}: {e})"
            record("EXPLAIN", "", answer.replace("\n", "\n" + " " * 40))

        threading.Thread(target=run, daemon=True).start()


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Watch the market lab (rules, no model needed).")
    p.add_argument("--once", action="store_true", help="check once, print, exit")
    p.add_argument("--parent-pid", type=int, help="stop when this process ends (the control panel starts us so)")
    a = p.parse_args()
    if a.once:
        problems = current()
        for x in problems:
            print(f"[{x['level']}] {x['text']}")
        print("healthy" if not problems else f"{len(problems)} problem(s)")
        return 1 if problems else 0
    print(f"{now()}  watching the lab every {INTERVAL:.0f} s; alerts go to {LOG.name}"
          f"{' and the webhook' if WEBHOOK else ''}. Close this window to stop.", flush=True)
    w = Watcher()
    while True:
        if a.parent_pid and not alive(a.parent_pid):
            return 0
        w.step()
        HEARTBEAT.parent.mkdir(parents=True, exist_ok=True)
        HEARTBEAT.write_text(now(), encoding="utf-8")    # lets the panel see a watcher is running
        time.sleep(INTERVAL)


HEARTBEAT = HERE / ".state" / "watch.heartbeat"


def alive(pid: int) -> bool:
    """Is that process still running? (os.kill(pid, 0) would terminate it on Windows.)"""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)              # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return bool(ok) and code.value == 259              # STILL_ACTIVE


if __name__ == "__main__":
    sys.exit(main())
