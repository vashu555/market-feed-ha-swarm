# HA Lab Agent Implementation Guide

**Implementation snapshot: 1 December 2026 · Local control panel: http://127.0.0.1:8766/**

This guide explains the AI features currently implemented in the HA market lab: what they do, how a question becomes an answer, where information is saved, and what crosses from your PC to a model provider. The visual HTML companion renders all diagrams offline and can be printed to PDF.

**Your PC runs the panel, tools, monitoring rules and ADK. Groq supplies the AI responses. The cloud VMs run the market lab.** The current provider setting is `groq`, meaning Groq's API, rather than a configured xAI Grok endpoint. ADK means Agent Development Kit.

The installed versions checked for this snapshot are ADK 0.3.1 and Deep Agents 0.7.32. The panel reports the agent environment ready and the watcher running. These are observations at documentation time, not continuous status indicators in this guide.

## 1 The implemented features at a glance

```mermaid
flowchart TB
  A[HA lab assistant] --> B[Ask the lab]
  A --> C[Watcher]
  A --> D[Load test analyst]
  A --> E[Recovery suggestions]
  A --> F[Local history]
  A --> G[Quality checks]
  A --> H[Resources on all three VMs]
  H --> H1[CPU, RAM, storage, swap, load and uptime]
  B --> B1[Current health, logs and database checks]
  C --> C1[Fixed rules, alerts and recoveries]
  D --> D1[Read saved reports and explain results]
  E --> E1[You approve a limited recovery action]
  F --> F1[Events, incident notes and run records]
  G --> G1[Offline tests and six model evaluations]
```

| Component | Implemented purpose | Uses a model? |
|---|---|---|
| Lab doctor | Explains current state, investigates recent incidents, reads deeper logs and proposes recovery steps | Yes |
| Load test analyst | Reads existing result files and explains verdicts, latency, failed orders, gaps and testing limitations | Yes |
| Watcher | Checks fixed rules, confirms problems and recoveries, and writes alerts | Basic detection: no. Critical explanations and incident summaries: optionally yes |
| VM resource monitoring | Reads host CPU, RAM, swap, local filesystem usage, inodes, load and uptime on Mumbai, Hyderabad and micro; displays fresh/stale readings and checks capacity | Collection, display and warning rules: no. Chat explanations: yes |
| Desktop VM alerts | Native Windows notification when any VM becomes unavailable, and another after confirmed recovery; enabled by default with an on/off control and test button | No |
| Panel chat | Sends questions, includes recent conversation, displays answers and suggestion buttons | Through the lab doctor or analyst |
| Incident memory | Saves short notes after all critical alerts in a tracked incident recover; makes notes available to later investigations | Model-written when available; code-generated fallback |
| Recovery buttons | Execute existing panel actions after a person approves | Execution is panel code, not model code |
| Tests and evaluations | Exercise rules, tools, restrictions and sample answers | Offline tests use scripted responses; evaluations use the configured model |

### Resources monitored on all three VMs

**Mumbai VM → Hyderabad VM → micro VM: each has its own readings.** These are measurements of the whole machine, including applications outside this lab. The micro VM is monitored even though it is drained of Swarm tasks.

| Reading | What it means | Where it appears |
|---|---|---|
| CPU usage and logical CPU count | Busy CPU time as a percentage across all logical CPUs, averaged over the collection pass; the sample duration is shown | Each VM card and `vm_resources` |
| Memory (RAM) | Used, total and available memory; used = total minus Linux `MemAvailable`, which accounts for reclaimable memory | Each VM card and agent status |
| Storage | Used percentage, used/total space and available space for local mounted filesystems, including `/` and mounted data volumes | Each VM card and agent status |
| Filesystem inodes | Percentage of file entries used; a filesystem can run out of these before its bytes fill up | Storage details and capacity warnings |
| Swap | Used/total swap and percentage; machines with no swap explicitly say “Not configured” | Each VM card and agent status |
| Load and uptime | Load averages over 1, 5 and 15 minutes, plus time since the VM booted; load is not CPU percentage | Each VM card and agent status |

**Data flow:** Linux `/proc` + local `df` readings → existing SSH collector → panel memory → VM resource cards / local watcher → selected agent evidence → Groq → answer and local ADK records.

No additional monitoring agent or package is installed on the VMs. Collection uses the existing SSH stream and works independently of Docker health. Pseudo filesystems, container overlays, read-only snap images and network mounts are excluded from storage reporting. Values use GiB (1,024³ bytes), and disk available space can differ from total minus used because the filesystem reserves some blocks.

The panel shows the observation time in IST. Readings older than 15 seconds, or from a disconnected collector, are labelled stale. Missing measurements remain unknown. CPU readings average only the reported collection interval; the watcher does not establish that CPU stayed high for the entire time between its checks.

Try **“Show CPU, memory and storage for all three VMs”**, **“How much disk space is available on micro?”**, or **“Which VM is using the most RAM?”** The `vm_resources` tool reads the latest local snapshot without opening another SSH query. The normal AI response still depends on provider latency and limits.

The agent is an operations assistant around the simulated market lab. Price delivery, journal confirmation and PostgreSQL failover continue through the lab's existing application and infrastructure code.

## 2 Where each part runs

```mermaid
flowchart LR
  V[Cloud VMs: Mumbai, Hyderabad and micro] -->|SSH observations| P[Your PC: panel.py]
  B[Your PC: browser] -->|Question and recent conversation| P
  P -->|Local subprocess| A[Your PC: ask.py and ADK]
  A -->|Local read APIs and files| T[Your PC: labtools.py]
  T -->|Selected observations| A
  A -->|HTTPS: instructions, question and evidence| G[Groq API]
  G -->|Answer or requested tool call| A
  A -->|Answer and proposals| P
  P -->|Display| B
```

The panel keeps SSH connections to the three machines and runs a fixed collection script. That script reads container and Swarm state, HAProxy health, tunnel links, feed information, database state, recent events and host CPU/memory/storage resources on all three VMs. Collection repeats after each frame with a one-second sleep; slow queries can lengthen the interval. The browser polls panel state every second.

The agent reaches the panel over local HTTP. Deeper queries use fixed panel endpoints which execute selected SSH commands. Groq receives the resulting text when included in a model request; Groq does not open the SSH connection or directly run a command on your VM.

On panel connection/reconnection, the panel also copies its state and crash helper scripts into `/var/tmp` on the machines. This is existing panel setup behaviour, separate from an agent choosing a tool.

## 3 What happens when you ask a question

```mermaid
flowchart TB
  Q[1. You ask a question] --> H[2. Browser adds up to three successful prior turns]
  H --> P[3. Panel validates request and launches ask.py]
  P --> F[4. Local code gathers relevant facts]
  F --> M[5. ADK sends context to the configured model]
  M --> C{Model needs a tool?}
  C -->|Yes| T[6. ADK checks and executes an offered local tool]
  T -->|Tool result becomes additional evidence| M
  C -->|No| R[7. Panel displays the answer and any proposals]
  R --> S[8. Browser history and ADK records remain on the PC]
```

1. You choose the lab doctor or tick the load-test analyst option. Quick question buttons cover current health, the last hour, the database and the latest load test.
2. The browser sends the question plus up to three successful previous question/answer pairs from the same agent mode. The panel limits the new question to 2,000 characters and each prior question/answer to 500/1,500 characters.
3. `/api/chat` checks the panel token and accepts at most two concurrent panel questions. It starts `agents/ask.py` in the agents' own Python environment. The panel waits up to 240 seconds for the subprocess.
4. The script reads configuration, selects a provider/model, loads the relevant TOML instructions and creates an ADK agent with explicitly offered tools.
5. For lab-doctor requests, code gathers `lab_health` before the model starts. History-related wording also gathers a computed timeline. Questions about who started, stopped or changed something also gather filtered sudo logs from Mumbai and Hyderabad. This preparation is keyword-based; it is not a full language parser.
6. The model receives the job instructions, question, included history, gathered facts and tool definitions. It may request a named tool with arguments. ADK executes that tool locally and returns its output on a subsequent model call.
7. The final answer and proposal metadata return through the panel to the browser. The UI shows a waiting timer while the request runs; it does not currently stream each investigation step.

Each question creates a new ADK run/thread. Follow-ups work through explicitly included recent conversation, not automatic reuse of the entire previous ADK thread. The incident notebook is separate memory that the model can request through a tool.

## 4 What is sent to Groq

**Groq is the currently selected destination.** The gateway base URL in code is `https://api.groq.com/openai/v1`. The OpenAI-compatible client format and an internal `openai:` model prefix do not mean these Groq requests are sent to OpenAI.

| Data | Sent to the model provider? | How it is selected |
|---|---|---|
| Your new question | Yes | Submitted through chat or the command-line helper |
| Recent conversation | Yes, when included | Up to three successful prior turns of the same mode, with character limits |
| Agent instructions | Yes | Relevant TOML prompt describes architecture, tools and answer rules |
| Tool names, descriptions and argument schemas | Yes | The agent's offered tool list |
| Current health and selected status | Yes, when gathered or requested | Local checks and status tools |
| VM resource measurements | Yes, when selected by a status/resource tool or included in health warnings | CPU, RAM, swap, storage, inode usage, load, uptime and observation times; collection itself does not call Groq |
| Incident times, durations and event text | Yes, when gathered or requested | Timeline built from local panel events and watcher logs |
| Service and sudo log excerpts | Yes, when gathered or requested | Fixed queries, bounded output and pattern masking |
| Database observations | Yes, when requested | Roles, trade counts, most recent trade time, hourly count and replication information |
| Load-test results | Yes, for requested runs | `summary.json` and `report.md`, up to 15,000 characters each before masking |
| Prior incident notes | Yes, when requested | Date-filtered notebook text, capped at 8,000 characters |
| Tool outputs during the investigation | Yes | Returned as evidence for subsequent model calls |
| Model API key | Sent to its API service as authentication | Used in the request authorization header; not deliberately inserted into the prompt |
| SSH private keys and the full configuration files | Not deliberately uploaded by these tools | The panel uses SSH keys; scripts read configuration locally |
| Entire repository or complete trade database | No automatic upload implemented | Only selected prompt text and tool results are supplied |

Model calls also occur without a chat message when the watcher requests a critical-alert explanation or an incident summary. Running `evals.py` sends synthetic cases to the configured provider. Fixed monitoring checks alone do not require model inference.

The code also supports OpenRouter and direct Anthropic/OpenAI configurations. The current model setting is blank, so Groq selection uses its available-model list and the code's preference order. The response's model label and run records identify the model actually selected for a request. No fixed model name is asserted by this guide.

`LAB_AGENT_FREE_ONLY=1` is present in the inspected configuration, but the zero-price filtering and fallback list are implemented for **OpenRouter**. That flag does not establish a Groq spending limit. The current agent TOML files do not specify a dollar budget.

### Masking and the limits of masking

`labtools.mask()` replaces IPv4-shaped strings, certain secret assignments, and long token-like strings on several diagnostic paths. ADK additionally redacts recognised secret patterns and selected environment-secret values from tool results, telemetry and traces.

Masking is not applied uniformly to every outgoing input. In particular, the raw user question and included chat history do not pass through `labtools.mask()`. Pre-gathered health text and `site_check()` also do not use that helper. Hostnames, service names, public domains, usernames in filtered logs and operational details can remain visible to the provider. The rules are not a guarantee that every secret or identifier is removed.

The configuration files and local records are not encrypted by this application. Git-ignore rules keep many runtime files out of ordinary commits; they do not encrypt or delete them. Provider-side retention and training treatment depend on the provider/account settings and cannot be established from this repository.

## 5 What is saved on your PC

```mermaid
flowchart TB
  P[Your PC] --> B[Browser storage]
  P --> L[Lab project files]
  B --> C[sessionStorage: recent chat and proposals]
  L --> E[Panel event log: latest 200 entries]
  L --> W[Watcher alerts and incident notebook]
  L --> A[ADK runs, traces, events and SQLite checkpoints]
  L --> R[Existing load-test results and evaluation outputs]
  L --> K[Configuration and local access credentials]
```

Paths below are relative to the lab repository root, except browser storage and external SSH keys.

| Location | What it contains | Lifetime and use |
|---|---|---|
| Panel process memory: latest `frame.resources` for each VM | Most recent resource readings and observation timestamp | Replaced by the next collected frame; cleared when the panel process stops; no continuous resource-history database |
| Browser `sessionStorage`, key `chat` | Last 30 chat entries saved by the UI, including answer, model label and proposals | Browser-tab session storage; survives normal reloads. New chat clears this UI history |
| `scripts/demo/web/panel-log.json` | Last 200 panel action and selected guard-event records, with times, output and result | Saved after changes on a three-second loop; loaded after a restart |
| `agents/alerts.log` | ALERT, RECOVERED, EXPLAIN and NOTED entries | Appended locally; panel shows up to 40 recent parsed entries from the last 400 lines |
| `agents/incidents.md` | Incident notes with observed start/end, impact, cause, recovery and follow-up where available | Created/appended when an incident finishes; queried by `past_incidents` |
| `agents/.state/desktop-notifications.json` | Desktop notification on/off preference | Saved by the panel; missing file defaults to enabled |
| `agents/.state/desktop-outages.json` | IDs of VMs with an already-notified outage | Prevents repeat outage notifications after a watcher restart |
| `agents/.state/desktop-delivery.log` | Notification submission/failure records | Local delivery diagnostics; submission does not prove a banner was visible |
| `agents/.state/watch.heartbeat` | Watcher activity timestamp | Updated during monitoring; panel uses its file age to infer watcher liveness |
| `agents/.state/panel-read-token` | Current panel port and separate token for diagnostic GET endpoints | Rewritten at panel start; read by deeper diagnostic tools |
| `agents/.state/lab-doctor/runs/` | Run JSON records, `.events.jsonl` event logs and `.trace.json` traces | Per-question and background AI execution history |
| `agents/.state/loadtest-analyst/runs/` | Corresponding analyst records | Per-analysis history |
| Each agent state folder's `checkpoints.sqlite` | Saved graph execution state, including messages/tool context | ADK checkpoint storage; not just numeric metrics |
| Each agent state folder's `threads.json` | Thread ownership map | ADK bookkeeping |
| `agents/.state/evals/` | Evaluation scores, questions, answers, timings and proposed actions | Written when model evaluations are run |
| `loadtest/results/<run>/` | Existing test reports, summaries and other test artifacts | Read by the analyst; generated by the load-test system |
| `agents/.env` | Model credentials and agent settings | Loaded into local process environment; secret values are not reproduced here |
| `scripts/.env` and referenced SSH key files | Connection settings and paths to server credentials | Used by the panel; private keys may be stored outside this repository |
| `agents/.venv/` | Python packages and installed ADK code; setup may retain extracted ADK source | Local executable dependencies |

**ADK stores content as well as metadata.** Run records save the submitted input, which may include recent history and gathered facts, plus final output and execution status. Checkpoints preserve execution messages. Event logs and traces use redaction, but that does not mean every saved file is a fully sanitised copy. Default telemetry omitting full prompts is not equivalent to having no local prompt history.

Current machine snapshots and watcher debounce counters primarily live in process memory. The watcher does not continuously archive every complete snapshot or every CPU/memory/disk sample. Capacity alerts and recoveries are appended to `agents/alerts.log`. Measurements included in agent questions, tool results or answers may also remain in the ADK records and browser chat described above. There are no historical resource charts or per-process/container resource measurements in this implementation. The panel's action token is generated in memory and embedded in the served page; it is distinct from the diagnostic read token file.

“New chat” does not erase ADK records, alerts, incident notes or panel events. No general automatic retention/cleanup policy is implemented for the accumulated ADK history, alerts or incident notebook. Some files are created only when the corresponding feature runs.

The market's actual order journals and PostgreSQL databases live on the cloud machines. The local agent stores diagnostic observations and execution records; it does not create a complete local replica of those databases.

## 6 The watcher and automatic explanations

```mermaid
flowchart TB
  S[Read panel state every 30 seconds by default] --> C[Evaluate fixed Python rules]
  C --> D[Problem present on two consecutive checks]
  D --> A[Append ALERT locally]
  A --> M[New critical alert: optional AI explanation]
  M --> L[Append EXPLAIN locally]
  A --> R[Problem absent on two consecutive checks]
  R --> E[Append RECOVERED locally]
  E --> I[When all critical alerts clear: write incident note]
```

The watcher checks HAProxy availability, local API counts, tunnel status, old feed ticks, Docker/Swarm state, service replica counts, PostgreSQL roles/read-only/synchronous/receiver state, trade-count differences and the micro VM's journal container. It warns when a machine view is missing or older than 15 seconds.

For **all three VMs**, it also warns when CPU, RAM, any reported local filesystem or its inode usage is **85% or higher**. These are capacity warnings, not proof of a user outage, and do not trigger a critical-alert AI explanation on their own. Swap, load and uptime are informational. Resource warnings use the same two-check confirmation/recovery rules. An unavailable or stale resource reading keeps capacity unconfirmed rather than declaring recovery; a missing collector is also reported through the normal link warning. Older collectors without resource fields remain compatible and show resources as unavailable until updated.

A condition must appear twice consecutively before an alert, and disappear twice consecutively before recovery. At the default interval, detection commonly takes roughly 30–60 seconds plus collection time. Those are observed detection times, not exact outage boundaries.

For new critical alerts, a configured model can produce a brief explanation, throttled to at most one explanation start per five minutes within that watcher process. When the last active critical alert clears, an asynchronous task writes an incident note. It asks the model for five lines; if a model is unavailable or fails, code writes alerts and computed timeline information instead. That note-generation path is separate from the critical-explanation throttle.

The panel starts a watcher if a fresh heartbeat is absent, checks again every 60 seconds, and treats a heartbeat under 90 seconds old as alive. A panel-launched watcher checks its parent PID and ends when that panel process goes away. Standalone `watch.cmd` also exists.

If `ALERT_WEBHOOK_URL` is configured, `record()` posts recorded events to that address, including explanation/note events as they are recorded. This is an additional external destination beyond the model provider. The inspected configuration file has no webhook URL set. Process environment settings can override file values.

### Windows desktop notifications

**VM observation → two consecutive failed checks → Windows desktop notice → two confirmed healthy checks → recovery notice.** All three VMs are covered: Mumbai, Hyderabad and micro. This path runs locally and does not call Groq.

The watcher reads the panel's local snapshot and combines fresh SSH observations with Swarm node status. A missing/stale connection is described as **unreachable**, because a network failure does not prove a VM is powered off. Simulated crashes are labelled as tests. One ongoing outage produces one notice per VM; the saved outage identities prevent repetition when the watcher restarts. An unreadable panel or unknown cluster status cannot establish recovery.

At the default 30-second polling interval, two observations normally take about 30–60 seconds to confirm, plus collection and delivery time. The panel's **Watcher alerts** area has a **Desktop alerts** checkbox and **Test notification** button. Both use a panel-token-protected local endpoint. The test is clearly labelled and does not stop any VM or create a fake incident.

The helper uses Windows' notification-area API through a hidden PowerShell process, with no extra package installation. Notification text is passed as JSON data, not executable shell text. The browser tab can be closed, but the PC must remain awake and the local panel and watcher must keep running. Windows notification settings can suppress banners. This is local desktop monitoring, not an always-on remote alert service.

## 7 Tools the model can actually use

| Offered tool | What runs locally | Information returned |
|---|---|---|
| `lab_health` | Fixed checks on panel state | Problem list, or an all-checks-pass message |
| `lab_status` | Formats the current machine snapshots | Roles, services, containers, feed, database and host-resource observations |
| `vm_resources` | Reads current panel snapshots for `all`, `mumbai`, `hyderabad` or `micro` | CPU, RAM, swap, local storage/inodes, load, uptime, observation time and freshness; no extra remote command |
| `lab_timeline` | Combines panel events and watcher alerts; pairs descriptions in code | Events and computed durations; requested window capped at seven days |
| `service_logs` | Read-token GET to panel; fixed SSH log query | Up to 150 recent lines for an allow-listed market service |
| `sudo_log` | Read-token GET; fixed query with lab-related/noise filters | Up to 80 matching command records; recognised timestamps converted to IST |
| `db_check` | Fixed database queries through the panel | Roles, counts, latest trade time and replication state |
| `past_incidents` | Reads the local notebook | Matching recent incident notes |
| `site_check` | Requests each configured public address's `/health` | Status code and elapsed time |
| `propose_action` | Checks action allow-list and current conditions | A proposal for a person to approve; no server mutation |
| `list_results` | Lists saved result folders | Up to 30 folder names |
| `read_result` | Reads named/latest result files | Capped summary and Markdown report text |

The first ten tools belong to lab-doctor; the final two belong to loadtest-analyst. `lab_events` and `lab_alerts` are implemented and registered in Python but are absent from the current lab-doctor `surface.offered` list, so they are not directly offered to that model. Their underlying sources are used through the timeline and preparation code.

There is no MCP server involved in this integration. These are ordinary Python tools and local HTTP endpoints. No model-controlled generic shell, arbitrary SQL, file-editing or sub-agent tool is offered by these two specifications.

## 8 How a suggested recovery is executed

```mermaid
flowchart LR
  A[Model proposes a recovery] --> B[Local allow-list and condition check]
  B --> C[Panel displays Yes and No]
  C --> D[You click Yes and confirm]
  D --> E[Browser sends token-protected action request]
  E --> F[Panel runs the existing SSH action]
  F --> G[Result appears in What happened]
```

The seven allowed suggestions are: unfreeze HAProxy on either VM, restore either VM from a lab crash test, reactivate either drained VM, and start the micro voter. A proposal is generated through `propose_action`; if a model writes a recognised action in JSON-shaped answer text instead, a fallback passes it through that same proposal function.

The panel filters proposals again. The browser displays Yes/No, disables old suggestions after ten minutes and asks for confirmation before POSTing to `/api/action`. Its separate panel token authorises that request. The AI agent's diagnostic token cannot authorise an action POST.

The endpoint starts a background action and returns HTTP 202. The chat says “Started”; the action's result is recorded in “What happened.” This does not yet provide automatic post-action verification of every affected service.

Current expiry is enforced by the browser. The backend receives an action ID, not a durable proposal/approval record, and does not universally repeat the agent's proposal precondition at execution time. Some individual actions have their own safeguards. The allow-list controls what the agent may suggest; the panel's manual controls contain additional actions.

## 9 History and incident memory

There are three distinct forms of memory:

1. **Conversation:** browser session history, with only the latest three relevant successful turns included in the next question.
2. **Operational history:** panel events and watcher alerts, used by the timeline function.
3. **Incident notes:** `incidents.md`, requested through `past_incidents` to recognise possible repeats.

`timeline_text()` calculates durations from matching event descriptions in Python. It can pair crash/restore, drain/reactivate, freeze/unfreeze, selected database transitions and alert/recovery descriptions. It returns the newest 120 events in its textual listing. A requested seven-day window cannot restore events already removed from the panel's 200-entry history.

The current implementation can label an unmatched opening event as not ended yet. That is a log-pairing result, not proof the service is still down. A start before the selected time window, missing recovery event or failed action can affect the interpretation. “Yesterday” currently expands to a lookback from yesterday's midnight through now, rather than an exclusive previous-calendar-day filter.

## 10 Limits and runtime behaviour

| Setting | Current implementation |
|---|---|
| Lab doctor budget | 14 model steps and 240 active seconds per turn |
| Analyst budget | 8 model steps and 180 active seconds per turn |
| Panel subprocess timeout | 240 seconds per chat request |
| Concurrent panel questions | Two; watcher model tasks run through separate paths |
| Gateway response cap | Defaults to 2,000 output tokens per call; environment override supported |
| Plan-first mode | Explicitly disabled for these requests |
| Permissions | Doctor: `lab:read`, `lab:propose`; analyst: `results:read` |
| Tool exposure | Explicit `surface.offered`; both specs deny `*:write` and `*:exec` |
| HTTP exposure | Panel binds localhost and checks Host headers; action/chat POSTs require the panel token |
| Deep diagnostic reads | `/api/logs`, `/api/sudolog`, `/api/dbcheck` require a separate read token |
| Status reads | `/api/state` and `/api/agents` use Host checking without that read token |

The agent Python process can access the local files and credentials available to its operating-system account. Its offered-tool restrictions constrain model-requested calls; they are not a separate OS security boundary. “Read-only agent” describes its lab-facing capabilities, while the host deliberately writes logs, checkpoints, notes and local bookkeeping.

## 11 Current limitations that affect interpretation

- The panel feed parser retains answering API, region and tick, but drops additional trading/journal details from `/whoami`. Running journal containers do not by themselves prove a fresh order can be confirmed.
- `/health` measures price-feed freshness, not the whole trading system. PostgreSQL can be unavailable while journal-based order confirmation continues, provided sufficient journals and valid prices remain available.
- The fixed check function warns about stale frames but still uses those frames for other checks. Missing observations should not be treated as current proof.
- The no-problems branch reports an all-checks-pass message without a complete schema/completeness gate. An empty or incomplete state needs careful interpretation.
- Some database alert wording speaks of trades being on one VM during asynchronous replication; that refers to PostgreSQL replication and must not be mistaken for the number of journal copies.
- Sudo filtering identifies matching commands and OS account names. It does not reliably establish the identity or intent of an individual behind a shared account.
- Alerts survive as log text, but active-alert/debounce counters and the watcher's current incident state are not restored from a durable incident database.
- Automatic service-by-service recovery verification, full long-term snapshot history, streamed tool progress and server-side proposal expiry are not implemented here.

## 12 Testing and source map

`test_agents.py` includes offline checks for monitoring rules, tool access, masking examples, result selection, provider setup, timeline pairing, allowed proposals and incident-note fallback. `conftest.py` redirects live log/state paths to temporary locations and disables webhook posting during those tests.

`evals.py` defines six synthetic cases: a 30-second crash, paused database writes, healthy state, frozen HAProxy requiring a suggestion, a repeat incident, and a manually scaled service. It runs the configured model, checks required/forbidden answer patterns and expected proposals, and saves scores and answers locally. These evaluations can consume provider usage even though the infrastructure observations are synthetic. They are not a production-accuracy guarantee.

| Source | Role in this guide |
|---|---|
| [Panel interface](../scripts/demo/web/index.html) | Chat, session storage, recent history, suggestion approval, polling |
| [Panel backend](../scripts/demo/web/panel.py) | Collection, event persistence, agent subprocesses, read endpoints and actions |
| [Collection script](../scripts/demo/web/mkt-state.sh) | Machine observations read over SSH |
| [Agent launcher](../agents/ask.py) | Provider selection, fact gathering, ADK execution and answer/proposal return |
| [Tools and fixed checks](../agents/labtools.py) | Diagnostic tools, masking, timeline, notes, result reading and proposal checks |
| [Watcher](../agents/watch.py) | Alert confirmation, explanations, incident notes, heartbeat and webhook |
| [Lab doctor specification](../agents/lab-doctor.toml) | Instructions, offered tools, permissions and budgets |
| [Analyst specification](../agents/loadtest-analyst.toml) | Result-analysis instructions, tools and budgets |
| [Offline tests](../agents/test_agents.py) / [test isolation](../agents/conftest.py) | Synthetic tests and separation from live records |
| [Model evaluations](../agents/evals.py) | Six answer-evaluation cases and saved reports |
| [Agent setup](../agents/setup.cmd) | Local Python environment and ADK installation |
| [Market API](../api/app.py) / [current architecture](NO-GAP.md) | Feed health, journal-based order confirmation and PostgreSQL ingestion |

Installed ADK modules under `agents/.venv/Lib/site-packages/adk/` supply run records (`context.py`), execution (`runner.py`), SQLite checkpoints (`compile.py`), tool enforcement/redaction (`middleware.py`) and events/traces (`telemetry.py`, `trace/`). This guide describes the inspected implementation; sample diagrams do not execute model requests or lab actions.
