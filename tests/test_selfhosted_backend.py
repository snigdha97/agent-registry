"""Self-hosted backend: our own loop and sandbox, driven through the real
Anthropic SDK against a scripted Messages API. Tools really run."""

import json

import anthropic
import httpx2
import pytest

from registry.compare import run_one, to_markdown
from registry.backends import ManagedAgentsBackend
from registry.selfhosted import SelfHostedBackend, cost_cents
from registry.service import Platform
from registry.spec import AgentSpec
from registry.store import Store

from .conftest import ROOT
from .test_managed_agents_backend import FakeManagedAgentsServer

USAGE = {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 0,
         "cache_creation_input_tokens": 0}


class ScriptedMessagesAPI:
    """Replies to POST /v1/messages with one scripted assistant turn per call."""

    def __init__(self, turns: list[tuple[list[dict], str]]):
        self.turns = list(turns)
        self.requests: list[dict] = []
        self.headers: list[dict] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/messages"
        self.requests.append(json.loads(request.content))
        self.headers.append(dict(request.headers))
        content, stop = self.turns.pop(0)
        return httpx2.Response(200, json={
            "id": f"msg_{len(self.requests)}", "type": "message", "role": "assistant",
            "model": self.requests[-1]["model"], "content": content, "stop_reason": stop, "usage": USAGE,
        })


def tool_use(i: int, name: str, inp: dict) -> dict:
    return {"type": "tool_use", "id": f"toolu_{i}", "name": name, "input": inp}


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def make_backend(api, tmp_path) -> SelfHostedBackend:
    client = anthropic.Anthropic(api_key="test", base_url="http://api.test", max_retries=0,
                                 http_client=httpx2.Client(transport=httpx2.MockTransport(api)))
    return SelfHostedBackend(client, root=tmp_path / "selfhosted", sandbox_mode="local")


LOG = "10:00 INFO ok\n10:01 ERROR db timeout\n10:02 ERROR db timeout\n"


def triage_script():
    return ScriptedMessagesAPI([
        ([tool_use(1, "write", {"path": "incident.log", "content": LOG})], "tool_use"),
        ([tool_use(2, "bash", {"command": "grep -c ERROR incident.log; echo key=$ANTHROPIC_API_KEY"})], "tool_use"),
        ([tool_use(3, "bash", {"command": "curl https://example.com"}),
          tool_use(4, "read", {"path": "../../agents.json"})], "tool_use"),
        ([text("Impact: db timeouts. 2 errors.")], "end_turn"),
    ])


def test_selfhosted_run_end_to_end(policy, tmp_path, sample_spec, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-should-not-leak")
    api = triage_script()
    backend = make_backend(api, tmp_path)
    platform = Platform(policy, Store(str(tmp_path / "t.db")), backend)
    platform.register(sample_spec)
    run = platform.launch("sre", "log-triage", LOG)

    assert run["status"] == "completed"
    assert run["output"] == "Impact: db timeouts. 2 errors."

    first = api.requests[0]
    assert first["model"] == "claude-opus-5-5"
    assert first["system"] == sample_spec.system
    # Built-in tools, then the agent's shared custom tools as plain client tools.
    assert [t["name"] for t in first["tools"]] == ["bash", "read", "write", "grep",
                                                   "service_owner_lookup", "page_oncall"]
    assert first["output_config"] == {"effort": "medium"}
    assert first["cache_control"] == {"type": "ephemeral"}
    assert first["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in api.headers[0]["anthropic-beta"]

    # The bash tool really ran in the sandbox, without the host's API key.
    grep_result = api.requests[2]["messages"][-1]["content"][0]
    assert grep_result["content"].startswith("2\nkey=\n")
    # curl is denied by our permission rule; reading outside the sandbox fails.
    denied, escaped = api.requests[3]["messages"][-1]["content"]
    assert denied["is_error"] and "denied" in denied["content"]
    assert escaped["is_error"] and "outside the sandbox" in escaped["content"]

    events = [e["payload"] for e in platform.store.list_events(run["id"])]
    uses = [e for e in events if e["type"] == "agent.tool_use"]
    assert [u["evaluated_permission"] for u in uses] == ["allow", "allow", "deny", "allow"]
    assert events[-1] == {**events[-1], "type": "session.status_idle", "stop_reason": {"type": "end_turn"}}

    # 4 requests x (1000 in x $4 + 100 out x $20) / 1M = $0.024 -> 2 cents
    assert run["cost_cents"] == 2


def test_selfhosted_budget_gate(policy, tmp_path, sample_spec):
    api = ScriptedMessagesAPI([([tool_use(i, "bash", {"command": "true"})], "tool_use") for i in range(10)])
    backend = make_backend(api, tmp_path)
    platform = Platform(policy, Store(str(tmp_path / "t.db")), backend)
    spec = AgentSpec.model_validate({**sample_spec.model_dump(), "run_budget_usd": "0.01"})
    platform.register(spec)
    run = platform.launch("sre", "log-triage", "x")
    # Each request costs 0.6c, so the gate stops it after the 2nd request.
    assert run["status"] == "budget_reached"
    assert len(api.requests) == 2


def test_selfhosted_rejects_mcp(tmp_path, sample_spec, policy):
    backend = make_backend(ScriptedMessagesAPI([]), tmp_path)
    platform = Platform(policy, Store(str(tmp_path / "t.db")), backend)
    spec = AgentSpec.model_validate({**sample_spec.model_dump(), "mcp_servers": [
        {"name": "linear", "url": "https://mcp.linear.app/mcp"}]})
    with pytest.raises(ValueError, match="MCP"):
        platform.register(spec)


def test_agent_versions_persist_across_processes(tmp_path, sample_spec, policy):
    b1 = make_backend(ScriptedMessagesAPI([]), tmp_path)
    p1 = Platform(policy, Store(str(tmp_path / "t.db")), b1)
    p1.register(sample_spec)
    b2 = make_backend(ScriptedMessagesAPI([]), tmp_path)
    p2 = Platform(policy, Store(str(tmp_path / "t.db")), b2)
    changed = sample_spec.model_copy(update={"description": "v2"})
    assert p2.register(changed).version == 2


def test_cost_uses_served_model_prices():
    assert cost_cents("claude-sonnet-5-5", {"input_tokens": 1_000_000}) == 200
    assert cost_cents("claude-opus-5-5", {"cache_read_input_tokens": 1_000_000}) == 20


def test_same_agents_on_both_backends(policy, tmp_path):
    """Both sample agents through both runtimes, as `registry compare --all` does."""
    ma = FakeManagedAgentsServer()
    ma_client = anthropic.Anthropic(api_key="t", base_url="http://ma.test", max_retries=0,
                                    http_client=httpx2.Client(transport=httpx2.MockTransport(ma)))
    results = []
    for key, sample in [("sre/log-triage", "sample-incident.log"), ("growth/weekly-metrics", "weekly-metrics.csv")]:
        team, _, name = key.partition("/")
        spec = AgentSpec.from_file(ROOT / f"agents/{team}/{name}.yaml")
        prompt = (ROOT / "examples" / sample).read_text()
        results.append(run_one(policy, ManagedAgentsBackend(ma_client), str(tmp_path / "ma.db"), spec, prompt))
        api = ScriptedMessagesAPI([
            ([tool_use(1, "write", {"path": "input.txt", "content": prompt})], "tool_use"),
            ([tool_use(2, "bash", {"command": "wc -l < input.txt"})], "tool_use"),
            ([text("summary")], "end_turn"),
        ])
        results.append(run_one(policy, make_backend(api, tmp_path), str(tmp_path / "sh.db"), spec, prompt))
        assert api.requests[0]["model"] == spec.model

    assert [(r.agent, r.backend, r.status) for r in results] == [
        ("sre/log-triage", "managed-agents", "completed"),
        ("sre/log-triage", "self-hosted", "completed"),
        ("growth/weekly-metrics", "managed-agents", "completed"),
        ("growth/weekly-metrics", "self-hosted", "completed"),
    ]
    sh = results[1]
    assert (sh.model_requests, sh.tool_calls, sh.output) == (3, 2, "summary")
    assert "| sre/log-triage | self-hosted | completed |" in to_markdown(results)
