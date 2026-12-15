from fastapi.testclient import TestClient

from registry.api import create_app

from .conftest import ROOT


def client_for(platform) -> TestClient:
    return TestClient(create_app(platform))


def test_register_and_run_over_http(platform):
    c = client_for(platform)
    spec_yaml = (ROOT / "agents/sre/log-triage.yaml").read_text()

    r = c.post("/agents", content=spec_yaml, headers={"X-Team": "sre"})
    assert r.status_code == 201, r.text
    assert r.json()["action"] == "created"

    r = c.post("/agents/sre/log-triage/runs", json={"prompt": "ERROR boom"}, headers={"X-Team": "sre"})
    assert r.status_code == 202, r.text
    run_id = r.json()["id"]

    # TestClient runs background tasks before returning, so the run is done.
    run = c.get(f"/runs/{run_id}").json()
    assert run["status"] == "completed"
    events = c.get(f"/runs/{run_id}/events").json()
    assert events[-1]["type"] == "session.status_idle"

    budget = c.get("/teams/sre/budget").json()
    assert budget["spent_cents"] == 23

    assert "sre/log-triage" in c.get("/").text


def test_team_header_enforced(platform):
    c = client_for(platform)
    spec_yaml = (ROOT / "agents/sre/log-triage.yaml").read_text()
    assert c.post("/agents", content=spec_yaml, headers={"X-Team": "growth"}).status_code == 403
    c.post("/agents", content=spec_yaml, headers={"X-Team": "sre"})
    r = c.post("/agents/sre/log-triage/runs", json={"prompt": "x"}, headers={"X-Team": "growth"})
    assert r.status_code == 403


def test_policy_rejection_over_http(platform):
    c = client_for(platform)
    bad = (ROOT / "examples/rejected-agent.yaml").read_text()
    r = c.post("/agents/validate", content=bad)
    assert r.json()["valid"] is False
    r = c.post("/agents", content=bad, headers={"X-Team": "marketing"})
    assert r.status_code == 422
    assert len(r.json()["detail"]["errors"]) >= 5


def test_budget_exhausted_is_402(platform, policy):
    policy.teams["sre"].monthly_budget_usd = 0.01
    c = client_for(platform)
    c.post("/agents", content=(ROOT / "agents/sre/log-triage.yaml").read_text(), headers={"X-Team": "sre"})
    c.post("/agents/sre/log-triage/runs", json={"prompt": "x"}, headers={"X-Team": "sre"})
    r = c.post("/agents/sre/log-triage/runs", json={"prompt": "x"}, headers={"X-Team": "sre"})
    assert r.status_code == 402


def test_tools_catalog_over_http(platform):
    client = client_for(platform)
    assert [t["ref"] for t in client.get("/tools").json()] == [
        "ai-platform/snow_add_work_note", "data-platform/get_dag_run_status", "data-platform/trigger_backfill",
        "eng/ci_test_history", "platform/check_agent_change", "platform/get_policy", "platform/get_team_budget",
        "platform/list_shared_tools", "sre/page_oncall", "sre/service_owner_lookup"]
    assert [t["ref"] for t in client.get("/tools", params={"team": "growth"}).json()] == [
        "data-platform/get_dag_run_status", "platform/check_agent_change", "platform/get_policy",
        "platform/get_team_budget", "platform/list_shared_tools", "sre/service_owner_lookup"]
