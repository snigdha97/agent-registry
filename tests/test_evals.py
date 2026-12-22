"""The eval harness: loading cases, grading answers, storing results, budgets.

These test the harness, not Claude. tests/test_agents.py runs the four real
cases offline.
"""

import pytest
from fastapi.testclient import TestClient

from registry import evals
from registry.api import create_app
from registry.backends import FakeBackend
from registry.service import BudgetExceeded, Platform
from registry.store import Store

from .conftest import ROOT


@pytest.fixture
def suite():
    return evals.Suite.load("product/experiment-readout", ROOT / "evals")


def test_find_verdict_reads_the_last_verdict_line():
    assert evals.find_verdict("Control 8%, new 6%.\nVerdict: Won") == "Won"
    assert evals.find_verdict("**Verdict:** Too early to tell.") == "Too early to tell"
    assert evals.find_verdict("The new version won.") is None


def test_grade_reports_each_check(suite):
    clear_winner = suite.cases[0]
    lookup = [
        {"id": "e1", "type": "agent.custom_tool_use", "name": "metric_lookup", "input": {"metric": "cancellation_rate"}},
        {"id": "e2", "type": "user.custom_tool_result", "custom_tool_use_id": "e1",
         "content": [{"type": "text", "text": '{"better": "lower"}'}]},
    ]
    good = {"status": "completed", "output": "Verdict: Won"}
    bad = {"status": "completed", "output": "Verdict: Lost"}
    assert all(c["passed"] for c in evals.grade(clear_winner, good, lookup))
    failed = [c["name"] for c in evals.grade(clear_winner, bad, []) if not c["passed"]]
    assert failed == ["verdict", "calls metric_lookup with 'cancellation_rate'"]


def test_a_false_alarm_fails_the_totals_case():
    case = evals.Suite.load("data/metrics-summary", ROOT / "evals").cases[0]
    totals = "signups 3,161, activations 1,711, support_tickets 436. "
    ok = evals.grade(case, {"status": "completed", "output": totals + "No odd days"})
    alarm = evals.grade(case, {"status": "completed", "output": totals + "Odd day: 2026-11-20"})
    assert {c["name"]: c["passed"] for c in ok}["finds: no false alarm"]
    assert not {c["name"]: c["passed"] for c in alarm}["finds: no false alarm"]


def test_eval_runs_use_their_own_budget_pool(platform, policy, suite):
    policy.teams["product"].monthly_budget_usd = 0  # the team itself has nothing left
    policy.eval_monthly_budget_usd = 0.30           # room for one fake run (23c)
    eval_id = evals.run_suite(platform, suite, agents_dir=ROOT / "agents")
    assert [r["passed"] for r in platform.store.list_eval_results(eval_id)] == [True, False]
    assert platform.eval_budget()["remaining_cents"] == 0
    assert platform.team_budget("product")["spent_cents"] == 0
    with pytest.raises(BudgetExceeded):
        platform.launch("product", "experiment-readout", "x", purpose="eval")


def test_evals_pages_compare_runtimes(platform, policy, suite, tmp_path):
    evals.run_suite(platform, suite, agents_dir=ROOT / "agents")
    # A second runtime's database (another fake, standing in for a real one).
    other = Platform(policy, Store(str(tmp_path / "registry-other.db")), FakeBackend())
    other.backend.name = "other"
    eval_id = evals.run_suite(other, suite, reps=2, agents_dir=ROOT / "agents", label="second runtime")

    c = TestClient(create_app(platform, extra_dbs=[str(tmp_path / "registry-other.db")]))
    page = c.get("/ui/evals").text
    assert "product/experiment-readout: latest score per runtime" in page
    assert "rt-fake" in page and "rt-other" in page
    assert "1/1" in page and "2/2" in page            # case-by-runtime cells
    assert "REGISTRY_BACKEND=managed-agents" in page  # hint for the runtime not evaluated yet

    detail = c.get(f"/ui/evals/{eval_id}").text
    assert "02-too-early" in detail and "second runtime" in detail
    assert c.get("/evals").json()[0]["scorecard"]["results"] == 2
