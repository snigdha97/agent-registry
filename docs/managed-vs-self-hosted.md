# Managed Agents vs self-hosted: what changes when you own the runtime

This repo runs the **same agent specs** two ways, behind the same registry, budgets and run log:

| | `managed-agents` backend | `self-hosted` backend |
|---|---|---|
| Code | `ManagedAgentsBackend` in `registry/backends.py` | `SelfHostedBackend` in `registry/selfhosted.py` |
| Agent loop | Anthropic runs it | Our manual tool-use loop on the Messages API |
| Sandbox | A container per session on Anthropic's infrastructure | A working directory per session on our host (local subprocess, or `docker run --network none`) |
| Lines of backend code | ~80 | ~300 |

Both take the identical agent payload and emit events in the same shapes, so everything above the backend (policy, budgets, reservations, dashboard, API) is shared. The difference you see is only the runtime.

## Try it

```bash
ant auth login        # or: export ANTHROPIC_API_KEY=sk-ant-...
python -m registry compare --all --out comparison.md
```

This runs both sample agents (`sre/log-triage` on Claude Opus 5.5 and `growth/weekly-metrics` on Claude Sonnet 5.5) on both backends and writes a table of status, wall time, time to the agent's first action, model requests, tool calls, tokens and cost. Each run is capped by the agent's `run_budget_usd` ($0.50 and $0.30), so `--all` spends at most $1.60.

You can also pick one backend for normal use: `REGISTRY_BACKEND=self-hosted python -m registry run growth/weekly-metrics --prompt-file examples/weekly-metrics.csv`.

## Who owns what

| Concern | Managed Agents | Self-hosted (this sample) | What owning it means in production |
|---|---|---|---|
| **Agent loop** | Anthropic: tool calls, retries, context compaction, prompt caching | Us: `SelfHostedBackend.run`, about 100 lines, no compaction | Handle long contexts (compaction or truncation), retries and rate limits, `pause_turn`, refusals, parallel tool calls, and model migrations yourself |
| **Sandbox** | Per-session container with bash, files and code execution. `limited` networking with an allowlist | Per-session directory. Path checks on file tools. Bash runs as a host subprocess with a scrubbed env, or in Docker with no network | Real isolation (gVisor/Firecracker/k8s jobs), image patching, resource limits, cleanup, and egress control are all yours |
| **Tool permissions** | Server-side `auto` policy evaluates every call against the session content; `always_ask` for MCP | A regex deny list (`DENY_PATTERNS`) | A meaningful policy engine is a project of its own |
| **State and logs** | Sessions, event history and transcripts are stored by Anthropic and visible in the Console session viewer | `agents.json`, per-session `session.json` and `events.jsonl` on local disk | Storage, retention, search, and a viewer. On the flip side, data never leaves your infrastructure except model calls |
| **Agent versions** | Built in: immutable versions, sessions pin to one | Our JSON file keeps a version list | Easy to build, but it's yours to keep consistent |
| **Budgets** | Platform-enforced `budget.max_list_cost` checked before every model request | Our own pre-request gate using a local price table | You maintain the price table and the cost math, including cache and fallback pricing |
| **Secrets** | Vaults: MCP OAuth with auto-refresh, and env-var secrets substituted at egress so the sandbox only sees a placeholder | The API key stays in our process and is stripped from the tool env. No MCP support in this sample | Secret storage, rotation, and keeping secrets away from model-driven code |
| **MCP servers** | Declared on the agent, credentials from vaults | Not implemented here: `register` rejects MCP agents on this backend | An MCP client, OAuth flows, token refresh, per-team credentials |
| **Scaling** | Anthropic schedules sessions and containers | One process per run on our host | Queues, workers, autoscaling, and keeping long-lived streams alive |
| **Uptime and on-call** | Anthropic's | Yours | Paging, upgrades, capacity |

## First measured run (2026-11-28)

One run of each agent on each runtime, from a MacBook, via `python -m registry compare --all`:

| Agent | Backend | Wall time | First action | Model requests | Tool calls | Tokens in / out | Cost |
|---|---|---|---|---|---|---|---|
| sre/log-triage | managed-agents | 21.9s | 12.7s | 2 | 2 | 17,014 / 2,299 | $0.10 |
| sre/log-triage | self-hosted | 20.0s | 9.3s | 3 | 2 | 9,598 / 2,268 | $0.07 |
| growth/weekly-metrics | managed-agents | 8.5s | 5.2s | 2 | 1 | 10,554 / 855 | $0.02 |
| growth/weekly-metrics | self-hosted | 7.3s | 3.4s | 2 | 1 | 2,412 / 779 | $0.01 |

All four runs completed, and the answers were equivalent in substance: both runtimes found the missing `PAYMENT_PROVIDER_TIMEOUT_MS` config as the incident's cause, and both computed the same week-over-week table and flagged the same 11-18 activations dip.

What the numbers suggest, with the caveat that this is a single run each:

- **Input tokens are higher on Managed Agents** for the same work (about 1.8x and 4x here). The built-in toolset and harness add context to every request that our six small tool definitions don't. On short tasks this is the main cost difference; on long ones caching narrows it.
- **The first action comes about 2 to 3 seconds later on Managed Agents**, consistent with provisioning a container at session start. Total wall time is close because the work itself dominates.
- **Total cost was $0.12 on Managed Agents and $0.08 self-hosted.** The self-hosted figure is this sample's own estimate from list prices in `selfhosted.py`, and leaves out the compute, storage and engineering time that the table under "Who owns what" describes.

Run it several times before drawing conclusions; per-run variance is large.

## Cost

Both pay the same per-token list prices for the model. The differences:

- **Managed Agents** adds session runtime at $0.08 per active hour (and web search at $10 per 1,000 if enabled). For a one-minute triage run that is about a tenth of a cent, so tokens dominate. Prompt caching is automatic.
- **Self-hosted** adds your own compute, storage and, above all, engineering time to build and run what the table above lists. This sample turns on prompt caching and server-side refusal fallbacks explicitly.

A rough sense of scale for a short run: 6 model requests averaging 8K input and 400 output tokens on Claude Opus 5.5 is about 48K input and 2.4K output tokens, roughly $0.19 + $0.05 = $0.24 before caching. Caching lowers the input side considerably on both runtimes. Use `registry compare` to get real numbers for your agents; these figures are illustrative. See the measured run above.

## Latency

- **Managed Agents** provisions a container when a session starts, and events come back over a server-sent event stream. Expect some start-up time before the first action, then tool calls run next to the loop.
- **Self-hosted** has no container start in local mode, so the first model request goes out immediately. Every tool call is a round trip from our process to the API and back. In Docker mode each bash call starts a fresh container, which adds start-up time per call.

The `First action` and `Wall time` columns in `registry compare` show this for your own agents. Don't generalise from a single run; variance between runs is large.

## Control and compliance

Pick **self-hosted** when you need something Managed Agents doesn't offer:

- Data must stay in your network, or you need Zero Data Retention or HIPAA coverage (Managed Agents isn't eligible for these today).
- You must run through Amazon Bedrock, Vertex AI or Microsoft Foundry, where Managed Agents isn't available.
- You need tools that must run inside your network, a custom loop shape, or a model provider mix.

Pick **Managed Agents** when the goal is to let many teams ship agents without each of them, or you, rebuilding the right-hand column above. That is the default for a platform team's first version.

There is also a middle option this sample doesn't build: a Managed Agents environment with `config: {type: "self_hosted"}` keeps the agent loop, versions, budgets and event history on Anthropic's side, while tool calls execute on workers in your own infrastructure. That is worth evaluating when the sandbox is the only thing you need to own.

## What the self-hosted backend in this sample leaves out

Context compaction, retries on 429/5xx beyond the SDK's defaults, streaming, MCP, real sandbox isolation in local mode, a durable queue, and multi-host scaling. Each one is part of the real cost of owning the runtime.
