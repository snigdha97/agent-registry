# Custom tools, and sharing them across teams

A **custom tool** on Claude Managed Agents is a tool the agent can call but
Anthropic does not run. You give the agent a name, a description and a JSON
input schema. When the agent calls it, the session pauses and hands the call
to your code; your code runs it and sends back the result.

That makes custom tools the way to give an agent access to *internal* systems
(service catalog, CI history, paging, ticketing) without putting credentials
or network access into the agent's sandbox.

## How a call works

```mermaid
sequenceDiagram
    participant P as Platform (this repo)
    participant S as Managed Agents session
    P->>S: user.message (the task)
    S-->>P: agent.custom_tool_use {name, input}
    S-->>P: session.status_idle (stop_reason: requires_action)
    Note over P: run the handler with the platform's own credentials
    P->>S: user.custom_tool_result {custom_tool_use_id, content, is_error}
    S-->>P: session.status_running ... agent.message
    S-->>P: session.status_idle (stop_reason: end_turn)
```

The definition goes on the agent (`{"type": "custom", "name", "description",
"input_schema"}`, next to the built-in toolset). The handler lives wherever
the event stream is read, which here is the registry's launcher
(`ManagedAgentsBackend.run` in `registry/backends.py`).

Points that matter in practice:

- **Errors are results, not crashes.** Unknown tool, bad input, or a handler
  exception goes back as `is_error: true` with a message, so the agent can
  correct itself.
- **`requires_action` is not "done".** The loop keeps streaming while the
  session waits on a tool result, and only stops on another idle reason.
- **Descriptions do most of the work.** The model decides when to call a tool
  from its description, so each one says what it does, when to use it (and
  when not), what the inputs mean, and what comes back.

## Try it

### 1. Offline, no key (here or on a work laptop)

```bash
python examples/custom_tools_quickstart.py --dry-run     # one tool, one agent, the event flow

python -m registry tools                                 # the shared catalog: owner, who may use it, usage
python -m registry tools call sre/service_owner_lookup --as eng --input '{"path": "tests/test_billing.py"}'
python -m registry tools call sre/page_oncall --as eng   # refused: SRE only shares it with SRE
python -m registry validate examples/rejected-tool-share.yaml

python -m registry apply
python -m registry run eng/ci-failure-triage --prompt-file examples/ci-failure.log
python -m registry run sre/log-triage --prompt-file examples/sample-incident.log
python -m registry tools                                 # now shows calls per team
```

With no credentials, the fake backend plays the same event sequence as the
real API (`agent.custom_tool_use`, idle with `requires_action`,
`user.custom_tool_result`) and the **real handlers** run, so the tool results
in the output are real; only the agent's prose is canned.

### 2. Real runs (personal Console account)

```bash
cd ~/Documents/PM/agent-registry
git fetch && git checkout <this branch> && source .venv/bin/activate && pip install -e ".[dev]"
ant auth login                                           # or: export ANTHROPIC_API_KEY=...

python examples/custom_tools_quickstart.py               # smallest real example
python -m registry apply                                 # ci-failure-triage and log-triage get a new version
python -m registry run eng/ci-failure-triage --prompt-file examples/ci-failure.log
python -m registry run sre/log-triage --prompt-file examples/sample-incident.log
python -m registry events <run_id>                       # see the custom tool events in the run log
```

Each run should cost a few cents, like the earlier sample runs. The quickstart
creates one environment and one agent per run and leaves them; delete them in
the Console when you're done. `page_oncall` is dry-run unless you set
`REGISTRY_TOOLS_LIVE=1`, and even then it only writes to `.tool-outbox/`.

## The sharing pattern

The question for a platform is not "how do I write a custom tool" but "how
does the team that owns a system publish a tool once, and other teams use it
safely". This sample answers it with a catalog in the repo:

```
tools/
  sre/
    service_owner_lookup.yaml   # definition + sharing rules (shared with everyone)
    service_owner_lookup.py     # def handle(input, ctx) -> dict | str
    page_oncall.yaml            # side effects: shared with sre only, dry-run by default
    page_oncall.py
    data/services.yaml          # stand-in for the real service catalog API
  eng/
    ci_test_history.yaml        # shared with sre
    ci_test_history.py
    data/test-history.csv
```

An agent opts in by reference, the same way it picks built-in tools:

```yaml
# agents/eng/ci-failure-triage.yaml
tools: [bash, read, write, grep]
custom_tools: [eng/ci_test_history, sre/service_owner_lookup]   # eng's own + one owned by SRE
```

| Concern | How it is handled |
|---|---|
| **Ownership** | A tool lives under its owner's folder; the owner reviews changes to it (a `CODEOWNERS` line per folder in a real repo). |
| **Who may use it** | `shared_with: ["*"]`, or a list of teams. Checked when an agent is registered *and* again on every call, so revoking access takes effect for runs already in flight. |
| **Risky tools** | `side_effects: true` tools can't be shared with `"*"` and run in dry-run mode unless the platform sets `REGISTRY_TOOLS_LIVE=1`. Handlers also get the caller's team, agent and run id for audit. |
| **Bad input** | Inputs are checked against the tool's schema before the handler runs; failures go back to the agent as `is_error` results. |
| **Changing a tool** | The definition is copied into each agent that uses it. When SRE edits a tool, the next `registry apply` re-versions every agent that uses it (no edits to those teams' files); sessions already running keep the version they started on. |
| **Naming** | Tool names are global, snake_case, and can't clash with built-in tool names or the reserved `mcp__` / `ant__` prefixes (the API rejects those). |
| **Visibility** | `registry tools` and `GET /tools?team=eng` show what exists, what a team may use, which agents use it, and calls this month per calling team (read from the run log). |

To publish a tool: add `tools/<team>/<name>.yaml` and `<name>.py`, run
`python -m registry tools` (it reports any catalog problems), try it with
`registry tools call`, and open a PR. To use another team's tool: add it to
`custom_tools` in your agent spec and `registry apply`; policy tells you if it
isn't shared with you.

## Custom tool, MCP server, or vault credential?

| Use | When |
|---|---|
| **Custom tool** (this sample) | The tool is only needed by agents on this platform, and it is a thin call into an internal system. The platform holds the credentials; nothing new to host. |
| **MCP server** (`mcp_servers` in a spec) | The same tools should work outside this platform too (Claude Code, other agents, other runtimes), or the owning team wants to run and deploy the tool as its own service. Managed Agents calls it directly; credentials go in a vault. |
| **Vault credential** + the built-in toolset | The agent only needs to call an HTTP API from its sandbox with a secret. The secret is substituted at egress, so the sandbox holds a placeholder. |

A reasonable path is to start a tool as a catalog entry here, and promote it
to an MCP server once a second consumer outside the platform wants it.

## Limits of this sample

- Handlers run inside the registry process. That is fine for a demo and for
  a small trusted catalog; in production, run each owner's handlers as their
  own service (or MCP server) so one team's code can't affect another's.
- While a handler runs, the session waits. Keep handlers fast, and return
  only the fields the agent needs.
- The schema check is a small subset of JSON Schema (type, required,
  properties, enum, additionalProperties, array items).
