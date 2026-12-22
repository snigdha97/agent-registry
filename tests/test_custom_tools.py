"""Shared custom tools: catalog rules, sharing between teams, and the
agent.custom_tool_use -> user.custom_tool_result round trip on each backend."""

import json
from pathlib import Path

import anthropic
import httpx2
import pytest

from registry import policy as policy_rules
from registry.backends import ManagedAgentsBackend
from registry.service import Platform
from registry.spec import AgentSpec
from registry.store import Store
from registry.tools import ToolCatalog, ToolExecutor, check_input

from .conftest import ROOT
from .test_managed_agents_backend import FakeManagedAgentsServer


@pytest.fixture
def catalog() -> ToolCatalog:
    return ToolCatalog.from_dir(ROOT / "tools")


def spec(**overrides) -> AgentSpec:
    base = dict(name="helper", team="product", model="claude-sonnet-5-5", system="Help.", tools=["bash"])
    return AgentSpec.model_validate({**base, **overrides})


# -- catalog and policy -------------------------------------------------------

def test_shipped_catalog_is_valid(catalog, policy):
    assert set(catalog.specs) == {"data/metric_lookup"}
    assert catalog.validate(set(policy.teams)) == []


def test_payload_includes_shared_tool_definitions(catalog):
    payload = policy_rules.to_agent_payload(spec(custom_tools=["data/metric_lookup"]), catalog)
    custom = [t for t in payload["tools"] if t["type"] == "custom"]
    assert custom == [catalog.get("data/metric_lookup").to_payload()]
    assert set(custom[0]) == {"type", "name", "description", "input_schema", "permission_policy"}
    # Managed Agents checks every call itself before it reaches our handler.
    assert custom[0]["permission_policy"] == {"type": "auto"}


def write_tool(root: Path, owner: str, name: str, **fields) -> None:
    (root / owner).mkdir(parents=True, exist_ok=True)
    body = {"name": name, "owner": owner, "description": "x" * 50,
            "input_schema": {"type": "object", "properties": {}}, **fields}
    (root / owner / f"{name}.yaml").write_text(json.dumps(body))
    (root / owner / f"{name}.py").write_text("def handle(input, ctx):\n    return {'ok': True, **input}\n")


def test_policy_enforces_sharing(tmp_path, policy):
    write_tool(tmp_path, "data", "private_tool")
    write_tool(tmp_path, "data", "public_tool", shared_with=["*"])
    catalog = ToolCatalog.from_dir(tmp_path)
    assert policy_rules.validate(spec(custom_tools=["data/public_tool"]), policy, catalog) == []
    assert policy_rules.validate(spec(custom_tools=["data/private_tool", "data/missing"]), policy, catalog) == [
        "custom tool 'data/private_tool' is owned by 'data' and not shared with team 'product'",
        "custom tool 'data/missing' is not in the shared catalog (tools/<owner>/<name>.yaml)",
    ]


def test_catalog_rules(tmp_path, policy):
    write_tool(tmp_path, "data", "bash")                                        # clashes with built-in
    write_tool(tmp_path, "data", "mcp__thing")                                  # reserved prefix
    write_tool(tmp_path, "product", "short", description="too short")
    write_tool(tmp_path, "product", "to_unknown", shared_with=["marketing"])
    (tmp_path / "product" / "wrong_place.yaml").write_text(
        json.dumps({"name": "elsewhere", "owner": "product", "description": "x" * 50, "input_schema": {"type": "object"}}))
    errors = "\n".join(ToolCatalog.from_dir(tmp_path).validate(set(policy.teams)))
    assert "data/bash: name clashes" in errors
    assert "data/mcp__thing: name clashes" in errors
    assert "product/short: description is too short" in errors
    assert "product/to_unknown: shared_with names unknown team 'marketing'" in errors
    assert "wrong_place.yaml: must live at tools/product/elsewhere.yaml" in errors


def test_changing_a_shared_tool_reversions_agents_that_use_it(tmp_path, policy):
    write_tool(tmp_path, "data", "lookup_thing", shared_with=["*"])
    from registry.backends import FakeBackend

    platform = Platform(policy, Store(str(tmp_path / "t.db")), FakeBackend(), ToolCatalog.from_dir(tmp_path))
    s = spec(custom_tools=["data/lookup_thing"])
    assert platform.register(s).version == 1
    assert platform.register(s).action == "unchanged"
    write_tool(tmp_path, "data", "lookup_thing", shared_with=["*"], description="y" * 60)  # Data edits its tool
    platform.catalog = ToolCatalog.from_dir(tmp_path)
    result = platform.register(s)  # Product's spec is untouched
    assert (result.action, result.version) == ("updated", 2)


# -- executor ------------------------------------------------------------------

def test_executor_turns_bad_calls_into_error_results(tmp_path):
    write_tool(tmp_path, "data", "broken", input_schema={
        "type": "object", "properties": {"size": {"type": "string", "enum": ["s", "l"]}}, "required": ["size"]})
    (tmp_path / "data" / "broken.py").write_text("def handle(input, ctx):\n    raise ValueError('catalog is down')\n")
    catalog = ToolCatalog.from_dir(tmp_path)
    run = ToolExecutor(catalog, [catalog.get("data/broken")], team="data", agent="x", run_id="run_1")

    assert run("broken", {}) == ("Error: invalid input: input.size is required", True)
    assert run("broken", {"size": "xl"}) == ("Error: invalid input: input.size must be one of ['s', 'l']", True)
    assert run("broken", {"size": "s"}) == ("Error: data/broken failed: ValueError: catalog is down", True)
    assert run("other", {}) == ("Error: tool 'other' is not enabled for this agent.", True)
    assert len(run.calls) == 4


def test_check_input():
    schema = {"type": "object", "required": ["a"], "additionalProperties": False,
              "properties": {"a": {"type": "integer"}, "b": {"type": "array", "items": {"type": "string"}}}}
    assert check_input(schema, {"a": 1, "b": ["x"]}) == []
    assert check_input(schema, {"a": True, "b": [1], "c": 0}) == [
        "input.a should be integer", "input.b[0] should be string", "input.c is not a known field"]
    assert check_input(schema, {}) == ["input.a is required"]


# -- end to end ------------------------------------------------------------------

def test_fake_backend_plays_the_same_event_sequence(platform):
    platform.register(AgentSpec.from_file(ROOT / "agents/product/experiment-readout.yaml"))
    run = platform.launch("product", "experiment-readout", (ROOT / "examples/experiment-results.txt").read_text())
    types = [e["type"] for e in platform.store.list_events(run["id"])]
    i = types.index("agent.custom_tool_use")
    assert types[i:i + 4] == ["agent.custom_tool_use", "session.status_idle", "user.custom_tool_result",
                              "session.status_running"]


class CustomToolServer(FakeManagedAgentsServer):
    def __call__(self, request):
        if request.url.path == "/v1/sessions/sesn_1/events/stream":
            self.requests.append((request.method, request.url.path, None))
            return self.sse([
                {"id": "sevt_1", "type": "session.status_running"},
                {"id": "sevt_2", "type": "agent.custom_tool_use", "name": "metric_lookup",
                 "input": {"metric": "signups"}, "evaluated_permission": "allow"},
                {"id": "sevt_3", "type": "agent.custom_tool_use", "name": "metric_lookup",
                 "input": {}, "evaluated_permission": "allow"},
                {"id": "sevt_4", "type": "session.status_idle",
                 "stop_reason": {"type": "requires_action", "event_ids": ["sevt_2", "sevt_3"]}},
                {"id": "sevt_5", "type": "agent.message", "content": [{"type": "text", "text": "Higher is better"}]},
                {"id": "sevt_6", "type": "session.status_idle", "stop_reason": {"type": "end_turn"}},
            ])
        return super().__call__(request)


def test_managed_agents_backend_answers_custom_tool_calls(policy, tmp_path, catalog):
    server = CustomToolServer()
    client = anthropic.Anthropic(api_key="test", base_url="http://managed-agents.test", max_retries=0,
                                 http_client=httpx2.Client(transport=httpx2.MockTransport(server)))
    platform = Platform(policy, Store(str(tmp_path / "t.db")), ManagedAgentsBackend(client), catalog)
    platform.register(AgentSpec.from_file(ROOT / "agents/data/metrics-summary.yaml"))

    created = next(b for m, p, b in server.requests if p == "/v1/agents")
    assert [t["name"] for t in created["tools"] if t["type"] == "custom"] == ["metric_lookup"]

    run = platform.launch("data", "metrics-summary", "date,signups")
    sent = [b["events"][0] for m, p, b in server.requests if p == "/v1/sessions/sesn_1/events" and m == "POST"]
    results = [e for e in sent if e["type"] == "user.custom_tool_result"]
    assert [r["custom_tool_use_id"] for r in results] == ["sevt_2", "sevt_3"]
    assert results[0]["is_error"] is False and '"better": "higher"' in results[0]["content"][0]["text"]
    assert results[1]["is_error"] is True and "input.metric is required" in results[1]["content"][0]["text"]
    assert run["status"] == "completed"


class PermissionServer(FakeManagedAgentsServer):
    """Managed Agents' auto check: one call allowed, one denied, one held for a person."""

    def __call__(self, request):
        if request.url.path == "/v1/sessions/sesn_1/events/stream":
            self.requests.append((request.method, request.url.path, None))
            return self.sse([
                {"id": "sevt_1", "type": "session.status_running"},
                {"id": "sevt_2", "type": "agent.custom_tool_use", "name": "metric_lookup",
                 "input": {"metric": "signups"}, "evaluated_permission": "allow",
                 "evaluation": {"type": "auto", "evaluated_permission": {"type": "allow"}}},
                {"id": "sevt_3", "type": "agent.custom_tool_use", "name": "metric_lookup",
                 "input": {"metric": "signups"},
                 "evaluated_permission": "deny",
                 "evaluation": {"type": "auto", "evaluated_permission": {"type": "deny", "reason_code": "high_risk"}}},
                {"id": "sevt_4", "type": "agent.custom_tool_use", "name": "metric_lookup",
                 "input": {"metric": "signups"},
                 "evaluated_permission": "ask",
                 "evaluation": {"type": "auto", "evaluated_permission": {"type": "ask", "reason_code": "indeterminate"}}},
                {"id": "sevt_5", "type": "session.status_idle",
                 "stop_reason": {"type": "requires_action", "event_ids": ["sevt_2", "sevt_4"]}},
                {"id": "sevt_6", "type": "agent.message", "content": [{"type": "text", "text": "Higher is better"}]},
                {"id": "sevt_7", "type": "session.status_idle", "stop_reason": {"type": "end_turn"}},
            ])
        return super().__call__(request)


def test_managed_agents_permission_check_decides_which_calls_run(policy, tmp_path, catalog):
    server = PermissionServer()
    client = anthropic.Anthropic(api_key="test", base_url="http://managed-agents.test", max_retries=0,
                                 http_client=httpx2.Client(transport=httpx2.MockTransport(server)))
    platform = Platform(policy, Store(str(tmp_path / "t.db")), ManagedAgentsBackend(client), catalog)
    platform.register(AgentSpec.from_file(ROOT / "agents/data/metrics-summary.yaml"))
    run = platform.launch("data", "metrics-summary", "date,signups")

    sent = [b["events"][0] for m, p, b in server.requests if p == "/v1/sessions/sesn_1/events" and m == "POST"]
    # Allowed: our handler runs and answers. Denied: never run, nothing sent.
    assert [e["custom_tool_use_id"] for e in sent if e["type"] == "user.custom_tool_result"] == ["sevt_2"]
    # Held for a person: denied, because runs are unattended.
    confirmations = [e for e in sent if e["type"] == "user.tool_confirmation"]
    assert [(c["tool_use_id"], c["result"]) for c in confirmations] == [("sevt_4", "deny")]
    # Both refusals show up in the audit log.
    denied = platform.store.list_decisions(kind="tool_denied")
    assert sorted(d["detail"]["permission"] for d in denied) == ["ask", "deny"]
    assert run["status"] == "completed"
