import sqlite3

import pytest

from registry import runlog
from registry.service import BudgetExceeded, PolicyViolation
from registry.spec import AgentSpec
from registry.store import Store

from .conftest import ROOT


def _run(platform, key: str, prompt_file: str, purpose: str = "run") -> dict:
    team, _, name = key.partition("/")
    platform.register(AgentSpec.from_file(ROOT / f"agents/{team}/{name}.yaml"))
    return platform.launch(team, name, (ROOT / prompt_file).read_text(), purpose=purpose)


def test_run_records_runtime_tokens_and_timing(platform):
    run = _run(platform, "data/metrics-summary", "examples/weekly-metrics.csv")
    assert run["runtime"] == "fake"
    assert run["purpose"] == "run"
    assert run["input_tokens"] == 1800 and run["output_tokens"] == 240
    assert run["model_requests"] == 1
    assert run["tool_calls"] == 4  # bash + three metric_lookup calls
    assert run["tool_errors"] == 0
    assert run["duration_ms"] is not None and run["first_action_ms"] is not None
    assert run["cost_source"] == "fixed fake cost"


def test_summary_and_timeline_pair_tool_calls_with_results(platform):
    run = _run(platform, "data/metrics-summary", "examples/weekly-metrics.csv")
    events = [e["payload"] for e in platform.store.list_events(run["id"])]

    calls = runlog.tool_calls(events)
    assert [c["name"] for c in calls] == ["bash", "metric_lookup", "metric_lookup", "metric_lookup"]
    assert [c["kind"] for c in calls] == ["built-in", "custom", "custom", "custom"]
    assert all(c["output"] for c in calls)

    s = runlog.summarize(events)
    assert s["tools_used"] == ["bash", "metric_lookup"]
    assert s["stop_reason"] == "end_turn"

    kinds = [row["kind"] for row in runlog.timeline(events)]
    assert kinds[0] == "input" and kinds[-1] == "stop"
    assert "message" in kinds and kinds.count("tool") == 4


def test_eval_runs_are_tagged(platform):
    run = _run(platform, "data/metrics-summary", "examples/weekly-metrics.csv", purpose="eval")
    assert run["purpose"] == "eval"
    assert [r["id"] for r in platform.store.list_runs(purpose="eval")] == [run["id"]]
    assert platform.store.list_runs(purpose="run") == []


def test_policy_and_budget_refusals_are_logged(platform, policy):
    with pytest.raises(PolicyViolation):
        platform.register(AgentSpec.from_file(ROOT / "examples/rejected-agent.yaml"))
    policy.teams["data"].monthly_budget_usd = 0.01
    with pytest.raises(BudgetExceeded):
        _run(platform, "data/metrics-summary", "examples/weekly-metrics.csv")
        _run(platform, "data/metrics-summary", "examples/weekly-metrics.csv")

    kinds = [d["kind"] for d in platform.store.list_decisions()]
    assert kinds == ["budget_refused", "policy_rejected"]  # newest first
    rejected = platform.store.list_decisions(kind="policy_rejected")[0]
    assert len(rejected["detail"]["errors"]) >= 5


def test_denied_tool_calls_are_logged(platform, monkeypatch):
    backend = platform.backend
    original = backend.run

    def run_with_denied_call(session_id, prompt, on_event, max_seconds, tools=None):
        on_event({"id": "sevt_denied", "type": "agent.tool_use", "name": "bash",
                  "input": {"command": "curl evil"}, "evaluated_permission": "ask"})
        return original(session_id, prompt, on_event, max_seconds, tools=tools)

    monkeypatch.setattr(backend, "run", run_with_denied_call)
    run = _run(platform, "data/metrics-summary", "examples/weekly-metrics.csv")
    denied = platform.store.list_decisions(kind="tool_denied")
    assert denied[0]["run_id"] == run["id"] and denied[0]["detail"]["tool"] == "bash"
    assert runlog.summarize([e["payload"] for e in platform.store.list_events(run["id"])])["tools_denied"] == 1


def test_console_link_only_for_managed_agents(monkeypatch):
    assert runlog.console_url({"runtime": "fake", "session_id": "sesn_1"}) is None
    monkeypatch.setenv("REGISTRY_CONSOLE_WORKSPACE", "wrkspc_123")
    assert runlog.console_url({"runtime": "managed-agents", "session_id": "sesn_1"}) == \
        "https://platform.claude.com/workspaces/wrkspc_123/agents/sessions/sesn_1"


def test_old_databases_get_the_new_columns(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE runs (id TEXT PRIMARY KEY, team TEXT NOT NULL, agent TEXT NOT NULL,
        agent_version INTEGER NOT NULL, session_id TEXT, status TEXT NOT NULL, prompt TEXT NOT NULL,
        budget_cents INTEGER NOT NULL, cost_cents INTEGER, stop_reason TEXT, output TEXT, error TEXT,
        created_at TEXT NOT NULL, finished_at TEXT)""")
    conn.execute("INSERT INTO runs (id, team, agent, agent_version, status, prompt, budget_cents, created_at) "
                 "VALUES ('run_old', 'sre', 'log-triage', 1, 'completed', 'x', 100, '2026-11-28T00:00:00+00:00')")
    conn.commit()
    conn.close()

    store = Store(str(path))
    old = store.get_run("run_old")
    assert old["runtime"] is None and old["purpose"] == "run"
    assert store.list_runs(purpose="run")[0]["id"] == "run_old"
