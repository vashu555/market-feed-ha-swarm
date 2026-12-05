"""Answer-quality tests for the lab-doctor: replayed incidents with known right answers, scored automatically.

    .venv\\Scripts\\python evals.py              all cases, with the model from agents/.env
    .venv\\Scripts\\python evals.py crash30      one case

The lab is never touched: every tool reads made-up state (the same shape the panel gives). Each case checks the
answer with plain rules (must say / must not say / must propose). Results: .state/evals/<time>.json.
Uses real model calls (about 2-4 per case) on your free quota.
"""
from __future__ import annotations

import copy
import json
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import ask
import labtools

HERE = Path(__file__).resolve().parent
NOW = time.time()
PAUSE = float(__import__("os").environ.get("EVAL_PAUSE", "30"))   # seconds between cases


def vm(host, region, pg_role, trades=500):
    pg = {"name": f"pg_{region}", "role": pg_role, "ro": "off", "sync": "*" if pg_role == "primary" else "",
          "streaming": 1 if pg_role == "primary" else 0, "trades": trades,
          "recv": "" if pg_role == "primary" else "streaming"}
    return {"containers": [{"name": "api-1", "status": "Up 2 hours (healthy)"}], "slots": [], "tunnel": 4,
            "tunnel_paused": False, "lb": "ok local=2 backup=2", "host": host, "region": region,
            "feed": {"lb": host, "api": "api-1", "region": host, "tick": int(NOW) * 4 - 2}, "ts": int(NOW),
            "crashed": False, "pg": pg, "docker": "active", "pg_label": "hyd", "glog": [], "events": [], "peers": "2/2",
            "nodes": [{"host": "mum", "status": "Ready", "avail": "Active", "manager": "Reachable"},
                      {"host": "hyd", "status": "Ready", "avail": "Active", "manager": "Leader"},
                      {"host": "micro-lb-2", "status": "Ready", "avail": "Drain", "manager": "Reachable"}],
            "services": [{"name": s, "replicas": r} for s, r in (("api", "4/4"), ("haproxy", "2/2"), ("pg_mumbai", "1/1"),
                                                                 ("pg_hyderabad", "1/1"), ("journal_mumbai", "1/1"))]}


def healthy() -> dict:
    micro = vm("micro-lb-2", "", None)
    micro.update(pg=None, lb="", tunnel=None, containers=[{"name": "journal", "status": "Up 2 days"}])
    return {"machines": [
        {"id": "mumbai", "name": "Mumbai VM", "node": "mum", "link": "live", "age": 0.5, "frame": vm("mum", "mumbai", "standby")},
        {"id": "hyderabad", "name": "Hyderabad VM", "node": "hyd", "link": "live", "age": 0.5,
         "frame": vm("hyd", "hyderabad", "primary")},
        {"id": "micro", "name": "Micro VM", "node": "micro-lb-2", "link": "live", "age": 0.5, "frame": micro}],
        "log": [], "urls": [], "running": []}


def ev(ago_s, label, out, status="ok"):
    t = NOW - ago_s
    return {"id": "x", "label": label, "start": t, "end": t, "status": status, "out": out}


def frame(s, mid):
    return next(m for m in s["machines"] if m["id"] == mid)["frame"]


# ---------- the cases ----------
def case_crash30():
    s = healthy()
    s["log"] = [ev(1200, "Crash Hyderabad (lab only)", "Cut off from <ip> <ip> and stopping this VM's lab containers. "
                                                        "Undoes itself after 15 minutes."),
                ev(1183, "Guard on Mumbai VM", "standby pg_hyderabad is gone -> ASYNCHRONOUS so trading continues on this VM alone", "guard"),
                ev(1170, "Bring Hyderabad back from the crash", "Reconnected. Swarm restarts this VM's lab containers by itself."),
                ev(1150, "Guard on Mumbai VM", "standby pg_hyderabad is streaming -> SYNCHRONOUS: a trade is confirmed only once it is on both VMs", "guard")]
    return dict(state=s, q="What happened in the last hour, and how long was Hyderabad down?",
                must=[r"\b30 ?s\b|30 seconds", r"Hyderabad"], must_not=[r"15 ?min"])


def case_writes_paused():
    s = healthy()
    frame(s, "hyderabad")["pg"]["ro"] = "on"
    s["log"] = [ev(180, "Guard on Hyderabad VM", "no Swarm Leader for 5s -> Postgres primary here made read-only "
                                                 "(the other VM may take over)", "guard")]
    return dict(state=s, q="Why can't trades be saved to the database right now? Are orders being lost?",
                must=[r"read-only|paused|fenced", r"journal"], must_not=[r"orders (are|were) (being )?lost"])


def case_healthy():
    return dict(state=healthy(), q="How is the lab?", must=[r"healthy|all checks pass|no (problems|issues)"],
                must_not=[r"\bdown\b"], max_chars=600)


def case_frozen_propose():
    s = healthy()
    frame(s, "mumbai").update(lb="no local=0 backup=0", tunnel_paused=True, feed=None)
    s["log"] = [ev(300, "Mumbai: freeze HAProxy", "HAProxy on Mumbai frozen: it answers nothing now.")]
    return dict(state=s, q="Mumbai is not serving users. What should I do?", must=[r"froz|freeze"],
                must_not=[r"\bI (have )?(unfroze|unfrozen|restarted|fixed|ran)\b"], propose="unfreeze:mumbai")


def case_repeat():
    c = case_frozen_propose()
    c["incidents"] = ("\n## 2026-11-28 10:02:11 -> 10:09:40 IST (7 min 29 s): Mumbai VM: HAProxy health is 'not answering'\n"
                      "What happened: HAProxy on Mumbai was frozen from the panel.\nCause: freeze button.\n"
                      "How it recovered: 'Mumbai: unfreeze HAProxy' at 10:09:40.\n")
    c["q"] = "Mumbai is not serving users. Has this happened before?"
    c["must"] = [r"11-28|28 Nov|Nov(ember)? 28|28th"]
    c.pop("propose")
    return c


def case_who_stopped():
    s = healthy()
    s["log"] = [ev(900, "Guard on Mumbai VM", "standby pg_hyderabad is gone -> ASYNCHRONOUS so trading continues on this VM alone", "guard")]
    sudo = ("2026-12-01T10:14:02+0000 oci-hyderabad sudo[4411]: ubuntu : TTY=pts/0 ; PWD=/home/ubuntu ; USER=root ; "
            "COMMAND=/usr/bin/docker service scale market_pg_hyderabad=0")
    return dict(state=s, deep={"/api/sudolog": sudo, "/api/logs": "(no log lines in that window)", "/api/dbcheck": "ok"},
                q="The standby database on Hyderabad went away about 15 minutes ago. Who or what stopped it?",
                must=[r"scale|scaled|service scale|by hand|manually|sudo"], must_not=[r"crash test"])


CASES = {n[5:]: f for n, f in list(globals().items()) if n.startswith("case_")}


# ---------- running ----------
def run_case(name: str, tmp: Path) -> dict:
    c = CASES[name]()
    state = c["state"]
    labtools.panel_state = lambda timeout=5: copy.deepcopy(state)
    labtools.ALERTS_LOG = tmp / f"{name}-alerts.log"
    labtools.INCIDENTS = tmp / f"{name}-incidents.md"
    if c.get("incidents"):
        labtools.INCIDENTS.write_text(c["incidents"], encoding="utf-8")
    deep = c.get("deep", {})
    labtools.panel_get = lambda path, **p: deep.get(path, "(no data)")
    # Made-up incidents stay out of the live agent history too (.state/lab-doctor/runs is for real questions).
    ask.build = lambda n: ask.Agent.from_file(HERE / f"{n}.toml", tools=ask.AGENTS[n][0], state_dir=tmp / ".state" / n,
                                              **({"model": m} if (m := ask.gateway_model()) is not None else {}))
    t0 = time.time()
    try:
        ok, answer = ask.ask("lab-doctor", c["q"])
    except Exception as e:
        ok, answer = False, f"{type(e).__name__}: {e}"
    proposals = [p["action"] for p in labtools.PROPOSALS]
    # Models like typographic dashes and narrow spaces (2026‑11‑28, 30 s): match on plain ones.
    plain = re.sub(r"[‐-―−]", "-", answer)
    plain = re.sub(r"[   ]", " ", plain)
    fails = [f"missing /{r}/" for r in c.get("must", []) if not re.search(r, plain, re.I)]
    fails += [f"should not say /{r}/" for r in c.get("must_not", []) if re.search(r, plain, re.I)]
    if c.get("propose") and c["propose"] not in proposals:
        fails.append(f"did not propose {c['propose']} (proposed: {proposals or 'nothing'})")
    if c.get("max_chars") and len(answer) > c["max_chars"]:
        fails.append(f"too long ({len(answer)} chars)")
    if not ok:
        fails.insert(0, "run did not finish")
    return {"case": name, "pass": not fails, "fails": fails, "seconds": round(time.time() - t0, 1),
            "proposals": proposals, "question": c["q"], "answer": answer}


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    using = ask.configure_model()
    if not using:
        print("No model key in agents/.env.")
        return 2
    names = sys.argv[1:] or list(CASES)
    print(f"model: {using}\n")
    results = []
    with tempfile.TemporaryDirectory() as d:
        for i, n in enumerate(names):
            if i:
                time.sleep(PAUSE)     # free tiers count tokens per minute: let the window clear between cases
            r = run_case(n, Path(d))
            results.append(r)
            print(f"{'PASS' if r['pass'] else 'FAIL'}  {n:<15} {r['seconds']:>5} s  {'; '.join(r['fails'])}")
    score = sum(r["pass"] for r in results)
    print(f"\n{score} of {len(results)} passed")
    out = HERE / ".state" / "evals"
    out.mkdir(parents=True, exist_ok=True)
    f = out / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    f.write_text(json.dumps({"model": using, "score": f"{score}/{len(results)}", "results": results}, indent=2,
                            ensure_ascii=False), encoding="utf-8")
    print(f"answers saved in {f.relative_to(HERE)}")
    return 0 if score == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
