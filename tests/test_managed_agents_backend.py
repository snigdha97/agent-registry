"""Runs the real ManagedAgentsBackend through the real Anthropic SDK, with the
HTTP layer replaced by a scripted fake server. This checks the exact
requests the platform sends to Managed Agents without an API key or spend.
"""

import json

import anthropic
import httpx2
import pytest

from registry.backends import ManagedAgentsBackend
from registry.service import Platform
from registry.store import Store


class FakeManagedAgentsServer:
    def __init__(self):
        self.requests: list[tuple[str, str, dict | None]] = []
        self.agent_version = 0

    def sse(self, events: list[dict]) -> httpx2.Response:
        body = "".join(f"event: message\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.requests.append((request.method, path, body))
        assert request.headers["anthropic-beta"] == "managed-agents-2026-04-01"

        if path == "/v1/environments":
            return httpx2.Response(200, json={"id": "env_1", "type": "environment", "name": body["name"]})
        if path == "/v1/agents":
            self.agent_version = 1
            return httpx2.Response(200, json={"id": "agent_1", "type": "agent", "version": 1, **body})
        if path == "/v1/agents/agent_1":
            self.agent_version += 1
            return httpx2.Response(200, json={"id": "agent_1", "type": "agent", "version": self.agent_version})
        if path == "/v1/sessions":
            return httpx2.Response(200, json={"id": "sesn_1", "type": "session", "status": "idle"})
        if path == "/v1/sessions/sesn_1/events/stream":
            return self.sse([
                {"id": "sevt_1", "type": "session.status_running"},
                {"id": "sevt_2", "type": "agent.tool_use", "name": "bash", "input": {"command": "rm -rf /"},
                 "evaluated_permission": "ask"},
                {"id": "sevt_3", "type": "session.status_idle", "stop_reason": {"type": "requires_action",
                                                                               "event_ids": ["sevt_2"]}},
                {"id": "sevt_4", "type": "agent.message", "content": [{"type": "text", "text": "Done."}]},
                {"id": "sevt_5", "type": "session.status_idle", "stop_reason": {"type": "end_turn"}},
            ])
        if path == "/v1/sessions/sesn_1/events" and request.method == "POST":
            return httpx2.Response(200, json={"data": []})
        if path == "/v1/sessions/sesn_1/events":
            return httpx2.Response(200, json={"data": [
                {"id": "sevt_1", "type": "session.status_running"},
                {"id": "sevt_0", "type": "user.message", "content": [{"type": "text", "text": "hi"}]},
            ], "has_more": False})
        if path == "/v1/sessions/sesn_1":
            return httpx2.Response(200, json={"id": "sesn_1", "type": "session", "status": "idle",
                                              "usage": {"list_cost": {"amount": "17", "currency": "USD"}}})
        return httpx2.Response(404, json={"type": "error", "error": {"type": "not_found_error", "message": path}})


@pytest.fixture
def server():
    return FakeManagedAgentsServer()


@pytest.fixture
def real_platform(policy, tmp_path, server):
    client = anthropic.Anthropic(
        api_key="test", base_url="http://managed-agents.test", max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(server)),
    )
    return Platform(policy, Store(str(tmp_path / "t.db")), ManagedAgentsBackend(client))


def test_register_sends_agent_payload(real_platform, server, sample_spec):
    result = real_platform.register(sample_spec)
    assert (result.remote_id, result.version) == ("agent_1", 1)
    method, path, body = server.requests[-1]
    assert (method, path) == ("POST", "/v1/agents")
    assert body["model"] == {"id": "claude-sonnet-5-5", "effort": "medium"}
    assert body["tools"][0]["type"] == "agent_toolset_20260401"

    changed = sample_spec.model_copy(update={"description": "v2"})
    assert real_platform.register(changed).version == 2
    assert server.requests[-1][1] == "/v1/agents/agent_1"


def test_run_sends_budget_denies_asks_and_records_cost(real_platform, server, sample_spec):
    real_platform.register(sample_spec)
    run = real_platform.launch("data", "metrics-summary", "ERROR boom")

    sessions_create = next(b for m, p, b in server.requests if p == "/v1/sessions")
    assert sessions_create["agent"] == {"type": "agent", "id": "agent_1", "version": 1}
    assert sessions_create["environment_id"] == "env_1"
    assert sessions_create["budget"] == {"type": "limit", "max_list_cost": {"amount": "50", "currency": "USD"}}

    sent = [b["events"][0] for m, p, b in server.requests if p == "/v1/sessions/sesn_1/events" and m == "POST"]
    assert sent[0]["type"] == "user.define_outcome"  # this agent has a rubric
    assert sent[1] == {
        "type": "user.tool_confirmation", "tool_use_id": "sevt_2", "result": "deny",
        "deny_message": "This platform runs agents unattended; this call needs human approval.",
    }

    assert run["status"] == "completed"
    assert run["cost_cents"] == 17
    assert run["output"] == "Done."
    ids = [e["id"] for e in real_platform.store.list_events(run["id"])]
    assert ids == ["sevt_1", "sevt_2", "sevt_3", "sevt_4", "sevt_5", "sevt_0"]  # backfill added, no dupes
