from fastapi.testclient import TestClient

from registry.api import create_app

from .conftest import ROOT


def client_for(platform) -> TestClient:
    return TestClient(create_app(platform))


def test_register_and_run_over_http(platform):
    c = client_for(platform)
    spec_yaml = (ROOT / "agents/data/metrics-summary.yaml").read_text()

    r = c.post("/agents", content=spec_yaml, headers={"X-Team": "data"})
    assert r.status_code == 201, r.text
    assert r.json()["action"] == "created"

    r = c.post("/agents/data/metrics-summary/runs", json={"prompt": "ERROR boom"}, headers={"X-Team": "data"})
    assert r.status_code == 202, r.text
    run_id = r.json()["id"]

    # TestClient runs background tasks before returning, so the run is done.
    run = c.get(f"/runs/{run_id}").json()
    assert run["status"] == "completed"
    events = c.get(f"/runs/{run_id}/events").json()
    assert events[-1]["type"] == "session.status_idle"

    budget = c.get("/teams/data/budget").json()
    assert budget["spent_cents"] == 23

    assert "data/metrics-summary" in c.get("/").text


def test_team_header_enforced(platform):
    c = client_for(platform)
    spec_yaml = (ROOT / "agents/data/metrics-summary.yaml").read_text()
    assert c.post("/agents", content=spec_yaml, headers={"X-Team": "product"}).status_code == 403
    c.post("/agents", content=spec_yaml, headers={"X-Team": "data"})
    r = c.post("/agents/data/metrics-summary/runs", json={"prompt": "x"}, headers={"X-Team": "product"})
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
    policy.teams["data"].monthly_budget_usd = 0.01
    c = client_for(platform)
    c.post("/agents", content=(ROOT / "agents/data/metrics-summary.yaml").read_text(), headers={"X-Team": "data"})
    c.post("/agents/data/metrics-summary/runs", json={"prompt": "x"}, headers={"X-Team": "data"})
    r = c.post("/agents/data/metrics-summary/runs", json={"prompt": "x"}, headers={"X-Team": "data"})
    assert r.status_code == 402


def test_tools_catalog_over_http(platform):
    client = client_for(platform)
    for params in ({}, {"team": "product"}):
        assert [t["ref"] for t in client.get("/tools", params=params).json()] == ["data/metric_lookup"]
