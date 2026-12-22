"""Platform guarantees suite and the tool-use checks in agent suites, on the fake backend."""

from fastapi.testclient import TestClient

from registry import evals, platform_evals
from registry.api import create_app

from .conftest import ROOT


def test_platform_suite_passes_on_fake_backend_and_stays_out_of_real_numbers(platform):
    eval_id = platform_evals.run_platform_suite(platform, ROOT / "agents")
    results = {r["case_id"]: r for r in platform.store.list_eval_results(eval_id)}
    assert len(results) == 8
    failed = {cid: [c for c in r["checks"] if not c["passed"]] for cid, r in results.items() if not r["passed"]}
    assert failed == {}

    # Scenario runs and refusals live in the scratch database, not the real one.
    assert platform.store.list_runs() == []
    assert platform.store.list_decisions() == []
    assert results["session-cap-stops-run"]["run_id"] and results["custom-tool-round-trip"]["run_id"]

    # Running it again still passes (budgets are set relative to what the scratch db has spent).
    again = platform_evals.run_platform_suite(platform, ROOT / "agents")
    assert all(r["passed"] for r in platform.store.list_eval_results(again))


def test_platform_suite_catches_a_runtime_that_ignores_the_cap(platform, monkeypatch):
    backend = platform.backend
    monkeypatch.setattr(type(backend), "FAKE_RUN_COST_CENTS", 23)
    original = backend.run

    def run_ignoring_cap(session_id, prompt, on_event, max_seconds, tools=None):
        backend.sessions[session_id]["budget"]["max_list_cost"]["amount"] = "1000"
        return original(session_id, prompt, on_event, max_seconds, tools=tools)

    monkeypatch.setattr(backend, "run", run_ignoring_cap)
    eval_id = platform_evals.run_platform_suite(platform, ROOT / "agents", case_ids=["session-cap-stops-run"])
    [result] = platform.store.list_eval_results(eval_id)
    assert not result["passed"]
    assert [c["name"] for c in result["checks"] if not c["passed"]] == ["runtime stops the run at its cap"]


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


def test_evals_page_shows_platform_suite_first_with_run_links(platform):
    platform_evals.run_platform_suite(platform, ROOT / "agents")
    evals.run_suite(platform, evals.Suite.load("sre/log-triage", ROOT / "evals"), agents_dir=ROOT / "agents")
    c = TestClient(create_app(platform))
    page = c.get("/ui/evals").text
    assert page.index("platform/guarantees") < page.index("sre/log-triage")
    eval_id = next(ev["id"] for ev in platform.store.list_eval_runs() if ev["suite"] == "platform/guarantees")
    detail = c.get(f"/ui/evals/{eval_id}").text
    run_id = next(r["run_id"] for r in platform.store.list_eval_results(eval_id) if r["run_id"])
    assert run_id in detail
    assert c.get(f"/ui/runs/{run_id}").status_code == 200  # found in the scratch database
    assert c.get("/ui/refusals").text.count("Spec rejected by policy") == 1  # the card, no log rows
