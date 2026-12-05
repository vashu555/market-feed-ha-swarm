"""Every test writes into a throwaway folder: nothing a test makes up can reach the live alerts.log,
incidents.md, watcher heartbeat or agent run history (a made-up "HAProxy down" once did)."""
import pytest


@pytest.fixture(autouse=True)
def keep_live_files_clean(tmp_path, monkeypatch):
    import ask
    import labtools
    import watch
    import desktop_notify
    monkeypatch.setattr(desktop_notify, "SETTINGS", tmp_path / "desktop-settings.json")
    monkeypatch.setattr(desktop_notify, "OUTAGES", tmp_path / "desktop-outages.json")
    monkeypatch.setattr(desktop_notify, "DELIVERY_LOG", tmp_path / "desktop-delivery.log")
    monkeypatch.setattr(desktop_notify, "notify", lambda *args: False)
    monkeypatch.setattr(watch.Watcher, "check_desktop", lambda self: None)
    monkeypatch.setattr(labtools, "ALERTS_LOG", tmp_path / "alerts.log")
    monkeypatch.setattr(labtools, "INCIDENTS", tmp_path / "incidents.md")
    monkeypatch.setattr(watch, "LOG", tmp_path / "alerts.log")
    monkeypatch.setattr(watch, "HEARTBEAT", tmp_path / "watch.heartbeat")
    monkeypatch.setattr(watch, "WEBHOOK", "")                     # never post a made-up alert anywhere
    real_build = ask.build
    monkeypatch.setattr(ask, "build", lambda name: _isolated(real_build, name, tmp_path))
    yield


def _isolated(real_build, name, tmp_path):
    from adk import Agent
    import ask
    tools, _ = ask.AGENTS[name]
    model = ask.gateway_model()
    extra = {"model": model} if model is not None else {}
    return Agent.from_file(ask.HERE / f"{name}.toml", tools=tools, state_dir=tmp_path / ".state" / name, **extra)
