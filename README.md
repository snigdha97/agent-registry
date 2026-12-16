# Agent Registry

A small sample of an **internal agent platform**: one central service where any team can register an agent and run it, without building its own infrastructure. A platform team owns the rules, the budgets and the logs. Agents run on [Claude Managed Agents](https://platform.claude.com/docs/en/managed-agents/overview), so nobody has to host an agent loop or a sandbox.

It shows three things a platform team usually has to answer for, and then compares running the same agents on Managed Agents against a self-hosted runtime ([docs/managed-vs-self-hosted.md](docs/managed-vs-self-hosted.md)).

| Concern | How the sample handles it |
|---|---|
| **Self-serve onboarding** | A team writes one YAML file (model, system prompt, tools, MCP servers, per-run budget) and submits it. No SDK code. |
| **Central control** | Every spec is checked against `config/policy.yaml` (allowed models, tools, MCP hosts, limits) before anything is created on Managed Agents. Rejections list every problem at once. |
| **Shared custom tools** | One team publishes a tool once (`tools/<team>/<name>.yaml` + a Python handler); other teams' agents list it in `custom_tools`. Sharing rules are checked at register time and on every call. See [docs/custom-tools.md](docs/custom-tools.md). |
| **Cost and visibility** | Each team has a monthly cap. Every run gets a hard Managed Agents session budget sized to fit what is left, and every session event is logged against the run. |

## Architecture

New to Managed Agents or this repo? Start with the learning guide: [docs/guide/index.html](docs/guide/index.html) (open it in a browser). It explains each feature with diagrams and links to the code.

```mermaid
flowchart LR
    subgraph Teams
        Y[agents/team/name.yaml]
        C[CLI or HTTP client]
    end
    subgraph Platform["Agent Registry (this repo)"]
        API[HTTP API + dashboard]
        POL[Policy check]
        BUD[Budget check and reserve]
        LOG[(SQLite: agents, runs, run_events)]
    end
    subgraph Anthropic["Claude Managed Agents"]
        AG[Agents, versioned]
        ENV[Shared environment]
        S[Sessions with budget cap]
    end
    Y --> API
    C --> API
    API --> POL -->|create / update| AG
    API --> BUD -->|sessions.create budget| S
    S -->|event stream| LOG
    AG -.-> S
    ENV -.-> S
```

**Register** (`POST /agents` or `registry apply`)

1. Parse the YAML into an `AgentSpec` (shape check).
2. Run `policy.validate` (platform rules). Any violation returns 422 and nothing reaches Anthropic.
3. Translate the spec into a Managed Agents agent payload (`policy.to_agent_payload`). The platform adds its own defaults: every built-in tool not requested is explicitly turned off (including web tools), built-in tools use the `auto` permission policy, and MCP toolsets stay on `always_ask`.
4. Create the agent once, or update it in place when the spec changes. Managed Agents versions the agent, so runs already in flight stay pinned to the version they started on. An unchanged spec is a no-op.

**Run** (`POST /agents/{team}/{name}/runs` or `registry run`)

1. Look up the team's spend this month. Finished runs count their reported cost, and runs still in flight count their full cap as a reservation, so parallel launches can't overshoot.
2. Session cap = min(the agent's `run_budget_usd`, the platform max, the team's remaining budget). If nothing is left, return 402.
3. Create a session on the shared environment, pinned to the agent version, with `budget.max_list_cost` set to the cap. Managed Agents enforces this cap itself, before every model request, so a runaway agent pauses with `budget_reached` instead of overspending.
4. Stream events into the run log. Tool calls the server flags as needing approval are denied, because runs are unattended. After the stream ends, events are backfilled from the list endpoint (de-duplicated by id) in case the stream dropped.
5. Record the session's reported `usage.list_cost` as the run's cost.

## Logs, evals and the dashboard

`python -m registry serve` opens a dashboard at http://127.0.0.1:8000. Every page works the same for any runtime, so Managed Agents, the self-hosted loop (and any backend added later) can be compared on the same agents and cases.

| Page | What it shows |
|---|---|
| **Overview** | Runtimes side by side (runs, completion, median time, time to first action, tokens, cost), what each runtime provides itself, recent runs, budgets |
| **Runs** | Every run, filterable by runtime, team, agent and purpose; each run opens a summary, its tool calls and a readable timeline, plus a Console link for Managed Agents runs |
| **Evals** | Latest eval score per runtime, pass rate per tag, which cases each runtime gets right, history |
| **Refusals** | Specs rejected by policy, runs refused for budget, tool calls denied or blocked |

Time, tokens and tool calls are measured by the registry from each run's events, the same way for every runtime. Cost is not: Managed Agents reports its own session cost, the self-hosted loop computes it from tokens, and the dashboard labels which is which.

Each backend keeps its own database (`registry-<backend>.db`). The dashboard reads all of them (`REGISTRY_DASHBOARD_DBS`, default `registry-*.db,.compare/*.db`), so runs and evals from every runtime appear together.

```bash
python -m registry show <run_id>                   # one run: summary + timeline
python -m registry audit                           # what the platform refused
python -m registry eval eng/code-review --reps 2   # eval suite on the current backend
python -m registry evals                           # past eval runs
```

Four eval suites, all runnable on any runtime:

| Suite | What it checks |
|---|---|
| `platform/guarantees` | The registry itself: policy rejects bad specs and private tools, team budgets refuse runs, the runtime stops a session at its cap, shared custom tools make the round trip, sharing rules hold at call time, side-effect tools stay dry runs, the run log is complete. Runs in a scratch database so it never touches real budgets. |
| `eng/code-review` | Finds planted bugs, right verdict, no false alarms (12 cases) |
| `eng/ci-failure-triage` | Right classification, and calls the shared `ci_test_history` and `service_owner_lookup` tools with the right input (3 cases) |
| `sre/log-triage` | Right cause and owner, and calls `page_oncall` only while the incident is ongoing, as a dry run (2 cases) |

```bash
python -m registry eval platform/guarantees
python -m registry eval eng/ci-failure-triage
```

Agent suites live in `evals/<team>/<agent>/` (see [evals/eng/code-review/README.md](evals/eng/code-review/README.md)). Eval runs draw on `eval_monthly_budget_usd` in `config/policy.yaml`, not on the team's budget.

![Evals page, offline fake backend](docs/screenshots/evals.png)

## Layout

```
config/policy.yaml          platform rules + team budgets (owned by the platform team)
agents/eng/*.yaml                  engineering agents: code review, CI failure triage, dependency upgrades
agents/sre/log-triage.yaml         incident log triage (Claude Opus 5.5)
agents/growth/weekly-metrics.yaml  metrics CSV summary (Claude Sonnet 5.5)
tools/<team>/                      shared custom tools: definition (.yaml) + handler (.py), by owning team
examples/                          sample inputs, specs that fail policy, custom_tools_quickstart.py
docs/managed-vs-self-hosted.md     comparison of the two runtimes
docs/custom-tools.md               how custom tools work and how teams share them
evals/<team>/<agent>/              eval suites: README + cases (input + expected result)
registry/
  spec.py                   AgentSpec and Policy models
  policy.py                 validation + Managed Agents payload translation
  service.py                register, budgets, launch/execute runs
  backends.py               ManagedAgentsBackend (real SDK) and FakeBackend (offline)
  selfhosted.py             SelfHostedBackend: own agent loop + local sandbox
  tools.py                  shared custom tool catalog, sharing rules, ToolExecutor
  compare.py                run the same agents on several backends
  runlog.py                 run summaries and timelines from the event log
  evals.py                  eval suites, graders, runner
  dashboard.py              HTML dashboard pages
  store.py                  SQLite store
  api.py                    FastAPI app + HTML dashboard
  cli.py                    `python -m registry ...`
tests/                      runs fully offline
```

## Quick start (no API key needed)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

python -m registry validate agents/sre/log-triage.yaml examples/rejected-agent.yaml
python -m registry apply                      # register everything under agents/
python -m registry run sre/log-triage --prompt-file examples/sample-incident.log
python -m registry budgets
python -m registry runs
python -m registry events <run_id>
```

With no Claude credentials available, the platform uses `FakeBackend`, which returns the same event shapes as Managed Agents and charges a flat 23 cents per run. Everything except the model's answer is real: policy, budgets, reservations, the run log and the API.

## Sample agents

| Agent | Model | Per-run cap | Input it expects | What it returns |
|---|---|---|---|---|
| `eng/code-review` | Claude Opus 5.5, high effort | $1.00 | A unified diff (`examples/code-review.diff`) | Blocking / should-fix / nit findings with file:line and a fix, plus a verdict |
| `eng/ci-failure-triage` | Claude Sonnet 5.5 | $0.40 | A failed CI log (`examples/ci-failure.log`) | Failing tests, root-cause line, classification (bug, flaky, env, dependency) and the smallest fix |
| `eng/dependency-upgrade-review` | Claude Sonnet 5.5 | $0.40 | A requirements diff with changelog notes (`examples/dependency-update.diff`) | Per-package bump type and risk, merge order, what to test |
| `sre/log-triage` | Claude Opus 5.5 | $0.50 | An incident log (`examples/sample-incident.log`) | Impact, likely cause, evidence, next steps |
| `growth/weekly-metrics` | Claude Sonnet 5.5 | $0.30 | A daily metrics CSV (`examples/weekly-metrics.csv`) | Week-over-week table and anomalies |

Each one does its analysis with tools in the sandbox (saving the input, then grep, awk or a short Python script) rather than by reading it, and each sample input has something planted to find: an SQL injection and a hard-coded key in the diff, a removed CI env var behind two date test failures, two major-version bumps among the dependencies.

```bash
python -m registry run eng/code-review --prompt-file examples/code-review.diff
python -m registry run eng/ci-failure-triage --prompt-file examples/ci-failure.log
python -m registry run eng/dependency-upgrade-review --prompt-file examples/dependency-update.diff
```

Offline, the fake backend answers each agent with a small rule-based analysis of the same input (`registry/fake_replies.py`), so demos show input-specific results. Those answers are clearly marked `[fake backend]`.

In a real setup the engineering agents would be triggered from your code host instead of the CLI: a PR webhook calls `POST /agents/eng/code-review/runs` with the diff, and a CI failure hook does the same for `ci-failure-triage`. Managed Agents can also mount the repository itself into the session (a `github_repository` resource) so the agent can read beyond the diff and run the tests; that is a natural next step for this sample.

## Custom tools shared across teams

Custom tools let an agent call internal systems through code the platform runs, so credentials never enter the sandbox. Here, the team that owns a system publishes the tool once and other teams reuse it:

| Tool | Owner | Usable by | Used by |
|---|---|---|---|
| `sre/service_owner_lookup` | SRE | every team | `eng/ci-failure-triage`, `sre/log-triage` |
| `eng/ci_test_history` | eng | eng, SRE | `eng/ci-failure-triage` |
| `sre/page_oncall` (side effects, dry run by default) | SRE | SRE only | `sre/log-triage` |

```bash
python examples/custom_tools_quickstart.py --dry-run   # smallest example: one agent, one tool
python -m registry tools                               # catalog, sharing, calls per team
python -m registry tools call sre/service_owner_lookup --as eng --input '{"service": "billing"}'
python -m registry validate examples/rejected-tool-share.yaml   # eng can't use SRE's paging tool
```

Details, the event flow, and when to use an MCP server instead: [docs/custom-tools.md](docs/custom-tools.md).

## Running against Claude Managed Agents

```bash
ant auth login                                # or: export ANTHROPIC_API_KEY=sk-ant-...
python -m registry apply
python -m registry run sre/log-triage --prompt-file examples/sample-incident.log
```

When credentials are available (an `ant auth login` profile, or `ANTHROPIC_API_KEY`), Managed Agents is used by default; choose one with `REGISTRY_BACKEND=managed-agents|self-hosted|fake`. Each backend gets its own database (`registry-<backend>.db`), so fake IDs never reach the real API.

The first run creates one shared environment (`agent-platform-shared`, `limited` networking) and reuses it after that. Each session prints in the Console under **Managed Agents > Sessions**, tagged with the team, agent and run id in its metadata.

Cost notes: Managed Agents is in beta, bills session runtime on top of tokens, and keeps session history until it is deleted. The sample agent's cap is $0.50 per run.

## Managed Agents vs self-hosted

`REGISTRY_BACKEND=self-hosted` runs the same specs with our own agent loop on the Messages API and a per-session local sandbox (`REGISTRY_SANDBOX=docker` for `docker run --network none`). To run every sample agent on both runtimes and get a side-by-side table (at most $5.20 in total; pass one agent and `--prompt-file` to run just that one):

```bash
python -m registry compare --all --out comparison.md
```

See [docs/managed-vs-self-hosted.md](docs/managed-vs-self-hosted.md) for what each side owns, cost, latency and control.

## HTTP API

```bash
python -m registry serve                      # http://127.0.0.1:8000, dashboard at /
```

| Method | Path | What it does |
|---|---|---|
| `POST` | `/agents/validate` | Check a spec (YAML or JSON body) without registering it |
| `POST` | `/agents` | Register or update an agent (needs `X-Team`) |
| `GET` | `/agents?team=` | List registered agents |
| `POST` | `/agents/{team}/{name}/runs` | Start a run, body `{"prompt": "..."}` (needs `X-Team`). Returns 202, 402 when over budget |
| `GET` | `/runs?team=` | Recent runs |
| `GET` | `/runs/{id}` | One run, with status, cost, cap and output |
| `GET` | `/runs/{id}/events` | The run's session event log |
| `GET` | `/teams`, `/teams/{team}/budget` | Monthly spend, reservations and remaining budget |

```bash
curl -X POST localhost:8000/agents -H 'X-Team: sre' --data-binary @agents/sre/log-triage.yaml
curl -X POST localhost:8000/agents/sre/log-triage/runs -H 'X-Team: sre' \
     -H 'content-type: application/json' -d '{"prompt": "ERROR payments timeout at 14:02"}'
```

`X-Team` is a stand-in for real identity. In production it would come from SSO or a service identity.

## Onboarding a new team

1. Platform team adds the team to `config/policy.yaml` with a `monthly_budget_usd` (the sample has `sre`, `growth` and `eng`).
2. The team adds `agents/<team>/<name>.yaml` in a PR. CI runs `python -m registry validate agents/**/*.yaml`.
3. On merge, CI runs `python -m registry apply`.

## Tests

```bash
pytest
```

The suite runs offline. `tests/test_managed_agents_backend.py` drives the real `ManagedAgentsBackend` through the real Anthropic SDK against a scripted HTTP server, so it checks the exact requests sent to Managed Agents (agent payload, session budget, tool denials, event backfill) without a key.

## What a production version would add

- Real auth (SSO or workload identity) and per-team API keys, instead of `X-Team`.
- Postgres instead of SQLite, and a queue/worker instead of in-process background tasks.
- Vaults for MCP credentials, attached per team at session creation.
- A human approval path for `always_ask` tools (today they are denied).
- Alerts at 80% of a team's budget, and Managed Agents webhooks instead of holding a stream open.
- Exporting the run log to your observability stack (OpenTelemetry).
