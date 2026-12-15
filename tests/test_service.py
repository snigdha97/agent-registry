import pytest

from registry.service import BudgetExceeded, NotFound, PolicyViolation
from registry.spec import AgentSpec

from .conftest import ROOT


def test_register_create_unchanged_update(platform, sample_spec):
    first = platform.register(sample_spec)
    assert (first.action, first.version) == ("created", 1)

    again = platform.register(sample_spec)
    assert (again.action, again.remote_id, again.version) == ("unchanged", first.remote_id, 1)

    tweaked = AgentSpec.model_validate({**sample_spec.model_dump(), "system": sample_spec.system + "\nBe brief."})
    updated = platform.register(tweaked)
    assert (updated.action, updated.remote_id, updated.version) == ("updated", first.remote_id, 2)


def test_register_rejects_policy_violation(platform):
    spec = AgentSpec.from_file(ROOT / "examples/rejected-agent.yaml")
    with pytest.raises(PolicyViolation) as exc:
        platform.register(spec)
    assert len(exc.value.errors) >= 5
    assert platform.backend.agents == {}  # nothing reached Managed Agents


def test_register_dir(platform):
    results = platform.register_dir(ROOT / "agents")
    assert [r.key for _, r in results] == [
        "ai-platform/dag-failure-enricher", "eng/ci-failure-triage", "eng/code-review",
        "eng/dependency-upgrade-review", "growth/weekly-metrics", "platform/agent-code-review", "sre/log-triage",
    ]


def test_run_end_to_end(platform, sample_spec):
    platform.register(sample_spec)
    log = (ROOT / "examples/sample-incident.log").read_text()
    run = platform.launch("sre", "log-triage", log)

    assert run["status"] == "completed"
    assert run["cost_cents"] == 23
    assert run["budget_cents"] == 50
    assert "Earliest error" in run["output"]

    session = platform.backend.sessions[run["session_id"]]
    assert session["budget"] == {"type": "limit", "max_list_cost": {"amount": "50", "currency": "USD"}}
    assert session["metadata"]["run_id"] == run["id"]

    types = [e["type"] for e in platform.store.list_events(run["id"])]
    assert types[0] == "user.message" and types[-1] == "session.status_idle"
    assert "agent.tool_use" in types and "session.usage" in types
    # backfill after the stream must not duplicate events
    assert len(types) == len(set(e["id"] for e in platform.store.list_events(run["id"])))


def test_environment_created_once(platform, sample_spec):
    platform.register(sample_spec)
    platform.launch("sre", "log-triage", "hi")
    platform.launch("sre", "log-triage", "hi")
    assert len(platform.backend.environments) == 1


def test_unknown_agent(platform):
    with pytest.raises(NotFound):
        platform.launch("sre", "nope", "hi")


def test_budget_math_and_exhaustion(platform, sample_spec, policy):
    policy.teams["sre"].monthly_budget_usd = 1  # $1.00 = 100c
    platform.register(sample_spec)

    platform.launch("sre", "log-triage", "x")  # 23c
    platform.launch("sre", "log-triage", "x")  # 23c
    platform.launch("sre", "log-triage", "x")  # 23c
    b = platform.team_budget("sre")
    assert (b["spent_cents"], b["remaining_cents"]) == (69, 31)

    # Next run is capped at the 31c that is left, not the agent's 50c.
    run = platform.create_run("sre", "log-triage", "x")
    assert run["budget_cents"] == 31
    assert platform.team_budget("sre")["reserved_cents"] == 31
    platform.execute_run(run["id"])

    # 92c spent; the last 8c is less than a run costs, so the platform caps
    # the session at 8c and Managed Agents stops it at the budget.
    capped = platform.launch("sre", "log-triage", "x")
    assert capped["budget_cents"] == 8
    assert capped["status"] == "budget_reached"
    assert platform.team_budget("sre")["remaining_cents"] == 0

    with pytest.raises(BudgetExceeded):
        platform.create_run("sre", "log-triage", "x")


def test_in_flight_runs_reserve_budget(platform, sample_spec, policy):
    policy.teams["sre"].monthly_budget_usd = 1
    platform.register(sample_spec)
    platform.create_run("sre", "log-triage", "x")  # reserves 50c
    platform.create_run("sre", "log-triage", "x")  # reserves 50c
    with pytest.raises(BudgetExceeded):
        platform.create_run("sre", "log-triage", "x")


def test_failed_session_start_releases_reservation(platform, sample_spec, monkeypatch):
    platform.register(sample_spec)

    def boom(**kwargs):
        raise RuntimeError("api down")

    monkeypatch.setattr(platform.backend, "start_session", boom)
    with pytest.raises(RuntimeError):
        platform.create_run("sre", "log-triage", "x")
    b = platform.team_budget("sre")
    assert (b["reserved_cents"], b["spent_cents"]) == (0, 0)
    assert platform.store.list_runs("sre")[0]["status"] == "failed"
