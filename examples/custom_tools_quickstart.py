"""The smallest end-to-end custom tool example on Claude Managed Agents.

One agent, one custom tool (`service_owner_lookup`), one session. When the
agent calls the tool, the session emits `agent.custom_tool_use` and goes idle
with stop_reason `requires_action`; this script runs the Python function
below and answers with `user.custom_tool_result`; the session resumes.

    python examples/custom_tools_quickstart.py --dry-run   # no API calls, no key needed
    ant auth login                                         # or: export ANTHROPIC_API_KEY=...
    python examples/custom_tools_quickstart.py             # real run, a few cents

The real run creates one environment and one agent each time (printed at the
end) and leaves them in place; delete them from the Console when done.
The platform version of this, where tools are shared across teams, is
registry/tools.py and the tools/ folder.
"""

from __future__ import annotations

import argparse
import json

MODEL = "claude-sonnet-5-5"

# --- 1. The tool: a schema the agent sees, and a function only you run ------

SERVICE_OWNER_TOOL = {
    "type": "custom",
    "name": "service_owner_lookup",
    "description": (
        "Look up which team owns a service and who is on call for it. Use it whenever "
        "you need to name an owner, a Slack channel or an on-call person; never guess "
        "them. `service` is the service name as it appears in logs. Returns the owning "
        "team, Slack channel and on-call, or found=false with the known service names."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"service": {"type": "string", "description": "Service name, e.g. payments-gw"}},
        "required": ["service"],
        "additionalProperties": False,
    },
}

# Stand-in for an internal API the agent's sandbox can't (and shouldn't) reach.
SERVICES = {
    "payments-gw": {"team": "payments", "slack": "#payments-oncall", "oncall": "dana.k"},
    "checkout-api": {"team": "checkout", "slack": "#checkout", "oncall": "lee.m"},
}


def service_owner_lookup(service: str) -> dict:
    owner = SERVICES.get(service)
    return {"found": True, "service": service, **owner} if owner else {"found": False, "known": sorted(SERVICES)}


def run_custom_tool(name: str, tool_input: dict) -> tuple[str, bool]:
    """Dispatch one call. Errors go back to the agent as is_error results."""
    try:
        if name == "service_owner_lookup":
            return json.dumps(service_owner_lookup(**tool_input)), False
        return f"Unknown tool {name}", True
    except Exception as exc:  # bad input from the model, a failing API, ...
        return f"Error: {exc}", True


PROMPT = (
    "These log lines came from production a minute ago. Who should be told, and where?\n"
    "ERROR payments-gw   provider call timed out after 500ms provider=stripe\n"
    "ERROR checkout-api  POST /orders 502 upstream=payments-gw"
)

AGENT = {
    "name": "custom-tool-quickstart",
    "model": MODEL,
    "system": "You help on-call engineers. Use your tools to find owners; answer in three lines or fewer.",
    "tools": [SERVICE_OWNER_TOOL],  # no built-in toolset: this agent only has the custom tool
}


# --- 2. Dry run: same event flow, no API -------------------------------------

def dry_run() -> None:
    print("Agent payload (client.beta.agents.create):")
    print(json.dumps(AGENT, indent=2))
    print("\nSimulated session events:")
    call = {"id": "sevt_demo1", "type": "agent.custom_tool_use", "name": "service_owner_lookup",
            "input": {"service": "payments-gw"}}
    print(f"  <- {call['type']} {call['name']}({json.dumps(call['input'])})")
    print("  <- session.status_idle stop_reason=requires_action")
    output, is_error = run_custom_tool(call["name"], call["input"])
    print(f"  -> user.custom_tool_result custom_tool_use_id={call['id']} is_error={is_error}")
    print(f"     {output}")
    print("  <- session.status_running ... agent.message ... session.status_idle stop_reason=end_turn")


# --- 3. Real run --------------------------------------------------------------

def real_run() -> None:
    import anthropic

    client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or the `ant auth login` profile
    env = client.beta.environments.create(
        name="custom-tool-quickstart", config={"type": "cloud", "networking": {"type": "limited"}})
    agent = client.beta.agents.create(**AGENT)
    session = client.beta.sessions.create(
        agent={"type": "agent", "id": agent.id, "version": agent.version},
        environment_id=env.id,
        title="custom tool quickstart",
    )
    print(f"session {session.id}\n")

    sessions = client.beta.sessions
    with sessions.events.stream(session_id=session.id) as stream:  # open the stream first...
        sessions.events.send(  # ...then send, so no event is missed
            session_id=session.id,
            events=[{"type": "user.message", "content": [{"type": "text", "text": PROMPT}]}],
        )
        for event in stream:
            if event.type == "agent.custom_tool_use":
                output, is_error = run_custom_tool(event.name, event.input)
                print(f"[tool] {event.name}({json.dumps(event.input)}) -> {output}")
                sessions.events.send(
                    session_id=session.id,
                    events=[{
                        "type": "user.custom_tool_result",
                        "custom_tool_use_id": event.id,
                        "content": [{"type": "text", "text": output}],
                        "is_error": is_error,
                    }],
                )
            elif event.type == "agent.message":
                print("".join(b.text for b in event.content if b.type == "text"))
            elif event.type == "session.status_idle" and event.stop_reason.type != "requires_action":
                break  # requires_action means "waiting on you": keep going
            elif event.type == "session.status_terminated":
                break

    done = sessions.retrieve(session_id=session.id)
    print(f"\nusage: {done.usage}")
    print(f"created environment {env.id} and agent {agent.id}; delete them in the Console when done")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="show the payload and event flow without calling the API")
    args = parser.parse_args()
    dry_run() if args.dry_run else real_run()
