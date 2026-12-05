# Lab agents

Three helpers for the market lab, built on the ADK (an agent kit on LangChain deepagents). All of them **only look**:
they read the web control panel's state API (`/api/state`), so they hold no SSH keys, no panel token and no buttons.

| | What it does | Needs a model key |
|---|---|---|
| `watch.cmd` | Checks the lab every 30 s with fixed rules. Writes an alert when something breaks and again when it recovers | no |
| `ask.cmd "question"` | **lab-doctor**: explains what's wrong and what to do; answers questions about the lab | yes |
| `ask.cmd --loadtest` | **loadtest-analyst**: reads `loadtest/results/` and gives a verdict | yes |

## In the control panel

`start-panel.cmd` now includes all of this: an **Ask the lab** chat card (follow-up questions work; the last 3
answers go along as context; tick "load-test analyst" for result questions) and a **Watcher alerts** card. The panel
starts the watcher in the background, restarts it if it stops, and stops it when the panel closes, so `watch.cmd` is
only needed without the panel. Questions go through the panel's token-protected `/api/chat`, which runs `ask.py`.
The panel's "What happened" list is saved to `scripts/demo/web/panel-log.json` (git-ignored), so the agents' history
survives panel restarts.

## What the lab-doctor can do (since 1 Dec 2026)

| | How |
|---|---|
| Facts first | Before the model starts, `ask.py` runs `lab_health` and, for "what happened / when / how long" questions, `lab_timeline` for the window asked ("last 2 hours", "today", "yesterday"; default 24 h) |
| Durations in code | `lab_timeline` pairs crash / bring back, freeze / unfreeze, lose / bring back, async / sync, read-only / writes allowed and alert / recovered, and states each duration. The prompt forbids estimating |
| Deeper, read-only tools | `service_logs`, `sudo_log` (who stopped or restarted what), `db_check` (both Postgres servers: role, trade counts, replication). The panel runs fixed commands over SSH; the agents reach them with a separate **read-only** token (`.state/panel-read-token`) |
| Suggested actions | `propose_action` only from a short list of recovery steps (unfreeze HAProxy, bring a VM back, start the voter). The panel chat shows **Yes, do it**; nothing runs until a person clicks, and a suggestion expires after 10 minutes |
| Memory | When the last critical alert of an incident recovers, the watcher writes a 5-line note to `incidents.md` (the model writes it; without a model, the computed durations are written). `past_incidents` lets the lab-doctor recognise repeats |
| Answer tests | `evals.py` replays 6 incidents (30 s crash, writes paused, healthy, frozen HAProxy, a repeat, a manual `docker service scale`) on made-up state and scores the answers. Results in `.state/evals/` |

## Setup (once)

1. The control panel must be running (`start-panel.cmd` in the repo root). The agents read it at
   `http://127.0.0.1:8766`; set `PANEL_URL` if yours uses another port.
2. Double-click `setup.cmd`. It makes `.venv` and installs the ADK from `D:\Downloads\rem-ai-adk\rem-ai-adk.zip`
   (or run `setup.cmd "<path to the zip or folder>"`).
3. For the two agents: copy `.env.example` to `.env` (git-ignored) and put your key in it, or `set` it in the window.
   - `OPENROUTER_API_KEY`: default model `anthropic/claude-sonnet-5.5`.
   - `GROQ_API_KEY`: picks the first tool-capable model your key can use (gpt-oss-120b, Kimi, Llama 4, ...).
   - Both set: `LAB_AGENT_PROVIDER=openrouter` or `groq` chooses. `LAB_AGENT_MODEL` sets the exact model;
     `ask.cmd --models` lists what your provider offers.
   - `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` also work directly.
   - `LAB_AGENT_FREE_ONLY=1`: OpenRouter's zero-cost `:free` models only. One is picked from the live list (Nemotron 3
     Ultra first), with two more free ones as fallbacks; a paid `LAB_AGENT_MODEL` is refused. Free models are
     rate-limited by OpenRouter (roughly 50 requests a day on an account without credit).

## Use

```bat
watch.cmd                                  rem alerts until you close the window
watch.cmd --once                           rem one check: "healthy" or the problems
ask.cmd                                    rem "How is the lab right now?"
ask.cmd "why are database writes paused?"
ask.cmd --loadtest                         rem the newest load-test run
```

## The watcher's rules

Each rule is plain code in `labtools.check`, so alerts never depend on a model. A problem must show on 2 checks in a
row before it alerts, and be gone on 2 in a row before "recovered".

| Level | Rule |
|---|---|
| crit | HAProxy on a VM not healthy; no API answering; a lab crash test active; Docker not active |
| crit | Swarm node not Ready; no Swarm leader; pg / journal / api / haproxy service below its replica count |
| crit | Postgres: not exactly one primary; the primary read-only (database writes paused) |
| crit | Journal 3 on micro-lb-2 not running |
| warn | Only 1 local API healthy; tunnel paused or fewer than 4 links; prices over 10 s behind the clock |
| warn | Primary not synchronous; standby not streaming; trade counts differ by more than 5 |
| warn | The panel can't see a VM, or its state is over 15 s old |

Alerts go to `alerts.log` and the window. Set `ALERT_WEBHOOK_URL` to also POST each one as JSON
`{time, event, level, text}`, for example to an n8n webhook that forwards to your phone. With a model key set, a new
critical alert also gets a short lab-doctor explanation (at most one every 5 minutes).

## Safety

- Read-only by construction: the tools only call the panel's GET API and the public `/health`; the agents' specs offer
  no file, shell or write tools, and deny `*:write` / `*:exec`.
- IP addresses are masked before anything reaches a model. The lab's state (host names, service names, guard log lines)
  does go to the model provider whose key you set.
- `read_result` only opens real run folders under `loadtest/results/`.

## Tests

```bat
.venv\Scripts\python -m pytest -q test_agents.py
```

Offline, with ADK's scripted model: every rule fires on a made-up broken state, IPs are masked, the results tool can't
leave its folder, the watcher alerts once and recovers without flapping, and lab-doctor can't write files.
