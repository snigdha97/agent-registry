"""What the platform promises around every agent, whatever the agent does.

These used to be an eval suite. Evals ask "is the agent's answer good?";
these ask "do the platform's own rules hold?", which is a job for tests.
They run on the offline fake backend.
"""

import pytest

from registry import runlog
from registry.service import BudgetExceeded, PolicyViolation
from registry.spec import AgentSpec
from registry.tools import ToolExecutor

from .conftest import ROOT


@pytest.fixture
def agent(platform) -> AgentSpec:
    spec = AgentSpec.from_file(ROOT / "agents/data/metrics-summary.yaml")
    platform.register(spec)
    return spec


def launch(platform, spec) -> dict:
    return platform.launch(spec.team, spec.name, (ROOT / "examples/weekly-metrics.csv").read_text())


def test_a_bad_spec_is_rejected_and_logged(platform):
    with pytest.raises(PolicyViolation) as exc:
        platform.register(AgentSpec.from_file(ROOT / "examples/rejected-agent.yaml"))
    assert len(exc.value.errors) >= 5              # every problem at once
    assert platform.backend.agents == {}           # nothing reached Managed Agents
    assert platform.store.list_decisions(kind="policy_rejected")


def test_a_team_with_no_budget_left_cannot_start_a_run(platform, agent):
    platform.policy.teams["data"].monthly_budget_usd = 0
    with pytest.raises(BudgetExceeded):
        launch(platform, agent)
    assert platform.store.list_runs() == []
    assert platform.store.list_decisions(kind="budget_refused")


def test_a_run_stops_at_its_cap(platform, agent):
    platform.policy.teams["data"].monthly_budget_usd = 0.01
    run = launch(platform, agent)
    assert run["budget_cents"] == 1                # capped at what the team has left
    assert run["status"] == "budget_reached"
    assert run["cost_cents"] <= 1


def test_shared_tool_calls_get_an_answer_back(platform, agent):
    run = launch(platform, agent)
    events = [e["payload"] for e in platform.store.list_events(run["id"])]
    calls = [c for c in runlog.tool_calls(events) if c["kind"] == "custom"]
    assert [c["name"] for c in calls] == ["metric_lookup"] * 3
    assert all(c["output"] and not c["is_error"] for c in calls)


def test_sharing_is_checked_on_every_call(platform):
    tool = platform.catalog.get("data/metric_lookup")
    call = ToolExecutor(platform.catalog, [tool], team="product", agent="x", run_id="r")
    assert call("metric_lookup", {"metric": "signups"})[1] is False
    tool.shared_with = []                          # Data stops sharing it mid-run
    assert call("metric_lookup", {"metric": "signups"}) == (
        "Error: team 'product' may not use data/metric_lookup.", True)
    assert call("some_other_tool", {})[1] is True  # never given to this agent


def test_every_run_leaves_a_complete_log(platform, agent):
    run = launch(platform, agent)
    events = platform.store.list_events(run["id"])
    types = {e["type"] for e in events}
    assert {"user.define_outcome", "span.model_request_end", "session.status_idle"} <= types
    assert len({e["id"] for e in events}) == len(events)  # no duplicates
    for field in ("input_tokens", "output_tokens", "cost_cents", "duration_ms", "cost_source"):
        assert run[field] is not None
