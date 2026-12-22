"""The two sample agents and the tool they share, run offline."""

import json

import pytest

from registry import evals
from registry.spec import AgentSpec
from registry.tools import ToolCatalog, ToolExecutor

from .conftest import ROOT

EXAMPLES = {
    "data/metrics-summary": "examples/weekly-metrics.csv",
    "product/experiment-readout": "examples/experiment-results.txt",
}


def run(platform, key: str) -> dict:
    team, _, name = key.partition("/")
    platform.register(AgentSpec.from_file(ROOT / f"agents/{key}.yaml"))
    return platform.launch(team, name, (ROOT / EXAMPLES[key]).read_text())


def test_metrics_summary_uses_the_tool_to_judge_changes(platform):
    out = run(platform, "data/metrics-summary")["output"]
    assert "signups: 3,161 vs 2,938 (+7.6%, better)" in out
    assert "support_tickets: 436 vs 422 (+3.3%, worse)" in out  # up, but lower is better
    assert "activations was 112 on 2026-11-18" in out and "Owner: Onboarding" in out


def test_experiment_readout_calls_the_example(platform):
    assert "Verdict: Won" in run(platform, "product/experiment-readout")["output"]


def test_two_teams_call_the_same_shared_tool(platform):
    for key in EXAMPLES:
        assert run(platform, key)["status"] == "completed"
    assert platform.tool_usage() == {"metric_lookup": {"data": 3, "product": 1}}


def test_data_can_stop_sharing_the_tool(platform):
    spec = AgentSpec.from_file(ROOT / "agents/product/experiment-readout.yaml")
    platform.catalog.get("data/metric_lookup").shared_with = []
    assert platform.validate(spec) == [
        "custom tool 'data/metric_lookup' is owned by 'data' and not shared with team 'product'"]


def test_metric_lookup():
    catalog = ToolCatalog.from_dir(ROOT / "tools")
    call = ToolExecutor(catalog, [catalog.get("data/metric_lookup")], team="product", agent="x", run_id="r")
    out, is_error = call("metric_lookup", {"metric": "cancellation_rate"})
    assert not is_error and json.loads(out)["better"] == "lower"
    out, is_error = call("metric_lookup", {"metric": "vibes"})
    assert not is_error and json.loads(out)["found"] is False


@pytest.mark.parametrize("key", sorted(EXAMPLES))
def test_evals_pass_offline(platform, key):
    suite = evals.Suite.load(key, ROOT / "evals")
    assert len(suite.cases) == 2
    eval_id = evals.run_suite(platform, suite, agents_dir=ROOT / "agents")
    for result in platform.store.list_eval_results(eval_id):
        assert [c for c in result["checks"] if not c["passed"]] == []


def test_a_grep_with_no_matches_is_not_a_tool_error():
    def events(use, result, ref):
        return [{"id": "e1", "type": use, "name": "t", "input": {}},
                {"id": "e2", "type": result, ref: "e1", "is_error": True, "content": []}]

    shell = events("agent.tool_use", "agent.tool_result", "tool_use_id")
    shared = events("agent.custom_tool_use", "user.custom_tool_result", "custom_tool_use_id")
    assert evals.grade_tools({"no_tool_errors": True}, shell)[0]["passed"]
    assert not evals.grade_tools({"no_tool_errors": True}, shared)[0]["passed"]
