# Shared tools

A **custom tool** is one the agent can call but *our* code runs. The agent only sees a name, a description and an input format. When it calls the tool, the session pauses, our platform runs the code, and the answer goes back.

That lets an agent use internal systems without credentials ever entering its sandbox.

## One call, step by step

```mermaid
sequenceDiagram
    participant S as Managed Agents session (experiment-readout)
    participant P as Our platform
    S->>P: agent.custom_tool_use: metric_lookup {"metric": "cancellation_rate"}
    Note over S: session waits (requires_action)
    Note over P: shared with Product? input valid? run the code
    P->>S: user.custom_tool_result: better = lower, owner = Retention
    Note over S: agent carries on
```

The code for this is in `ManagedAgentsBackend.run` (`registry/backends.py`) and `ToolExecutor` (`registry/tools.py`).

## The tool in this repo

| File | What it is |
|---|---|
| `tools/data/metric_lookup.yaml` | What the agent sees, who owns it, and who may use it (`shared_with: [product]`) |
| `tools/data/metric_lookup.py` | The code: `handle(input, ctx)` returns the answer |

An agent opts in with one line in its file:

```yaml
custom_tools: [data/metric_lookup]
```

## What keeps sharing safe

- **The owner decides who may use it.** `shared_with` lists teams, or `"*"` for everyone. It is checked when an agent is registered and again on every call, so access can be taken away at any time.
- **Managed Agents checks each call too.** Tools are sent with the `auto` permission policy, so it marks each call allow, deny or ask. We only run "allow". "Ask" is denied, because nobody is watching these runs.
- **Bad input never reaches the code.** It is checked against the tool's input format first.
- **Errors go back to the agent as answers**, so it can correct itself instead of the run crashing.
- **Changing the tool updates every agent that uses it** the next time you run `registry apply`.

## Add another tool

1. Add `tools/<team>/<name>.yaml` and `tools/<team>/<name>.py`. The description matters most: it is how the agent decides when to call the tool.
2. Run `python -m registry tools`, which reports any problems.
3. Try it with `python -m registry tools call <team>/<name> --as <team>`.
4. List it under `custom_tools` in an agent's file.

If the same tool is also needed outside this platform, an MCP server is usually the better home for it.
