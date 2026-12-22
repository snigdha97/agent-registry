from registry.policy import ALL_TOOLSET_TOOLS, run_budget_cents, to_agent_payload, validate
from registry.spec import AgentSpec

from .conftest import ROOT


def test_sample_agent_passes(sample_spec, policy):
    assert validate(sample_spec, policy) == []


def test_rejected_example_reports_every_violation(policy):
    spec = AgentSpec.from_file(ROOT / "examples/rejected-agent.yaml")
    errors = validate(spec, policy)
    joined = "\n".join(errors)
    assert "lowercase slug" in joined
    assert "team 'marketing' is not onboarded" in joined
    assert "model 'claude-opus-4-1' is not allowed" in joined
    assert "tool 'web_search' needs a platform review" in joined
    assert "crm.vendor-unknown.io" in joined
    assert "exceeds the platform max" in joined


def test_mcp_wildcard_host_allowed(sample_spec, policy):
    spec = AgentSpec.model_validate({**sample_spec.model_dump(), "mcp_servers": [
        {"name": "tickets", "url": "https://tickets.internal.example.com/mcp"},
    ]})
    assert validate(spec, policy) == []


def test_mcp_http_rejected(sample_spec, policy):
    spec = AgentSpec.model_validate({**sample_spec.model_dump(), "mcp_servers": [
        {"name": "linear", "url": "http://mcp.linear.app/mcp"},
    ]})
    assert any("https" in e for e in validate(spec, policy))


def test_unknown_tool_rejected(sample_spec, policy):
    spec = AgentSpec.model_validate({**sample_spec.model_dump(), "tools": ["bash", "rm_rf"]})
    assert any("does not exist" in e for e in validate(spec, policy))


def test_payload_disables_everything_not_requested(sample_spec):
    payload = to_agent_payload(sample_spec)
    toolset = payload["tools"][0]
    assert toolset["type"] == "agent_toolset_20260401"
    assert toolset["default_config"] == {"enabled": False, "permission_policy": {"type": "auto"}}
    enabled = {c["name"] for c in toolset["configs"] if c["enabled"]}
    assert enabled == {"bash", "read", "write"}
    assert {c["name"] for c in toolset["configs"]} == set(ALL_TOOLSET_TOOLS)
    assert payload["model"] == {"id": "claude-sonnet-5-5", "effort": "medium"}
    assert payload["name"] == "data--metrics-summary"
    assert payload["metadata"]["team"] == "data"


def test_mcp_toolsets_always_ask(sample_spec):
    spec = AgentSpec.model_validate({**sample_spec.model_dump(), "mcp_servers": [
        {"name": "linear", "url": "https://mcp.linear.app/mcp"},
    ]})
    payload = to_agent_payload(spec)
    assert payload["mcp_servers"] == [{"type": "url", "name": "linear", "url": "https://mcp.linear.app/mcp"}]
    assert payload["tools"][1] == {
        "type": "mcp_toolset", "mcp_server_name": "linear",
        "default_config": {"permission_policy": {"type": "always_ask"}},
    }


def test_run_budget_defaults_and_caps(sample_spec, policy):
    assert run_budget_cents(sample_spec, policy) == 50
    no_budget = AgentSpec.model_validate({**sample_spec.model_dump(), "run_budget_usd": None})
    assert run_budget_cents(no_budget, policy) == 100
