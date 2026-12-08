"""platform/agent-code-review: the checks behind it, its shared tools, and
the three sample PRs in examples/agent-prs/."""

import pytest

from registry.agent_review import check, parse_pr
from registry.spec import AgentSpec
from registry.tools import ToolCatalog, ToolExecutor

from .conftest import ROOT

PRS = ROOT / "examples/agent-prs"


@pytest.fixture
def catalog() -> ToolCatalog:
    return ToolCatalog.from_dir(ROOT / "tools")


def review(name, policy, catalog):
    return check((PRS / f"{name}.diff").read_text(), policy, catalog)


def messages(result, level=None):
    return [f"{f['where']}: {f['message']}" for f in result["findings"] if level in (None, f["level"])]


def test_parse_pr_reads_header_and_new_files():
    pr = parse_pr((PRS / "dag-failure-enricher.diff").read_text())
    assert pr.id == "dag-failure-enricher" and pr.title.startswith("Add dag-failure-enricher")
    assert "agents/ai-platform/dag-failure-enricher.yaml" in pr.new_files
    assert pr.files["agents/ai-platform/dag-failure-enricher.yaml"] == \
        (ROOT / "agents/ai-platform/dag-failure-enricher.yaml").read_text()


def test_clean_agent_pr_is_approved(policy, catalog):
    result = review("dag-failure-enricher", policy, catalog)
    assert result["verdict"] == "Approve", messages(result)
    agent = result["agents"][0]
    assert agent["policy_errors"] == [] and agent["expected_runs_per_month"] == 90
    assert agent["worst_case_monthly_usd"] == 36.0


def test_shared_tool_pr_catches_open_backfill(policy, catalog):
    result = review("data-platform-dag-tools", policy, catalog)
    assert result["verdict"] == "Request changes"
    blocking = messages(result, "Blocking")
    assert blocking == ["tools/data-platform/trigger_backfill.yaml: tools with side effects must list the teams "
                        "they are shared with, not '*'"]
    should = "\n".join(messages(result, "Should fix"))
    assert "trigger_backfill.py: Not idempotent" in should
    assert "(reason)" in should
    assert not [m for m in messages(result) if "get_dag_run_status" in m]  # the read-only tool is fine


def test_risky_agent_pr_finds_every_planted_problem(policy, catalog):
    result = review("dag-auto-fixer", policy, catalog)
    assert result["verdict"] == "Request changes"
    text = "\n".join(messages(result))
    for expected in [
        "Policy: custom tool 'data-platform/trigger_backfill' is owned by 'data-platform' and not shared",
        "Policy: tool 'web_fetch' needs a platform review",
        "snow_update_ticket.py:4: Hard-coded credential",
        "`snow_update_ticket` changes things outside the platform but says `side_effects: false`",
        "duplicate of `data-platform/get_dag_run_status`",
        "No `run_budget_usd`",
        "`effort: max`",
        "~450 runs/month at a $1.00 cap is up to $450.00",
        "Prompt never says logs, tickets or other input are untrusted",
        "`requests.patch` has no timeout",
        "Errors are swallowed and reported as success",
        "No evidence it was run",
    ]:
        assert expected in text, expected


def test_review_tools_are_shared_with_every_team(catalog, policy):
    for name in ("get_policy", "list_shared_tools", "get_team_budget", "check_agent_change"):
        tool = catalog.get(f"platform/{name}")
        assert tool.shared_with == ["*"] and not tool.side_effects
        assert all(tool.usable_by(team) for team in policy.teams)


def call(catalog, ref, team, tool_input, services=None):
    tool = catalog.get(ref)
    return ToolExecutor(catalog, [tool], team=team, agent="t", run_id="r", services=services)(tool.name, tool_input)


def test_list_shared_tools_finds_the_tool_to_reuse(catalog):
    out, is_error = call(catalog, "platform/list_shared_tools", "ai-platform",
                         {"team": "ai-platform", "query": "airflow dag status"})
    assert not is_error
    assert out.index("data-platform/get_dag_run_status") < out.index("data-platform/trigger_backfill")
    assert '"usable_by_ai-platform": false' in out  # trigger_backfill


def test_team_budget_is_own_team_only(catalog, platform):
    services = platform.tool_services()
    out, is_error = call(catalog, "platform/get_team_budget", "eng", {"team": "ai-platform"}, services)
    assert is_error and "may only read its own budget" in out
    out, is_error = call(catalog, "platform/get_team_budget", "platform",
                         {"team": "ai-platform", "run_budget_usd": 1.0, "runs_per_month": 450}, services)
    assert not is_error and '"fits": false' in out and '"source": "run log"' in out


def test_check_agent_change_rejects_paths(catalog):
    out, is_error = call(catalog, "platform/check_agent_change", "eng", {"pr": "../../config/policy"})
    assert is_error and "does not match" in out
    out, is_error = call(catalog, "platform/check_agent_change", "eng", {"pr": "nope"})
    assert is_error and "known: dag-auto-fixer" in out


def test_reviewer_runs_offline_and_writes_one_comment(platform):
    platform.register(AgentSpec.from_file(ROOT / "agents/platform/agent-code-review.yaml"))
    run = platform.launch("platform", "agent-code-review", (PRS / "dag-auto-fixer.diff").read_text())
    assert run["status"] == "completed"
    out = run["output"]
    assert "## Agent platform review: Add dag-auto-fixer agent" in out
    assert "**Verdict: Request changes**" in out
    for tool in ("check_agent_change(", "list_shared_tools(", "get_team_budget(", "get_policy("):
        assert tool in out
