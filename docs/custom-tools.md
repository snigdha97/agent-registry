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

## Try it: one agent, one tool

Everything is in one file, [examples/custom_tools_quickstart.py](../examples/custom_tools_quickstart.py).
Read it top to bottom; it has three parts:

1. **The tool.** `SERVICE_OWNER_TOOL` is what the agent sees: a name, a
   description, and an input schema. `service_owner_lookup()` is the code
   only you run.
2. **The agent.** `AGENT` puts the tool in the agent's `tools` list.
3. **The loop.** `real_run()` opens the session's event stream, sends the
   task, and for each `agent.custom_tool_use` event runs the function and
   sends a `user.custom_tool_result`. It stops when the session goes idle for
   any reason other than `requires_action`.

```bash
python examples/custom_tools_quickstart.py --dry-run   # no key: prints the payload and the event flow
ant auth login                                         # or: export ANTHROPIC_API_KEY=...
python examples/custom_tools_quickstart.py             # real run, a few cents
```

The real run creates one environment and one agent each time and leaves
them; delete them in the Console when you're done.
