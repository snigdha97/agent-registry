"""The eval harness, run on the offline fake backend.

These test the harness (loading, grading, storing, budgets), not Claude: the
fake backend answers code reviews with a few regex rules, so it passes the
cases those rules can see and fails the rest.
"""

import pytest

from registry import evals
from registry.service import BudgetExceeded

from .conftest import ROOT

SUITE = ROOT / "evals"


@pytest.fixture
def suite():
    return evals.Suite.load("eng/code-review", SUITE)


def test_suite_loads_every_case(suite):
    assert len(suite.cases) == 12
    assert {"clean", "security", "logic", "reliability"} <= {t for c in suite.cases for t in c.tags}
    assert all(c.input.startswith("diff --git") for c in suite.cases)
    assert all(c.source == "synthesized" for c in suite.cases)


def test_find_verdict_prefers_the_longest_match():
    assert evals.find_verdict("- finding\nVerdict: Approve with changes") == "Approve with changes"
    assert evals.find_verdict("...\n**Request changes**") == "Request changes"
    assert evals.find_verdict("Looks good.\n\nApprove") == "Approve"
    assert evals.find_verdict("no verdict here") is None


def test_grade_reports_each_check(suite):
    case = next(c for c in suite.cases if c.id == "05-admin-route-auth-removed")
    good = {"status": "completed", "output": "- [Blocking] app/routes/admin.py: delete_user lost "
            "@login_required and @admin_required, so anyone can delete users.\nVerdict: Request changes"}
    bad = {"status": "completed", "output": "Looks fine.\nVerdict: Approve"}
    assert all(c["passed"] for c in evals.grade(case, good))
    failed = [c["name"] for c in evals.grade(case, bad) if not c["passed"]]
    assert failed == ["verdict", "finds: auth decorators removed from admin delete"]


def test_run_suite_on_fake_backend(platform, suite):
    eval_id = evals.run_suite(platform, suite, reps=1, agents_dir=ROOT / "agents")
    results = platform.store.list_eval_results(eval_id)
    assert len(results) == 12
    by_case = {r["case_id"]: r["passed"] for r in results}
    # The fake's regex rules catch these...
    assert by_case["01-users-search-and-upgrade"] and by_case["06-aws-secret-in-settings"]
    # ...never flag the clean diffs...
    assert by_case["02-clean-slugify-with-tests"] and by_case["04-clean-readme"]
    # ...and cannot see bugs that need reading the code.
    assert not by_case["05-admin-route-auth-removed"] and not by_case["10-mutable-default-arg"]

    card = evals.scorecard(results)
    assert card["by_tag"]["clean"] == 100 and card["by_tag"]["logic"] == 0
    ev = platform.store.get_eval_run(eval_id)
    assert ev["runtime"] == "fake" and ev["finished_at"]
    assert all(r["purpose"] == "eval" for r in platform.store.list_runs(limit=100))


def test_eval_runs_use_their_own_budget_pool(platform, policy, suite):
    policy.teams["eng"].monthly_budget_usd = 0  # the team itself has nothing left
    policy.eval_monthly_budget_usd = 0.50       # room for two fake runs (23c each)
    eval_id = evals.run_suite(platform, suite, reps=1, agents_dir=ROOT / "agents",
                              case_ids=["02-clean-slugify-with-tests", "03-clean-rename-variable",
                                        "04-clean-readme"])
    results = platform.store.list_eval_results(eval_id)
    assert [r["passed"] for r in results] == [True, True, False]  # third hits the pool's cap
    assert platform.eval_budget()["spent_cents"] == 50
    assert platform.team_budget("eng")["spent_cents"] == 0
    with pytest.raises(BudgetExceeded):
        platform.launch("eng", "code-review", "x", purpose="eval")


def test_evals_pages_compare_runtimes(platform, policy, suite, tmp_path):
    from fastapi.testclient import TestClient

    from registry.api import create_app
    from registry.backends import FakeBackend
    from registry.service import Platform
    from registry.store import Store

    evals.run_suite(platform, suite, reps=1, agents_dir=ROOT / "agents")
    # A second runtime's database (another fake, standing in for a real one).
    other = Platform(policy, Store(str(tmp_path / "registry-other.db")), FakeBackend())
    other.backend.name = "other"
    evals.run_suite(other, suite, reps=2, agents_dir=ROOT / "agents", label="second runtime")

    c = TestClient(create_app(platform, extra_dbs=[str(tmp_path / "registry-other.db")]))
    page = c.get("/ui/evals").text
    assert "eng/code-review: latest score per runtime" in page
    assert "rt-fake" in page and "rt-other" in page
    assert "1/1" in page and "2/2" in page  # case-by-runtime cells
    assert "REGISTRY_BACKEND=managed-agents" in page  # hint for the runtime not evaluated yet

    eval_id = other.store.list_eval_runs()[0]["id"]
    detail = c.get(f"/ui/evals/{eval_id}").text
    assert "05-admin-route-auth-removed" in detail and "second runtime" in detail
    assert c.get("/evals").json()[0]["scorecard"]["results"] == 12


def test_tool_checks_in_agent_suites(platform):
    suite = evals.Suite.load("eng/ci-failure-triage", ROOT / "evals")
    eval_id = evals.run_suite(platform, suite, agents_dir=ROOT / "agents", case_ids=["01-env-var-removed"])
    [r] = platform.store.list_eval_results(eval_id)
    names = {c["name"]: c["passed"] for c in r["checks"]}
    assert names["calls ci_test_history with 'test_invoice_due_date_end_of_month'"]
    assert names["service_owner_lookup result contains '#billing-eng'"]
    assert names["no shared tool errors"] and names["every custom tool call got a result"]

    log_suite = evals.Suite.load("sre/log-triage", ROOT / "evals")
    eval_id = evals.run_suite(platform, log_suite, agents_dir=ROOT / "agents")
    by_case = {r["case_id"]: {c["name"]: c["passed"] for c in r["checks"]}
               for r in platform.store.list_eval_results(eval_id)}
    assert by_case["01-recovered-after-rollback"]["does not call page_oncall"]
    assert by_case["02-still-failing-pages-owner"]["page_oncall result contains 'dry run'"]


def test_grade_tools_flags_missing_and_unwanted_calls():
    events = [
        {"id": "e1", "type": "agent.custom_tool_use", "name": "page_oncall", "input": {"service": "x"}},
        {"id": "e2", "type": "user.custom_tool_result", "custom_tool_use_id": "e1", "is_error": True,
         "content": [{"type": "text", "text": "Error: boom"}]},
    ]
    checks = evals.grade_tools({"must_call": [{"tool": "service_owner_lookup"}], "must_not_call": ["page_oncall"],
                                "no_tool_errors": True}, events)
    assert [c["passed"] for c in checks] == [False, False, False]
