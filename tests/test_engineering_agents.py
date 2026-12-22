"""Every sample agent passes policy, and runs offline with an input-specific answer."""

import pytest

from registry.spec import AgentSpec

from .conftest import ROOT

SAMPLES = {
    "sre/log-triage": "examples/sample-incident.log",
    "growth/weekly-metrics": "examples/weekly-metrics.csv",
    "eng/code-review": "examples/code-review.diff",
    "eng/ci-failure-triage": "examples/ci-failure.log",
    "eng/dependency-upgrade-review": "examples/dependency-update.diff",
}


@pytest.mark.parametrize("key", sorted(SAMPLES))
def test_sample_agent_passes_policy_and_runs(platform, key):
    team, _, name = key.partition("/")
    spec = AgentSpec.from_file(ROOT / f"agents/{team}/{name}.yaml")
    assert platform.validate(spec) == []
    platform.register(spec)
    run = platform.launch(team, name, (ROOT / SAMPLES[key]).read_text())
    assert run["status"] == "completed"
    assert run["output"].startswith("[fake backend]")


def run_fake(platform, key):
    team, _, name = key.partition("/")
    platform.register(AgentSpec.from_file(ROOT / f"agents/{team}/{name}.yaml"))
    return platform.launch(team, name, (ROOT / SAMPLES[key]).read_text())["output"]


def test_code_review_finds_the_planted_issues(platform):
    out = run_fake(platform, "eng/code-review")
    assert "[Blocking] app/routes/users.py:23: SQL built from user input" in out
    assert "[Blocking] app/routes/users.py:7: Hard-coded credential" in out
    assert "Bare `except:`" in out
    assert "without a timeout" in out
    assert "no tests" in out
    assert out.splitlines()[-2] == "Verdict: Request changes"


def test_ci_triage_points_at_the_env_change(platform):
    out = run_fake(platform, "eng/ci-failure-triage")
    assert "tests/test_billing.py::test_invoice_due_date_end_of_month" in out
    assert "BILLING_TZ not set" in out
    assert "removed `env: BILLING_TZ" in out
    assert "environment/config change" in out


def test_dependency_review_rates_bumps(platform):
    out = run_fake(platform, "eng/dependency-upgrade-review")
    assert "- pydantic: 1.10.15 -> 2.10.4 (major, high risk)" in out
    assert "- urllib3: 1.26.18 -> 2.2.3 (major, high risk)" in out
    assert "- fastapi: 0.110.3 -> 0.115.6 (minor, medium risk)" in out
    assert "- requests: 2.31.0 -> 2.32.3 (minor, low risk)" in out
    assert "- sqlalchemy: 2.0.29 -> 2.0.36 (patch, low risk)" in out


def test_weekly_metrics_totals(platform):
    out = run_fake(platform, "growth/weekly-metrics")
    assert "- signups: 3161 vs 2938 (+7.6%)" in out
