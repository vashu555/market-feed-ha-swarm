"""Ask one of the lab agents a question.

    python ask.py "why are database writes paused?"         lab-doctor (the default)
    python ask.py                                            lab-doctor: "How is the lab?"
    python ask.py --loadtest                                 loadtest-analyst on the newest run
    python ask.py --loadtest "compare the last two runs"
    python ask.py --models                                   models your provider offers (tool-capable)

Model: OPENROUTER_API_KEY or GROQ_API_KEY (or ANTHROPIC_API_KEY / OPENAI_API_KEY), from the environment or from
agents/.env (git-ignored). With both OpenRouter and Groq set, LAB_AGENT_PROVIDER=openrouter|groq picks one;
LAB_AGENT_MODEL picks the model. The agents can only read.
"""
from __future__ import annotations

import argparse
import json
import re
import os
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

from adk import Agent

import labtools
from labtools import LAB_TOOLS, RESULT_TOOLS

HERE = Path(__file__).resolve().parent
UA = "market-lab-agent/1.0"   # Cloudflare (in front of Groq) refuses Python's default user agent: error 1010
AGENTS = {
    "lab-doctor": (LAB_TOOLS, "How is the lab right now?"),
    "loadtest-analyst": (RESULT_TOOLS, "Analyse the latest load-test run."),
}
# OpenAI-compatible gateways. `prefer`: substrings tried in order against the provider's model list when no model is set.
PROVIDERS = {
    "openrouter": {"key": "OPENROUTER_API_KEY", "base": "https://openrouter.ai/api/v1",
                   "default": "anthropic/claude-sonnet-5.5", "prefer": []},
    "groq": {"key": "GROQ_API_KEY", "base": "https://api.groq.com/openai/v1", "default": None,
             "prefer": ["gpt-oss-120b", "kimi-k", "llama-4-maverick", "llama-3.3-70b", "qwen3", "gpt-oss-20b"]},
}


def load_env_file() -> None:
    """agents/.env: KEY=VALUE lines. Never overrides what the environment already has."""
    f = HERE / ".env"
    if not f.is_file():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        k, sep, v = line.strip().partition("=")
        if sep and k and not k.startswith("#"):
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def provider() -> str | None:
    pick = os.environ.get("LAB_AGENT_PROVIDER", "").strip().lower()
    if pick:
        if pick not in PROVIDERS:
            raise SystemExit(f"LAB_AGENT_PROVIDER must be one of {', '.join(PROVIDERS)}.")
        return pick
    return next((n for n, p in PROVIDERS.items() if os.environ.get(p["key"])), None)


def list_models(name: str) -> list[str]:
    p = PROVIDERS[name]
    req = urllib.request.Request(p["base"] + "/models", headers={"Authorization": f"Bearer {os.environ[p['key']]}", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r).get("data", [])
    if name == "openrouter":   # only models that can call tools
        data = [m for m in data if "tools" in (m.get("supported_parameters") or [])]
    return sorted(m["id"] for m in data if m.get("active", True))


FREE_PREFER = ["nemotron-3-ultra", "gemma-4-31b", "nemotron-3.5-super", "ernie-5.5", "gemma-4-26b", "nemotron-3.5-lightning"]
FALLBACKS: list[str] = []          # OpenRouter tries these in order if the first model is busy or down


def free_only() -> bool:
    return os.environ.get("LAB_AGENT_FREE_ONLY", "").strip().lower() in ("1", "true", "yes")


def free_models() -> list[str]:
    """OpenRouter models that cost nothing (":free", zero price) and can call tools. The list is public."""
    req = urllib.request.Request(PROVIDERS["openrouter"]["base"] + "/models", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r).get("data", [])
    return [m["id"] for m in data if m["id"].endswith(":free") and "tools" in (m.get("supported_parameters") or [])
            and float(m.get("pricing", {}).get("prompt", 1)) == 0 and float(m.get("pricing", {}).get("completion", 1)) == 0]


def pick_free(available: list[str]) -> list[str]:
    ranked = [m for want in FREE_PREFER for m in available if want in m]
    return list(dict.fromkeys(ranked + available))     # preferred first, then any other free model


def configure_model() -> str | None:
    """Point ADK at the chosen gateway (this process only). Returns 'provider:model', or None if nothing is set."""
    load_env_file()
    name = provider()
    if not name:
        return "own" if any(os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ADK_MODEL")) else None
    p = PROVIDERS[name]
    if not os.environ.get(p["key"]):
        raise SystemExit(f"LAB_AGENT_PROVIDER is {name}, but {p['key']} is not set.")
    model = os.environ.get("LAB_AGENT_MODEL") or ("" if free_only() else p["default"])
    FALLBACKS.clear()
    if free_only() and name == "openrouter":
        free = pick_free(free_models())
        if not free:
            raise SystemExit("OpenRouter lists no free tool-capable model right now.")
        if model and model not in free:
            raise SystemExit(f"LAB_AGENT_FREE_ONLY is on, but {model} is not free. Free ones: {', '.join(free)}")
        model = model or free[0]
        FALLBACKS.extend(m for m in free if m != model)
        del FALLBACKS[2:]
    if not model:
        available = list_models(name)
        model = next((m for want in p["prefer"] for m in available if want in m), None)
        if not model:
            raise SystemExit(f"Set LAB_AGENT_MODEL to one of {name}'s models (ask.py --models lists them).")
    os.environ["OPENAI_BASE_URL"] = p["base"]
    os.environ["OPENAI_API_KEY"] = os.environ[p["key"]]
    os.environ["ADK_MODEL"] = f"openai:{model}"
    return f"{name}:{model}"


def model_configured() -> bool:
    try:
        return configure_model() is not None
    except (SystemExit, OSError, ValueError):
        return False


def gateway_model():
    """The chat model for OpenRouter / Groq, with a cap on the reply length. Without a cap the client asks for the
    model's maximum (65k tokens), and OpenRouter refuses (402) when the balance can't cover that much."""
    name = provider()
    if not name:
        return None                       # ANTHROPIC_/OPENAI_API_KEY: ADK builds the model itself
    from langchain.chat_models import init_chat_model
    extra = {"extra_body": {"models": [os.environ["ADK_MODEL"].partition(":")[2], *FALLBACKS]}} if FALLBACKS else {}
    return init_chat_model(os.environ["ADK_MODEL"], base_url=PROVIDERS[name]["base"], api_key=os.environ[PROVIDERS[name]["key"]],
                           max_tokens=int(os.environ.get("LAB_AGENT_MAX_TOKENS", "2000")), max_retries=0,
                           use_responses_api=False, include_response_headers=True, **extra)


def build(name: str) -> Agent:
    tools, _ = AGENTS[name]
    model = gateway_model()
    extra = {"model": model} if model is not None else {}
    return Agent.from_file(HERE / f"{name}.toml", tools=tools, state_dir=HERE / ".state" / name, **extra)


HISTORY = re.compile(r"\b(happen\w*|when|how long|last|today|yesterday|since|incident\w*|outage\w*|down|paused|lost|"
                     r"why|earlier|ago|crash\w*|before|history)\b", re.I)
PANEL_MARK = "Now answer this (check your tools for current facts): "
WHO = re.compile(r"\b(who|whom|sudo|started|stopped|restarted|scaled|by hand|manual\w*|someone|caused)\b", re.I)


def window_minutes(q: str) -> int:
    """'last 2 hours' -> 120, 'last 30 min' -> 30, 'today' / 'yesterday' -> since that midnight IST; else 24 h."""
    m = re.search(r"(\d+)\s*(d|day|days|h|hr|hrs|hour|hours|m|min|mins|minute|minutes)\b", q, re.I)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        return max(1, min(n * (1440 if unit.startswith("d") else 60 if unit.startswith("h") else 1), 7 * 1440))
    now = datetime.now(labtools.IST)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if re.search(r"\byesterday\b", q, re.I):
        return int((now - midnight).total_seconds() // 60) + 1440
    if re.search(r"\btoday\b", q, re.I):
        return int((now - midnight).total_seconds() // 60) + 1
    if re.search(r"\b(an|one|the last|past) hour\b", q, re.I):
        return 60
    return 1440


def gather_facts(text: str) -> str:
    """Run the key tools in code before the model starts, so it can't skip a source or miss a duration."""
    question = text.rsplit(PANEL_MARK, 1)[-1]
    try:
        parts = [f"lab_health (now):\n{labtools.lab_health()}"]
        m = window_minutes(question)
        if WHO.search(question):          # "who did it": the people's commands, for the window asked about
            for vm in ("mumbai", "hyderabad"):
                parts.append(f"sudo_log {vm} (last {m} minutes, IST):\n{labtools.sudo_log(vm, m)[-1500:]}")
        if HISTORY.search(question):
            t = labtools.timeline_text(m)
            if len(t) > 4000:      # free tiers allow ~8k tokens a minute: keep the durations, trim the oldest events
                head, _, events = t.partition("\n\nEvents, oldest first (IST):\n")
                t = head[:2500] + "\n\nEvents, newest 25 (call lab_timeline for more):\n" + "\n".join(events.splitlines()[-25:])
            parts.append(f"lab_timeline (last {m} minutes):\n{t}")
    except labtools.PanelDown as e:
        return str(e)
    return "\n\n".join(parts)


def ask(name: str, text: str | None = None, facts: bool = True) -> tuple[bool, str]:
    text = text or AGENTS[name][1]
    if name == "lab-doctor" and facts:
        text = f"{text}\n\n--- Facts gathered just now (quote times from these) ---\n{gather_facts(text)}"
    labtools.PROPOSALS.clear()
    run = build(name).run(text, plan=False)
    answer = (run.output or f"(no answer: {run.status}, {run.stop_reason})").strip()
    if name == "lab-doctor" and not labtools.PROPOSALS:
        # Weaker models sometimes write the step as JSON instead of calling the tool: take it from the text. It is still
        # only a suggestion (from the same short list); the person must click Yes.
        # Any exact action name in the text counts (JSON, bold, a list). It is still checked against the live
        # state in code, and the person must still click Yes.
        for aid in labtools.SAFE_ACTIONS:
            if re.search(r"(?<![\w:])" + re.escape(aid) + r"(?![\w:])", answer):
                labtools.propose_action(aid, "suggested in the answer")
    return run.status == "done", answer


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Ask a market-lab agent (read-only).")
    p.add_argument("question", nargs="*", help="what to ask")
    p.add_argument("--loadtest", action="store_true", help="ask the load-test analyst instead of the lab doctor")
    p.add_argument("--models", action="store_true", help="list the chosen provider's models and exit")
    a = p.parse_args()
    load_env_file()
    if a.models:
        name = provider()
        if not name:
            print("Set OPENROUTER_API_KEY or GROQ_API_KEY first.")
            return 2
        print("\n".join(list_models(name)))
        return 0
    using = configure_model()
    if not using:
        print("No model key: set OPENROUTER_API_KEY or GROQ_API_KEY (or put it in agents/.env). See README.md.")
        return 2
    print(f"(model: {using})", file=sys.stderr)
    ok, answer = ask("loadtest-analyst" if a.loadtest else "lab-doctor", " ".join(a.question) or None)
    print(answer)
    for p in labtools.PROPOSALS:     # the panel turns these into Yes buttons; in a terminal they are just shown
        print(f"(proposal: {json.dumps(p)})", file=sys.stderr)
    return 0 if ok else 1


def friendly(e: Exception) -> str:
    """One plain line instead of a traceback, for the errors a person can act on."""
    import urllib.error
    if isinstance(e, urllib.error.HTTPError):
        body = e.read()[:200].decode("utf-8", "replace").strip()
        hint = {401: "the API key is wrong or revoked", 403: "refused (blocked, or the key lacks access)",
                402: "out of credit", 429: "rate limit reached: wait a minute, or try the other provider"}.get(e.code, "")
        return f"The model provider answered HTTP {e.code}{': ' + hint if hint else ''}. {body}"
    if isinstance(e, OSError):
        return f"Could not reach the model provider ({e}). Check the internet connection."
    return f"{type(e).__name__}: {e}"


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        print(friendly(e), file=sys.stderr)
        sys.exit(1)
