from fastapi.testclient import TestClient

from registry.api import create_app
from registry.backends import FakeBackend
from registry.service import Platform
from registry.spec import AgentSpec
from registry.store import Store

from .conftest import ROOT


def _seed(platform):
    for key, prompt in [("data/metrics-summary", "examples/weekly-metrics.csv"),
                        ("product/experiment-readout", "examples/experiment-results.txt")]:
        team, _, name = key.partition("/")
        platform.register(AgentSpec.from_file(ROOT / f"agents/{team}/{name}.yaml"))
        platform.launch(team, name, (ROOT / prompt).read_text())


def test_pages_render(platform):
    _seed(platform)
    c = TestClient(create_app(platform))
    home = c.get("/").text
    assert "Runtimes side by side" in home and "data/metrics-summary" in home
    assert "fixed fake cost per run" in home  # what this runtime provides itself

    runs = c.get("/ui/runs").text
    assert runs.count("/ui/runs/run_") == 2
    assert c.get("/ui/runs?agent=metrics-summary").text.count("/ui/runs/run_") == 1

    run_id = platform.store.list_runs()[0]["id"]
    detail = c.get(f"/ui/runs/{run_id}").text
    assert "Timeline" in detail and "metric_lookup" in detail
    assert "Open in Console" not in detail  # fake runs have no Console session
    assert c.get("/ui/runs/run_nope").status_code == 404

    summary = c.get(f"/runs/{run_id}/summary").json()
    assert summary["summary"]["tool_calls"] == 2


def test_picking_a_filter_applies_it(platform):
    _seed(platform)
    c = TestClient(create_app(platform))
    page = c.get("/ui/runs?team=data").text
    assert page.count("onchange='this.form.submit()'") == 5  # no separate click needed
    assert "<option value='data' selected>" in page and "1 of 2 runs" in page
    assert "all statuses" in page
    nothing = c.get("/ui/runs?team=data&agent=experiment-readout").text
    assert "No runs match these filters." in nothing and "No runs yet." not in nothing


def test_refusals_page_and_audit_api(platform):
    c = TestClient(create_app(platform))
    bad = (ROOT / "examples/rejected-agent.yaml").read_text()
    c.post("/agents", content=bad, headers={"X-Team": "marketing"})
    assert "Spec rejected by policy" in c.get("/ui/refusals").text
    assert c.get("/audit").json()[0]["kind"] == "policy_rejected"


def test_dashboard_reads_runs_from_other_runtime_databases(platform, policy, tmp_path):
    _seed(platform)
    # A second database, as another backend would write it. Old rows have no
    # runtime column value, so it is taken from the file name.
    other = Platform(policy, Store(str(tmp_path / "registry-self-hosted.db")), FakeBackend())
    _seed(other)
    other.store._conn.execute("UPDATE runs SET runtime = NULL")
    other.store._conn.commit()

    c = TestClient(create_app(platform, extra_dbs=[str(tmp_path / "registry-self-hosted.db")]))
    home = c.get("/").text
    assert "rt-self-hosted" in home and "rt-fake" in home
    other_run = other.store.list_runs()[0]["id"]
    assert "Self-hosted loop" in c.get(f"/ui/runs/{other_run}").text


def test_old_platform_eval_runs_open_but_are_not_counted(policy, tmp_path):
    """Databases left by the old platform/guarantees suite: its results still
    link to their runs, and those runs stay out of the real numbers."""
    main = Platform(policy, Store(str(tmp_path / "registry-fake.db")), FakeBackend())
    scratch = Platform(policy, Store(str(tmp_path / "registry-fake.platform-eval.db")), FakeBackend())
    _seed(scratch)
    run_id = scratch.store.list_runs()[0]["id"]
    main.store.create_eval_run("eval_old", "platform/guarantees", "platform", None, "fake", 1, None)
    main.store.add_eval_result("eval_old", "session-cap-stops-run", 1, run_id, True, [], ["budget"])

    c = TestClient(create_app(main))
    assert "no longer in the repo" in c.get("/ui/evals").text
    assert run_id in c.get("/ui/evals/eval_old").text
    assert c.get(f"/ui/runs/{run_id}").status_code == 200
    assert run_id not in c.get("/ui/runs").text
