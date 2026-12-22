"""Backends that talk to Claude Managed Agents.

`ManagedAgentsBackend` uses the real API via the Anthropic Python SDK.
`FakeBackend` mimics the same calls and event stream in memory, so the whole
platform (policy, budgets, run log, API) can be demoed and tested with no
API key and no spend.
"""

from __future__ import annotations

import itertools
import json
import time
import uuid
from typing import Callable, Protocol

from .spec import Outcome

EventSink = Callable[[dict], None]
# Runs one custom tool call: (tool name, input) -> (result text, is_error).
# registry.tools.ToolExecutor is the platform's implementation.
ToolRunner = Callable[[str, dict], tuple[str, bool]]


class Backend(Protocol):
    name: str

    def ensure_environment(self, name: str, networking: dict) -> str: ...
    def create_agent(self, payload: dict) -> tuple[str, int]: ...
    def update_agent(self, agent_id: str, payload: dict) -> tuple[str, int]: ...
    def start_session(self, agent_id: str, version: int, environment_id: str, budget_cents: int,
                      title: str, metadata: dict[str, str]) -> str: ...
    def run(self, session_id: str, prompt: str, on_event: EventSink, max_seconds: int,
            tools: ToolRunner | None = None, outcome: Outcome | None = None) -> str: ...
    def list_events(self, session_id: str) -> list[dict]: ...
    def session_cost(self, session_id: str) -> tuple[int, dict]: ...


def _budget(cents: int) -> dict:
    # Managed Agents takes the cap in minor units (cents) as an integer string.
    return {"type": "limit", "max_list_cost": {"amount": str(cents), "currency": "USD"}}


def _first_event(prompt: str, outcome: Outcome | None) -> dict:
    """What starts the agent: a plain message, or the same task plus a rubric
    for Managed Agents' built-in grader."""
    if outcome is None:
        return {"type": "user.message", "content": [{"type": "text", "text": prompt}]}
    return {
        "type": "user.define_outcome",
        "description": prompt,
        "rubric": {"type": "text", "content": outcome.rubric},
        "max_iterations": outcome.max_iterations,
    }


class ManagedAgentsBackend:
    """Real backend. Credentials come from the environment (ANTHROPIC_API_KEY
    or an `ant auth login` profile), never from code or config files."""

    name = "managed-agents"
    # Where a run's cost comes from: Managed Agents reports usage.list_cost on
    # the session, and enforces the session budget itself.
    cost_source = "reported by Managed Agents"

    def __init__(self, client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self.client = client

    def ensure_environment(self, name: str, networking: dict) -> str:
        env = self.client.beta.environments.create(
            name=name, config={"type": "cloud", "networking": networking}
        )
        return env.id

    def create_agent(self, payload: dict) -> tuple[str, int]:
        agent = self.client.beta.agents.create(**payload)
        return agent.id, agent.version

    def update_agent(self, agent_id: str, payload: dict) -> tuple[str, int]:
        # Update in place: Managed Agents bumps the version only if something
        # changed, and running sessions stay pinned to the version they began on.
        agent = self.client.beta.agents.update(agent_id, **payload)
        return agent.id, agent.version

    def start_session(self, agent_id, version, environment_id, budget_cents, title, metadata) -> str:
        session = self.client.beta.sessions.create(
            agent={"type": "agent", "id": agent_id, "version": version},
            environment_id=environment_id,
            title=title,
            metadata=metadata,
            budget=_budget(budget_cents),
        )
        return session.id

    def run(self, session_id: str, prompt: str, on_event: EventSink, max_seconds: int,
            tools: ToolRunner | None = None, outcome: Outcome | None = None) -> str:
        sessions = self.client.beta.sessions
        deadline = time.monotonic() + max_seconds
        interrupted = False

        # Stream first, then send, so no early events are missed.
        with sessions.events.stream(session_id=session_id) as stream:
            sessions.events.send(
                session_id=session_id,
                events=[_first_event(prompt, outcome)],
            )
            for event in stream:
                data = event.model_dump(mode="json", exclude_none=True)
                on_event(data)
                etype = data.get("type")

                if etype in ("agent.tool_use", "agent.mcp_tool_use") and data.get("evaluated_permission") == "ask":
                    # Runs are unattended, so calls that need a human are denied.
                    sessions.events.send(
                        session_id=session_id,
                        events=[{
                            "type": "user.tool_confirmation",
                            "tool_use_id": data["id"],
                            "result": "deny",
                            "deny_message": "This platform runs agents unattended; this call needs human approval.",
                        }],
                    )
                elif etype == "agent.custom_tool_use" and data.get("evaluated_permission") == "deny":
                    # Managed Agents' permission check refused the call. The
                    # agent already got an error result; we must not run it.
                    pass
                elif etype == "agent.custom_tool_use" and data.get("evaluated_permission") == "ask":
                    # Held for a person. Runs are unattended, so deny it.
                    sessions.events.send(
                        session_id=session_id,
                        events=[{
                            "type": "user.tool_confirmation",
                            "tool_use_id": data["id"],
                            "result": "deny",
                            "deny_message": "This platform runs agents unattended; this call needs human approval.",
                        }],
                    )
                elif etype == "agent.custom_tool_use":
                    # Allowed. The session is idle until we answer. The handler
                    # runs here, in the platform process, with the platform's
                    # own credentials; the agent's sandbox never sees them.
                    if tools is None:
                        output, is_error = "Error: this agent has no custom tools enabled.", True
                    else:
                        output, is_error = tools(data.get("name", ""), data.get("input") or {})
                    sessions.events.send(
                        session_id=session_id,
                        events=[{
                            "type": "user.custom_tool_result",
                            "custom_tool_use_id": data["id"],
                            "content": [{"type": "text", "text": output}],
                            "is_error": is_error,
                        }],
                    )
                elif etype == "session.status_idle":
                    reason = (data.get("stop_reason") or {}).get("type", "end_turn")
                    if reason != "requires_action":
                        return "interrupted" if interrupted else reason
                elif etype == "session.status_terminated":
                    return "terminated"

                if not interrupted and time.monotonic() > deadline:
                    sessions.events.send(session_id=session_id, events=[{"type": "user.interrupt"}])
                    interrupted = True
        return "stream_closed"

    def list_events(self, session_id: str) -> list[dict]:
        return [
            e.model_dump(mode="json", exclude_none=True)
            for e in self.client.beta.sessions.events.list(session_id=session_id)
        ]

    def session_cost(self, session_id: str) -> tuple[int, dict]:
        session = self.client.beta.sessions.retrieve(session_id=session_id)
        usage = session.usage.model_dump(mode="json", exclude_none=True) if session.usage else {}
        amount = (usage.get("list_cost") or {}).get("amount", "0")
        return int(amount), usage


class FakeBackend:
    """In-memory stand-in with the same event shapes as Managed Agents.

    Each sample agent gets a rule-based answer from registry.fake_replies,
    so demos show an input-specific result offline. Every run costs FAKE_RUN_COST_CENTS
    unless the session cap is lower, in which case it stops with
    `budget_reached` like the real platform does.
    """

    name = "fake"
    cost_source = "fixed fake cost"
    FAKE_RUN_COST_CENTS = 23

    def __init__(self):
        self._ids = itertools.count(1)
        self.agents: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.environments: dict[str, dict] = {}

    def _id(self, prefix: str) -> str:
        return f"{prefix}_fake{next(self._ids):04d}"

    def ensure_environment(self, name: str, networking: dict) -> str:
        env_id = self._id("env")
        self.environments[env_id] = {"name": name, "networking": networking}
        return env_id

    def create_agent(self, payload: dict) -> tuple[str, int]:
        agent_id = self._id("agent")
        self.agents[agent_id] = {"payload": payload, "version": 1}
        return agent_id, 1

    def update_agent(self, agent_id: str, payload: dict) -> tuple[str, int]:
        agent = self.agents[agent_id]
        if agent["payload"] != payload:
            agent["payload"] = payload
            agent["version"] += 1
        return agent_id, agent["version"]

    def start_session(self, agent_id, version, environment_id, budget_cents, title, metadata) -> str:
        # No existence check: the fake is in-memory, so agents registered by an
        # earlier CLI process are not here. The real API does check.
        session_id = self._id("sesn")
        self.sessions[session_id] = {
            "agent_id": agent_id, "version": version, "environment_id": environment_id,
            "budget": _budget(budget_cents), "title": title, "metadata": metadata,
            "events": [], "cost": 0,
        }
        return session_id

    def run(self, session_id: str, prompt: str, on_event: EventSink, max_seconds: int,
            tools: ToolRunner | None = None, outcome: Outcome | None = None) -> str:
        s = self.sessions[session_id]
        cap = int(s["budget"]["max_list_cost"]["amount"])
        cost = min(self.FAKE_RUN_COST_CENTS, cap)
        stop = "budget_reached" if cap < self.FAKE_RUN_COST_CENTS else "end_turn"

        from .fake_replies import fake_reply, fake_tool_calls

        agent_name = s["metadata"].get("agent")

        def ev(etype: str, **fields) -> dict:
            e = {"id": f"sevt_{uuid.uuid4().hex[:12]}", "type": etype,
                 "processed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **fields}
            s["events"].append(e)
            on_event(e)
            return e

        first = _first_event(prompt[:200], outcome)
        ev(first.pop("type"), **first)
        ev("session.status_running")
        ev("span.model_request_start")
        tool = ev("agent.tool_use", name="bash", input={"command": "wc -l input.txt"},
                  evaluated_permission="allow")
        ev("agent.tool_result", tool_use_id=tool["id"],
           content=[{"type": "text", "text": f"{len(prompt.splitlines())} input.txt"}])
        ev("span.model_request_end", is_error=False,
           model_usage={"input_tokens": 1800, "output_tokens": 240,
                        "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0})

        # Custom tools: the same round trip as the real API. The agent asks,
        # the session goes idle with requires_action, the platform runs the
        # real handler and answers, and the session resumes.
        tool_notes, tool_outputs = [], []
        if tools is not None and stop == "end_turn":
            for name, tool_input in fake_tool_calls(prompt, getattr(tools, "specs", {})):
                use = ev("agent.custom_tool_use", name=name, input=tool_input, evaluated_permission="allow")
                ev("session.status_idle", stop_reason={"type": "requires_action", "event_ids": [use["id"]]})
                output, is_error = tools(name, tool_input)
                if not is_error:
                    tool_outputs.append(output)
                ev("user.custom_tool_result", custom_tool_use_id=use["id"], is_error=is_error,
                   content=[{"type": "text", "text": output}])
                ev("session.status_running")
                tool_notes.append(f"- {name}({json.dumps(tool_input)}) -> "
                                  + ("ERROR " if is_error else "") + " ".join(output.split())[:300])
        reply = fake_reply(agent_name, prompt, tool_outputs)
        if tool_notes:
            body, _, footer = reply.rpartition("\n")
            reply = (body + "\nCustom tool calls (real handlers, run by the platform):\n"
                     + "\n".join(tool_notes) + "\n" + footer)

        if stop == "end_turn":
            ev("agent.message", content=[{"type": "text", "text": reply}])
            if outcome is not None:
                # The real grader is a model. This one passes everything.
                start = ev("span.outcome_evaluation_start", iteration=0)
                ev("span.outcome_evaluation_end", outcome_evaluation_start_id=start["id"], iteration=0,
                   result="satisfied", explanation="[fake grader] Always passes; nothing was graded.")
        s["cost"] = cost
        ev("session.usage", list_cost={"amount": str(cost), "currency": "USD"})
        ev("session.status_idle", stop_reason={"type": stop})
        return stop

    def list_events(self, session_id: str) -> list[dict]:
        return list(self.sessions[session_id]["events"])

    def session_cost(self, session_id: str) -> tuple[int, dict]:
        cost = self.sessions[session_id]["cost"]
        return cost, {"input_tokens": 1800, "output_tokens": 240,
                      "list_cost": {"amount": str(cost), "currency": "USD"}}
