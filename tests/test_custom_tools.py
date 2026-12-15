"""Shared custom tools: catalog rules, sharing between teams, and running
handlers through the ToolExecutor."""

import json
from pathlib import Path

import pytest

from registry import policy as policy_rules
from registry.service import Platform
from registry.spec import AgentSpec
from registry.store import Store
from registry.tools import ToolCatalog, ToolExecutor, check_input

from .conftest import ROOT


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
    assert set(custom[0]) == {"type", "name", "description", "input_schema"}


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
