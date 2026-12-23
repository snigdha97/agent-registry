"""Outcomes: Managed Agents' built-in grader, switched on by an agent's rubric."""

import pytest
from pydantic import ValidationError

from registry import dashboard, runlog
from registry.spec import AgentSpec, Outcome

from .conftest import ROOT
from .test_managed_agents_backend import real_platform, server  # noqa: F401 (fixtures)

CSV = (ROOT / "examples/weekly-metrics.csv").read_text()


def message(id, text):
    return {"id": id, "type": "agent.message", "content": [{"type": "text", "text": text}]}


def save(id, text):
    return {"id": id, "type": "agent.tool_use", "name": "write", "evaluated_permission": "allow",
            "input": {"file_path": "/mnt/session/outputs/summary.md", "content": text}}


def verdict(id, iteration, result, explanation):
    return {"id": id, "type": "span.outcome_evaluation_end", "iteration": iteration, "result": result,
            "explanation": explanation, "outcome_id": "outc_1", "outcome_evaluation_start_id": "x"}


def idle(reason):
    return {"id": "sevt_end", "type": "session.status_idle", "stop_reason": {"type": reason}}


def events(platform, run):
    return [e["payload"] for e in platform.store.list_events(run["id"])]


def first_event_sent(server):  # noqa: F811
    return next(b["events"][0] for m, p, b in server.requests if m == "POST" and p.endswith("/events"))


def launch(platform, server, spec, script, purpose="run"):  # noqa: F811
    """Run `spec` against a Managed Agents server that streams `script`."""
    server.sse = lambda _events, sse=server.sse: sse(script)
    platform.register(spec)
    return platform.launch(spec.team, spec.name, CSV, purpose=purpose)


def test_agent_revises_until_the_grader_is_satisfied(real_platform, server, sample_spec):  # noqa: F811
    run = launch(real_platform, server, sample_spec, [
        save("sevt_a", "Draft one"),
        verdict("sevt_b", 0, "needs_revision", "Criterion 1: no opening sentence."),
        save("sevt_c", "Draft two"),
        message("sevt_c2", "I've revised the summary."),
        verdict("sevt_d", 1, "satisfied", "All criteria met."),
        message("sevt_e", "The grader found all criteria met."),
        idle("end_turn"),
    ])

    assert first_event_sent(server) == {
        "type": "user.define_outcome", "description": CSV, "max_iterations": 3,
        "rubric": {"type": "text", "content": sample_spec.outcome.rubric},
    }
    assert (run["status"], run["output"]) == ("completed", "Draft two")  # the file, not the chat around it
    assert [(v["draft"], v["result"]) for v in runlog.grader_verdicts(events(real_platform, run))] == [
        (1, "needs_revision"), (2, "satisfied")]

    page = dashboard.run_page(dashboard.RunSources(real_platform.store, []), run["id"])
    assert "draft 1: needs revision, then draft 2: satisfied" in page
    assert "Criterion 1: no opening sentence." in page


def test_the_last_draft_survives_if_the_budget_runs_out_mid_revision(real_platform, server, sample_spec):  # noqa: F811
    run = launch(real_platform, server, sample_spec, [
        save("sevt_a", "Draft one"),
        verdict("sevt_b", 0, "needs_revision", "Too long."),
        idle("budget_reached"),
    ])
    assert (run["status"], run["output"]) == ("budget_reached", "Draft one")


def test_output_file_applies_edits_and_skips_failed_calls():
    edit = {"id": "e", "type": "agent.tool_use", "name": "edit",
            "input": {"file_path": "/mnt/session/outputs/summary.md", "old_string": "one", "new_string": "two"}}
    failed = {"id": "r", "type": "agent.tool_result", "tool_use_id": "w2", "is_error": True}
    assert runlog.output_file([save("w1", "Draft one"), edit, save("w2", "lost"), failed]) == "Draft two"
    assert runlog.output_file([message("m", "Hi")]) is None


def test_evals_score_the_first_try_without_the_grader(real_platform, server, sample_spec):  # noqa: F811
    launch(real_platform, server, sample_spec, [message("sevt_a", "Hi"), idle("end_turn")], purpose="eval")
    assert first_event_sent(server)["type"] == "user.message"


def test_agents_without_a_rubric_get_a_plain_message(platform):
    spec = AgentSpec.from_file(ROOT / "agents/product/experiment-readout.yaml")
    platform.register(spec)
    logged = events(platform, platform.launch(spec.team, spec.name, "hi"))
    assert logged[0]["type"] == "user.message" and runlog.grader_verdicts(logged) == []


def test_managed_agents_allows_at_most_20_checks():
    with pytest.raises(ValidationError):
        Outcome(rubric="Is it clear?", max_iterations=21)
