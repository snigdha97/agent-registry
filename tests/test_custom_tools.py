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
    base = dict(name="helper", team="eng", model="claude-sonnet-5-5", system="Help.", tools=["bash"])
    return AgentSpec.model_validate({**base, **overrides})


# -- catalog and policy -------------------------------------------------------

def test_shipped_catalog_is_valid(catalog, policy):
    assert set(catalog.specs) == {"sre/service_owner_lookup", "sre/page_oncall", "eng/ci_test_history"}
    assert catalog.validate(set(policy.teams)) == []


def test_payload_includes_shared_tool_definitions(catalog):
    payload = policy_rules.to_agent_payload(spec(custom_tools=["sre/service_owner_lookup"]), catalog)
    custom = [t for t in payload["tools"] if t["type"] == "custom"]
    assert custom == [catalog.get("sre/service_owner_lookup").to_payload()]
    assert set(custom[0]) == {"type", "name", "description", "input_schema", "permission_policy"}
    # Managed Agents checks every call itself before it reaches our handler.
    assert custom[0]["permission_policy"] == {"type": "auto"}


def test_policy_enforces_sharing(platform):
    errors = platform.validate(AgentSpec.from_file(ROOT / "examples/rejected-tool-share.yaml"))
    assert errors == [
        "custom tool 'sre/page_oncall' is owned by 'sre' and not shared with team 'eng'",
        "custom tool 'eng/rollback_deploy' is not in the shared catalog (tools/<owner>/<name>.yaml)",
    ]
    # Shared with "*": any team may use it. Shared with [sre]: growth may not.
    assert platform.validate(spec(team="growth", custom_tools=["sre/service_owner_lookup"])) == []
    assert platform.validate(spec(team="growth", custom_tools=["eng/ci_test_history"])) == [
        "custom tool 'eng/ci_test_history' is owned by 'eng' and not shared with team 'growth'"]


def write_tool(root: Path, owner: str, name: str, **fields) -> None:
    (root / owner).mkdir(parents=True, exist_ok=True)
    body = {"name": name, "owner": owner, "description": "x" * 50,
            "input_schema": {"type": "object", "properties": {}}, **fields}
    (root / owner / f"{name}.yaml").write_text(json.dumps(body))
    (root / owner / f"{name}.py").write_text("def handle(input, ctx):\n    return {'ok': True, **input}\n")


def test_catalog_rules(tmp_path, policy):
    write_tool(tmp_path, "sre", "bash")                                        # clashes with built-in
    write_tool(tmp_path, "sre", "mcp__thing")                                  # reserved prefix
    write_tool(tmp_path, "eng", "wake_people", side_effects=True, shared_with=["*"])
    write_tool(tmp_path, "growth", "short", description="too short")
    write_tool(tmp_path, "eng", "to_unknown", shared_with=["marketing"])
    (tmp_path / "eng" / "wrong_place.yaml").write_text(
        json.dumps({"name": "elsewhere", "owner": "eng", "description": "x" * 50, "input_schema": {"type": "object"}}))
    errors = "\n".join(ToolCatalog.from_dir(tmp_path).validate(set(policy.teams)))
    assert "sre/bash: name clashes" in errors
    assert "sre/mcp__thing: name clashes" in errors
    assert "eng/wake_people: tools with side effects must list the teams" in errors
    assert "growth/short: description is too short" in errors
    assert "eng/to_unknown: shared_with names unknown team 'marketing'" in errors
    assert "wrong_place.yaml: must live at tools/eng/elsewhere.yaml" in errors


def test_changing_a_shared_tool_reversions_agents_that_use_it(tmp_path, policy):
    write_tool(tmp_path, "sre", "lookup_thing", shared_with=["*"])
    from registry.backends import FakeBackend

    platform = Platform(policy, Store(str(tmp_path / "t.db")), FakeBackend(), ToolCatalog.from_dir(tmp_path))
    s = spec(custom_tools=["sre/lookup_thing"])
    assert platform.register(s).version == 1
    assert platform.register(s).action == "unchanged"
    write_tool(tmp_path, "sre", "lookup_thing", shared_with=["*"], description="y" * 60)  # SRE edits its tool
    platform.catalog = ToolCatalog.from_dir(tmp_path)
    result = platform.register(s)  # eng's spec is untouched
    assert (result.action, result.version) == ("updated", 2)


# -- executor ------------------------------------------------------------------

def test_executor_runs_handlers_and_reports_errors(catalog):
    tools = [catalog.get("sre/service_owner_lookup"), catalog.get("sre/page_oncall")]
    run = ToolExecutor(catalog, tools, team="sre", agent="log-triage", run_id="run_1")

    out, err = run("service_owner_lookup", {"service": "payments-gw"})
    assert not err and json.loads(out)["oncall"] == "dana.k"

    out, err = run("service_owner_lookup", {"path": "tests/test_billing.py"})
    assert json.loads(out)["team"] == "billing"

    out, err = run("page_oncall", {"service": "payments-gateway", "severity": "high", "summary": "down"})
    assert not err and json.loads(out)["sent"] is False  # side effects are dry-run by default

    assert run("page_oncall", {"service": "payments-gateway", "severity": "urgent", "summary": "x"}) == (
        "Error: invalid input: input.severity must be one of ['high', 'low']", True)
    out, err = run("service_owner_lookup", {})
    assert err and "pass `service` or `path`" in out  # handler exception -> is_error result
    assert run("ci_test_history", {"tests": []}) == ("Error: tool 'ci_test_history' is not enabled for this agent.", True)
    assert len(run.calls) == 6


def test_sharing_is_rechecked_at_call_time(catalog):
    tool = catalog.get("eng/ci_test_history")
    run = ToolExecutor(catalog, [tool], team="sre", agent="x", run_id="r")
    assert run("ci_test_history", {"tests": ["a"]})[1] is False
    tool.shared_with = []  # eng revokes sharing while an sre run is in flight
    assert run("ci_test_history", {"tests": ["a"]}) == ("Error: team 'sre' may not use eng/ci_test_history.", True)


def test_check_input():
    schema = {"type": "object", "required": ["a"], "additionalProperties": False,
              "properties": {"a": {"type": "integer"}, "b": {"type": "array", "items": {"type": "string"}}}}
    assert check_input(schema, {"a": 1, "b": ["x"]}) == []
    assert check_input(schema, {"a": True, "b": [1], "c": 0}) == [
        "input.a should be integer", "input.b[0] should be string", "input.c is not a known field"]
    assert check_input(schema, {}) == ["input.a is required"]


# -- end to end ------------------------------------------------------------------

def test_fake_backend_round_trip_and_usage(platform):
    for key in ("eng/ci-failure-triage", "sre/log-triage"):
        platform.register(AgentSpec.from_file(ROOT / f"agents/{key}.yaml"))
    ci = platform.launch("eng", "ci-failure-triage", (ROOT / "examples/ci-failure.log").read_text())
    sre = platform.launch("sre", "log-triage", (ROOT / "examples/sample-incident.log").read_text())

    assert '"flake_rate": "0%"' in ci["output"] and '"slack": "#billing-eng"' in ci["output"]
    assert '"oncall": "dana.k"' in sre["output"]
    assert "page_oncall" not in sre["output"]  # the incident in the sample log already recovered

    types = [e["type"] for e in platform.store.list_events(ci["id"])]
    i = types.index("agent.custom_tool_use")
    assert types[i:i + 4] == ["agent.custom_tool_use", "session.status_idle", "user.custom_tool_result",
                              "session.status_running"]
    assert platform.tool_usage() == {"ci_test_history": {"eng": 1},
                                     "service_owner_lookup": {"eng": 1, "sre": 1}}


class CustomToolServer(FakeManagedAgentsServer):
    def __call__(self, request):
        if request.url.path == "/v1/sessions/sesn_1/events/stream":
            self.requests.append((request.method, request.url.path, None))
            return self.sse([
                {"id": "sevt_1", "type": "session.status_running"},
                {"id": "sevt_2", "type": "agent.custom_tool_use", "name": "service_owner_lookup",
                 "input": {"service": "checkout"}, "evaluated_permission": "allow"},
                {"id": "sevt_3", "type": "agent.custom_tool_use", "name": "page_oncall",
                 "input": {"service": "checkout"}, "evaluated_permission": "allow"},
                {"id": "sevt_4", "type": "session.status_idle",
                 "stop_reason": {"type": "requires_action", "event_ids": ["sevt_2", "sevt_3"]}},
                {"id": "sevt_5", "type": "agent.message", "content": [{"type": "text", "text": "Owner: checkout"}]},
                {"id": "sevt_6", "type": "session.status_idle", "stop_reason": {"type": "end_turn"}},
            ])
        return super().__call__(request)


def test_managed_agents_backend_answers_custom_tool_calls(policy, tmp_path, catalog):
    server = CustomToolServer()
    client = anthropic.Anthropic(api_key="test", base_url="http://managed-agents.test", max_retries=0,
                                 http_client=httpx2.Client(transport=httpx2.MockTransport(server)))
    platform = Platform(policy, Store(str(tmp_path / "t.db")), ManagedAgentsBackend(client), catalog)
    platform.register(AgentSpec.from_file(ROOT / "agents/sre/log-triage.yaml"))

    created = next(b for m, p, b in server.requests if p == "/v1/agents")
    assert [t["name"] for t in created["tools"] if t["type"] == "custom"] == ["service_owner_lookup", "page_oncall"]

    run = platform.launch("sre", "log-triage", "ERROR boom")
    sent = [b["events"][0] for m, p, b in server.requests if p == "/v1/sessions/sesn_1/events" and m == "POST"]
    results = [e for e in sent if e["type"] == "user.custom_tool_result"]
    assert [r["custom_tool_use_id"] for r in results] == ["sevt_2", "sevt_3"]
    assert results[0]["is_error"] is False and '"team": "checkout"' in results[0]["content"][0]["text"]
    assert results[1]["is_error"] is True and "input.severity is required" in results[1]["content"][0]["text"]
    assert run["status"] == "completed"


class PermissionServer(FakeManagedAgentsServer):
    """Managed Agents' auto check: one call allowed, one denied, one held for a person."""

    def __call__(self, request):
        if request.url.path == "/v1/sessions/sesn_1/events/stream":
            self.requests.append((request.method, request.url.path, None))
            return self.sse([
                {"id": "sevt_1", "type": "session.status_running"},
                {"id": "sevt_2", "type": "agent.custom_tool_use", "name": "service_owner_lookup",
                 "input": {"service": "checkout"}, "evaluated_permission": "allow",
                 "evaluation": {"type": "auto", "evaluated_permission": {"type": "allow"}}},
                {"id": "sevt_3", "type": "agent.custom_tool_use", "name": "page_oncall",
                 "input": {"service": "checkout", "severity": "high", "summary": "x"},
                 "evaluated_permission": "deny",
                 "evaluation": {"type": "auto", "evaluated_permission": {"type": "deny", "reason_code": "high_risk"}}},
                {"id": "sevt_4", "type": "agent.custom_tool_use", "name": "page_oncall",
                 "input": {"service": "checkout", "severity": "low", "summary": "y"},
                 "evaluated_permission": "ask",
                 "evaluation": {"type": "auto", "evaluated_permission": {"type": "ask", "reason_code": "indeterminate"}}},
                {"id": "sevt_5", "type": "session.status_idle",
                 "stop_reason": {"type": "requires_action", "event_ids": ["sevt_2", "sevt_4"]}},
                {"id": "sevt_6", "type": "agent.message", "content": [{"type": "text", "text": "Owner: checkout"}]},
                {"id": "sevt_7", "type": "session.status_idle", "stop_reason": {"type": "end_turn"}},
            ])
        return super().__call__(request)


def test_managed_agents_permission_check_decides_which_calls_run(policy, tmp_path, catalog):
    server = PermissionServer()
    client = anthropic.Anthropic(api_key="test", base_url="http://managed-agents.test", max_retries=0,
                                 http_client=httpx2.Client(transport=httpx2.MockTransport(server)))
    platform = Platform(policy, Store(str(tmp_path / "t.db")), ManagedAgentsBackend(client), catalog)
    platform.register(AgentSpec.from_file(ROOT / "agents/sre/log-triage.yaml"))
    run = platform.launch("sre", "log-triage", "ERROR boom")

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


def test_selfhosted_backend_runs_the_same_shared_tools(policy, tmp_path, catalog):
    from .test_selfhosted_backend import ScriptedMessagesAPI, make_backend, text, tool_use

    api = ScriptedMessagesAPI([
        ([tool_use(1, "service_owner_lookup", {"service": "payments-gw"})], "tool_use"),
        ([text("Owner: payments, on call dana.k")], "end_turn"),
    ])
    platform = Platform(policy, Store(str(tmp_path / "t.db")), make_backend(api, tmp_path), catalog)
    platform.register(AgentSpec.from_file(ROOT / "agents/sre/log-triage.yaml"))
    run = platform.launch("sre", "log-triage", "ERROR payments-gw timeout")

    assert run["status"] == "completed"
    result = api.requests[1]["messages"][-1]["content"][0]
    assert result["tool_use_id"] == "toolu_1" and result["is_error"] is False
    assert '"oncall": "dana.k"' in result["content"]
    types = [e["type"] for e in platform.store.list_events(run["id"])]
    assert "agent.custom_tool_use" in types and "user.custom_tool_result" in types
