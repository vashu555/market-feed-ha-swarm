"""Offline tests: the alert rules on made-up lab states, and the agents driven by ADK's scripted model (no API key).

    .venv\\Scripts\\python -m pytest -q test_agents.py
"""
import copy
import time

import pytest
from adk import Agent
from adk.testing import ScriptedModel, call

import labtools
from ask import HERE

NOW = int(time.time())


def vm(host, region, pg_role, trades=100):
    pg = {"name": f"pg_{region}", "role": pg_role, "ro": "off", "sync": "*" if pg_role == "primary" else "",
          "streaming": 1 if pg_role == "primary" else 0, "trades": trades,
          "recv": "" if pg_role == "primary" else "streaming"}
    return {"containers": [], "tunnel": 4, "tunnel_paused": False, "lb": "ok local=2 backup=2",
            "feed": {"lb": host, "api": "api-1", "region": host, "tick": NOW * 4 - 2}, "host": host, "region": region,
            "ts": NOW, "crashed": False, "pg": pg, "docker": "active",
            "nodes": [{"host": "mum", "status": "Ready", "avail": "Active", "manager": "Reachable"},
                      {"host": "hyd", "status": "Ready", "avail": "Active", "manager": "Leader"},
                      {"host": "micro", "status": "Ready", "avail": "Drain", "manager": "Reachable"}],
            "services": [{"name": "api", "replicas": "4/4"}, {"name": "journal_mumbai", "replicas": "1/1"}]}


def healthy():
    micro = vm("micro", "", None)
    micro.update(pg=None, containers=[{"name": "market-journal", "status": "Up 6 hours"}])
    return {"machines": [
        {"id": "mumbai", "name": "Mumbai VM", "link": "live", "age": 0.5, "frame": vm("mum", "mumbai", "standby")},
        {"id": "hyderabad", "name": "Hyderabad VM", "link": "live", "age": 0.5, "frame": vm("hyd", "hyderabad", "primary")},
        {"id": "micro", "name": "micro VM", "link": "live", "age": 0.5, "frame": micro}],
        "log": [{"start": NOW - 60, "label": "Guard on Hyderabad VM", "status": "guard",
                 "out": "cut off from 100.93.1.2 -> promoting"}], "urls": []}


def keys(state):
    return {p["key"] for p in labtools.check(state)}


def frame(state, mid):
    return next(m for m in state["machines"] if m["id"] == mid)["frame"]


def test_healthy_lab_has_no_problems():
    assert labtools.check(healthy()) == []


@pytest.mark.parametrize("break_it, expected", [
    (lambda s: frame(s, "hyderabad")["pg"].update(ro="on"), "pg:readonly"),
    (lambda s: frame(s, "mumbai")["pg"].update(role="primary", sync="*"), "pg:primaries"),
    (lambda s: frame(s, "hyderabad")["pg"].update(sync=""), "pg:async"),
    (lambda s: frame(s, "mumbai")["pg"].update(recv=""), "pg:standby"),
    (lambda s: frame(s, "mumbai")["pg"].update(trades=50), "pg:lag"),
    (lambda s: frame(s, "mumbai").update(lb="no local=0 backup=2"), "lb:mumbai"),
    (lambda s: frame(s, "mumbai").update(tunnel=2), "tunnel:mumbai"),
    (lambda s: frame(s, "hyderabad").update(feed=None), "feed:hyderabad"),
    (lambda s: frame(s, "hyderabad")["feed"].update(tick=NOW * 4 - 400), "tick:hyderabad"),
    (lambda s: frame(s, "micro").update(containers=[]), "journal:micro"),
    (lambda s: frame(s, "hyderabad")["services"][0].update(replicas="2/4"), "svc:api"),
    (lambda s: frame(s, "hyderabad")["nodes"][0].update(status="Down"), "node:mum"),
    (lambda s: s["machines"][0].update(link="lost", frame=None), "link:mumbai"),
])
def test_each_rule_fires(break_it, expected):
    s = copy.deepcopy(healthy())
    break_it(s)
    assert expected in keys(s)


def test_ip_addresses_never_reach_the_model(monkeypatch):
    monkeypatch.setattr(labtools, "panel_state", lambda timeout=5: healthy())
    out = labtools.lab_events(10)
    assert "100.93" not in out and "<ip>" in out


def test_results_cannot_escape_their_folder(tmp_path, monkeypatch):
    (tmp_path / "20261130-1200").mkdir()
    (tmp_path / "20261130-1200" / "report.md").write_text("PASS at 150 users")
    monkeypatch.setattr(labtools, "RESULTS_DIR", tmp_path)
    assert "PASS at 150" in labtools.read_result("latest")
    assert "No run named" in labtools.read_result("..")
    assert "No run named" in labtools.read_result("../../scripts")


def test_lab_doctor_uses_its_tools_and_cannot_write(tmp_path, monkeypatch):
    s = healthy()
    frame(s, "hyderabad")["pg"].update(ro="on")
    monkeypatch.setattr(labtools, "panel_state", lambda timeout=5: s)
    model = ScriptedModel(script=[
        call("lab_health"),
        call("write_file", file_path="/x.txt", content="hi"),     # not offered: must be refused
        "Database writes are paused: the primary on hyderabad is read-only.",
    ])
    agent = Agent.from_file(HERE / "lab-doctor.toml", tools=labtools.LAB_TOOLS, model=model, state_dir=tmp_path)
    run = agent.run("How is the lab?", plan=False)
    assert run.status == "done", run.stop_reason
    assert "read-only" in run.output
    seen = "\n".join(str(m.content) for m in model.prompts[-1])
    assert "database writes are paused" in seen                      # the tool's real answer reached the model
    calls = [e for e in agent.events(run.id) if e["type"].startswith("tool")]
    refused = [e for e in calls if "write_file" in str(e.get("data")) and "not_offered" in str(e.get("data"))]
    assert refused, "write_file should be refused as not offered"
    assert not (tmp_path / "x.txt").exists()


def test_watcher_alerts_once_and_recovers_without_flapping(tmp_path, monkeypatch):
    import watch
    problem = [{"key": "lb:mumbai", "level": "crit", "text": "Mumbai VM: HAProxy down"}]
    seq = iter([problem, [], problem, problem, problem, [], problem, [], []])   # a blip, then real, then gone
    monkeypatch.setattr(watch, "current", lambda: next(seq))
    monkeypatch.setattr(watch, "LOG", tmp_path / "alerts.log")
    monkeypatch.setattr(watch.Watcher, "explain", lambda self, p: None)
    notes = []   # the made-up incident must never reach the real incidents.md / alerts.log (it did once)
    monkeypatch.setattr(watch.Watcher, "note_incident", lambda self, start, end, alerts: notes.append(alerts))
    w = watch.Watcher()
    for _ in range(9):
        w.step()
    lines = (tmp_path / "alerts.log").read_text(encoding="utf-8").splitlines()
    assert [l.split()[3] for l in lines] == ["ALERT", "RECOVERED"]
    assert notes == [["Mumbai VM: HAProxy down"]]        # one incident, noted once


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    import ask
    for k in ("OPENROUTER_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL",
              "ADK_MODEL", "LAB_AGENT_PROVIDER", "LAB_AGENT_MODEL", "LAB_AGENT_FREE_ONLY", "LAB_AGENT_MAX_TOKENS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(ask, "HERE", tmp_path)          # no agents/.env from the real folder
    return ask


def test_openrouter_is_wired_as_an_openai_gateway(clean_env, monkeypatch):
    from adk.models import resolve_model
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    assert clean_env.configure_model() == "openrouter:anthropic/claude-sonnet-5.5"
    model = resolve_model("mid")                         # what the agents' `model = "mid"` becomes
    assert "openrouter.ai" in str(model.openai_api_base) and model.model_name == "anthropic/claude-sonnet-5.5"


def test_groq_picks_a_tool_model_from_its_list(clean_env, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk-test")
    monkeypatch.setattr(clean_env, "list_models", lambda name: ["llama-3.1-8b-instant", "openai/gpt-oss-120b", "whisper"])
    assert clean_env.configure_model() == "groq:openai/gpt-oss-120b"
    import os
    assert os.environ["OPENAI_BASE_URL"] == "https://api.groq.com/openai/v1"


def test_both_keys_provider_and_model_can_be_chosen(clean_env, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "a")
    monkeypatch.setenv("GROQ_API_KEY", "b")
    monkeypatch.setenv("LAB_AGENT_PROVIDER", "groq")
    monkeypatch.setenv("LAB_AGENT_MODEL", "moonshotai/kimi-k2-instruct")
    assert clean_env.configure_model() == "groq:moonshotai/kimi-k2-instruct"


def test_keys_can_come_from_agents_env_file(clean_env, tmp_path):
    (tmp_path / ".env").write_text("# my keys\nOPENROUTER_API_KEY=sk-or-file\n")
    assert clean_env.configure_model().startswith("openrouter:")


def test_free_only_picks_free_models_and_refuses_paid(clean_env, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("LAB_AGENT_FREE_ONLY", "1")
    free = ["liquid/lfm-3-1.7b:free", "google/gemma-4-31b-it:free", "nvidia/nemotron-3-ultra-550b-a55b:free"]
    monkeypatch.setattr(clean_env, "free_models", lambda: free)
    assert clean_env.configure_model() == "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free"
    assert clean_env.FALLBACKS == ["google/gemma-4-31b-it:free", "liquid/lfm-3-1.7b:free"]
    model = clean_env.gateway_model()
    assert model.extra_body["models"][0] == "nvidia/nemotron-3-ultra-550b-a55b:free" and model.max_tokens == 2000
    monkeypatch.setenv("LAB_AGENT_MODEL", "anthropic/claude-sonnet-5.5")
    with pytest.raises(SystemExit, match="not free"):
        clean_env.configure_model()


def test_timeline_works_out_durations_and_open_outages(monkeypatch, tmp_path):
    s = healthy()
    t = time.time()
    s["log"] = [
        {"label": "Crash Hyderabad (lab only)", "start": t - 600, "status": "ok", "out": "Undoes itself after 15 minutes."},
        {"label": "Guard on Hyderabad VM", "start": t - 590, "status": "guard", "out": "no Swarm Leader for 5s -> Postgres primary here made read-only"},
        {"label": "Guard on Mumbai VM", "start": t - 550, "status": "guard", "out": "PROMOTED: Postgres here is the new primary"},
        {"label": "Bring Hyderabad back from the crash", "start": t - 570, "status": "ok", "out": "Reconnected."},
        {"label": "Mumbai: freeze HAProxy", "start": t - 100, "status": "ok", "out": "frozen"},
    ]
    monkeypatch.setattr(labtools, "panel_state", lambda timeout=5: s)
    monkeypatch.setattr(labtools, "ALERTS_LOG", tmp_path / "none.log")
    out = labtools.timeline_text(60)
    assert "Hyderabad cut off from the Swarm (crash test)" in out and "= 30 s" in out
    assert "database writes paused" in out and "= 40 s" in out          # paused on Hyderabad, ended by Mumbai's promotion
    assert "HAProxy on Mumbai frozen: since" in out and "NOT ended yet" in out


def test_only_safe_actions_that_fit_the_state_can_be_proposed(monkeypatch):
    s = healthy()
    monkeypatch.setattr(labtools, "panel_state", lambda timeout=5: s)
    labtools.PROPOSALS.clear()
    assert "Not allowed" in labtools.propose_action("crash:mumbai", "x")
    assert "Not allowed" in labtools.propose_action("rolling", "x")
    assert "Not proposed" in labtools.propose_action("unfreeze:mumbai", "healthy, so no")      # checked in code
    assert "Not proposed" in labtools.propose_action("activate:hyderabad", "not drained")
    assert "Not proposed" in labtools.propose_action("uncrash:hyderabad", "no crash test")
    frame(s, "mumbai").update(lb="no local=0 backup=0", tunnel_paused=True)
    assert "NOTHING has run" in labtools.propose_action("unfreeze:mumbai", "HAProxy frozen")
    labtools.propose_action("unfreeze:mumbai", "again")
    assert [p["action"] for p in labtools.PROPOSALS] == ["unfreeze:mumbai"]


def test_secrets_and_long_ids_are_masked():
    out = labtools.mask("password=hunter2 TOKEN: abc 100.93.1.2 id 0123456789abcdef0123456789abcdef0123456789abcdef")
    assert "hunter2" not in out and "abc" not in out and "100.93" not in out and "0123456789abcdef0123" not in out


def test_incident_note_is_written_even_without_a_model(tmp_path, monkeypatch):
    import threading as th
    import watch
    monkeypatch.setattr(labtools, "INCIDENTS", tmp_path / "incidents.md")
    monkeypatch.setattr(labtools, "panel_state", lambda timeout=5: healthy())
    monkeypatch.setattr(labtools, "ALERTS_LOG", tmp_path / "none.log")
    monkeypatch.setattr(watch, "LOG", tmp_path / "alerts.log")
    import ask as ask_mod
    monkeypatch.setattr(ask_mod, "model_configured", lambda: False)
    started = []
    monkeypatch.setattr(th.Thread, "start", lambda self: (started.append(self), self.run()))
    watch.Watcher().note_incident(time.time() - 120, time.time(), ["Mumbai VM: HAProxy down"])
    note = (tmp_path / "incidents.md").read_text(encoding="utf-8")
    assert note.startswith("\n## ") and "(2 min 0 s): Mumbai VM: HAProxy down" in note
    assert "HAProxy down" in labtools.past_incidents(30)
