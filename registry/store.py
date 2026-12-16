"""SQLite store: registered agents, runs, and the per-run event log.

SQLite keeps the sample dependency-free. In production this would be
Postgres (or similar) behind the same small interface.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS platform (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agents (
    team       TEXT NOT NULL,
    name       TEXT NOT NULL,
    remote_id  TEXT NOT NULL,
    version    INTEGER NOT NULL,
    spec_hash  TEXT NOT NULL,
    spec_json  TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (team, name)
);
CREATE TABLE IF NOT EXISTS runs (
    id            TEXT PRIMARY KEY,
    team          TEXT NOT NULL,
    agent         TEXT NOT NULL,
    agent_version INTEGER NOT NULL,
    session_id    TEXT,
    status        TEXT NOT NULL,      -- queued | running | completed | budget_reached | failed
    prompt        TEXT NOT NULL,
    budget_cents  INTEGER NOT NULL,   -- cap sent to Managed Agents for this session
    cost_cents    INTEGER,            -- list cost reported by Managed Agents
    stop_reason   TEXT,
    output        TEXT,
    error         TEXT,
    created_at    TEXT NOT NULL,
    finished_at   TEXT
);
CREATE INDEX IF NOT EXISTS runs_team_created ON runs (team, created_at);
CREATE TABLE IF NOT EXISTS run_events (
    run_id   TEXT NOT NULL,
    seq      INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    type     TEXT NOT NULL,
    payload  TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (run_id, seq),
    UNIQUE (run_id, event_id)
);
CREATE TABLE IF NOT EXISTS platform_events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL,
    kind    TEXT NOT NULL,      -- policy_rejected | budget_refused | tool_denied | tool_blocked
    team    TEXT,
    agent   TEXT,
    run_id  TEXT,
    detail  TEXT NOT NULL       -- JSON
);
CREATE INDEX IF NOT EXISTS platform_events_at ON platform_events (at);
CREATE TABLE IF NOT EXISTS eval_runs (
    id          TEXT PRIMARY KEY,
    suite       TEXT NOT NULL,      -- e.g. eng/code-review
    agent       TEXT NOT NULL,      -- team/name
    agent_version INTEGER,
    runtime     TEXT NOT NULL,
    label       TEXT,
    reps        INTEGER NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS eval_results (
    eval_id  TEXT NOT NULL,
    case_id  TEXT NOT NULL,
    rep      INTEGER NOT NULL,
    run_id   TEXT,
    passed   INTEGER NOT NULL,
    checks   TEXT NOT NULL,         -- JSON: [{name, passed, detail}]
    tags     TEXT NOT NULL,         -- JSON list
    PRIMARY KEY (eval_id, case_id, rep)
);
"""

# Columns added after the first release. Applied with ALTER TABLE so existing
# databases keep working; a fresh database gets them the same way.
RUN_COLUMNS = {
    "runtime": "TEXT",                 # backend that ran it: managed-agents | self-hosted | fake | ...
    "purpose": "TEXT DEFAULT 'run'",   # run | eval
    "input_tokens": "INTEGER",         # includes cache reads and writes
    "output_tokens": "INTEGER",
    "model_requests": "INTEGER",
    "tool_calls": "INTEGER",
    "tool_errors": "INTEGER",
    "duration_ms": "INTEGER",
    "first_action_ms": "INTEGER",      # time until the agent's first event
    "cost_source": "TEXT",             # where cost_cents came from, see Backend.cost_source
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str):
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._tx() as c:
            c.executescript(SCHEMA)
            have = {r["name"] for r in c.execute("PRAGMA table_info(runs)")}
            for col, decl in RUN_COLUMNS.items():
                if col not in have:
                    c.execute(f"ALTER TABLE runs ADD COLUMN {col} {decl}")

    @contextmanager
    def _tx(self):
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # -- platform settings ---------------------------------------------------
    def get_setting(self, key: str) -> str | None:
        with self._tx() as c:
            row = c.execute("SELECT value FROM platform WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self._tx() as c:
            c.execute("INSERT OR REPLACE INTO platform (key, value) VALUES (?, ?)", (key, value))

    # -- agents --------------------------------------------------------------
    def get_agent(self, team: str, name: str) -> dict | None:
        with self._tx() as c:
            row = c.execute("SELECT * FROM agents WHERE team = ? AND name = ?", (team, name)).fetchone()
        return dict(row) if row else None

    def list_agents(self, team: str | None = None) -> list[dict]:
        with self._tx() as c:
            if team:
                rows = c.execute("SELECT * FROM agents WHERE team = ? ORDER BY name", (team,)).fetchall()
            else:
                rows = c.execute("SELECT * FROM agents ORDER BY team, name").fetchall()
        return [dict(r) for r in rows]

    def upsert_agent(self, team: str, name: str, remote_id: str, version: int, spec_hash: str, spec: dict) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO agents (team, name, remote_id, version, spec_hash, spec_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (team, name) DO UPDATE SET
                     remote_id = excluded.remote_id, version = excluded.version,
                     spec_hash = excluded.spec_hash, spec_json = excluded.spec_json,
                     updated_at = excluded.updated_at""",
                (team, name, remote_id, version, spec_hash, json.dumps(spec), now_iso()),
            )

    # -- runs ----------------------------------------------------------------
    def create_run(self, run_id: str, team: str, agent: str, agent_version: int, prompt: str, budget_cents: int,
                   runtime: str | None = None, purpose: str = "run") -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO runs (id, team, agent, agent_version, status, prompt, budget_cents, created_at,
                                     runtime, purpose)
                   VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)""",
                (run_id, team, agent, agent_version, prompt, budget_cents, now_iso(), runtime, purpose),
            )

    def update_run(self, run_id: str, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._tx() as c:
            c.execute(f"UPDATE runs SET {cols} WHERE id = ?", (*fields.values(), run_id))

    def get_run(self, run_id: str) -> dict | None:
        with self._tx() as c:
            row = c.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def list_runs(self, team: str | None = None, limit: int = 50, purpose: str | None = None) -> list[dict]:
        where, args = [], []
        if team:
            where.append("team = ?")
            args.append(team)
        if purpose:
            where.append("COALESCE(purpose, 'run') = ?")
            args.append(purpose)
        sql = "SELECT * FROM runs" + (" WHERE " + " AND ".join(where) if where else "")
        with self._tx() as c:
            rows = c.execute(sql + " ORDER BY created_at DESC, rowid DESC LIMIT ?", (*args, limit)).fetchall()
        return [dict(r) for r in rows]

    def team_spend(self, team: str | None, since_iso: str, purpose: str = "run") -> tuple[int, int]:
        """Return (spent_cents, reserved_cents) for a team since a timestamp.

        Finished runs count their reported cost. Runs still in flight count
        their full session cap, so concurrent launches cannot overshoot the
        team's monthly budget. Eval runs have their own pool (purpose="eval",
        team=None for all teams), so evals never eat a team's budget.
        """
        with self._tx() as c:
            row = c.execute(
                """SELECT
                     COALESCE(SUM(CASE WHEN status IN ('queued','running') THEN 0
                                       ELSE COALESCE(cost_cents, 0) END), 0) AS spent,
                     COALESCE(SUM(CASE WHEN status IN ('queued','running') THEN budget_cents
                                       ELSE 0 END), 0) AS reserved
                   FROM runs WHERE (? IS NULL OR team = ?) AND created_at >= ?
                     AND COALESCE(purpose, 'run') = ?""",
                (team, team, since_iso, purpose),
            ).fetchone()
        return int(row["spent"]), int(row["reserved"])

    # -- run events ----------------------------------------------------------
    def append_event(self, run_id: str, event: dict) -> bool:
        """Record one session event. Returns False if it was already logged
        (events are de-duplicated by id, so stream + list backfill is safe)."""
        event_id = event.get("id") or ""
        with self._tx() as c:
            if event_id:
                exists = c.execute(
                    "SELECT 1 FROM run_events WHERE run_id = ? AND event_id = ?", (run_id, event_id)
                ).fetchone()
                if exists:
                    return False
            seq = c.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM run_events WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            c.execute(
                "INSERT INTO run_events (run_id, seq, event_id, type, payload, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, seq, event_id or f"local-{seq}", event.get("type", "unknown"), json.dumps(event), now_iso()),
            )
        return True

    def list_events(self, run_id: str) -> list[dict]:
        with self._tx() as c:
            rows = c.execute(
                "SELECT seq, event_id, type, payload, recorded_at FROM run_events WHERE run_id = ? ORDER BY seq",
                (run_id,),
            ).fetchall()
        return [
            {"seq": r["seq"], "id": r["event_id"], "type": r["type"], "recorded_at": r["recorded_at"],
             "payload": json.loads(r["payload"])}
            for r in rows
        ]

    # -- platform decisions --------------------------------------------------
    def log_decision(self, kind: str, team: str | None = None, agent: str | None = None,
                     run_id: str | None = None, **detail) -> None:
        """Record something the platform refused or blocked, so it shows up in
        the audit log next to the runs that did happen."""
        with self._tx() as c:
            c.execute(
                "INSERT INTO platform_events (at, kind, team, agent, run_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
                (now_iso(), kind, team, agent, run_id, json.dumps(detail)),
            )

    def list_decisions(self, team: str | None = None, kind: str | None = None, limit: int = 100) -> list[dict]:
        where, args = [], []
        if team:
            where.append("team = ?")
            args.append(team)
        if kind:
            where.append("kind = ?")
            args.append(kind)
        sql = "SELECT * FROM platform_events" + (" WHERE " + " AND ".join(where) if where else "")
        with self._tx() as c:
            rows = c.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]

    # -- evals ---------------------------------------------------------------
    def create_eval_run(self, eval_id: str, suite: str, agent: str, agent_version: int | None, runtime: str,
                        reps: int, label: str | None) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO eval_runs (id, suite, agent, agent_version, runtime, label, reps, started_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (eval_id, suite, agent, agent_version, runtime, label, reps, now_iso()),
            )

    def finish_eval_run(self, eval_id: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE eval_runs SET finished_at = ? WHERE id = ?", (now_iso(), eval_id))

    def add_eval_result(self, eval_id: str, case_id: str, rep: int, run_id: str | None, passed: bool,
                        checks: list[dict], tags: list[str]) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO eval_results VALUES (?, ?, ?, ?, ?, ?, ?)",
                (eval_id, case_id, rep, run_id, int(passed), json.dumps(checks), json.dumps(tags)),
            )

    def list_eval_runs(self, suite: str | None = None, limit: int = 100) -> list[dict]:
        with self._tx() as c:
            rows = c.execute(
                "SELECT * FROM eval_runs WHERE (? IS NULL OR suite = ?) ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (suite, suite, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_eval_run(self, eval_id: str) -> dict | None:
        with self._tx() as c:
            row = c.execute("SELECT * FROM eval_runs WHERE id = ?", (eval_id,)).fetchone()
        return dict(row) if row else None

    def list_eval_results(self, eval_id: str) -> list[dict]:
        """Each result with its run's cost, time and tokens joined in."""
        with self._tx() as c:
            rows = c.execute(
                """SELECT x.*, r.status, r.cost_cents, r.duration_ms, r.input_tokens, r.output_tokens, r.output
                   FROM eval_results x LEFT JOIN runs r ON r.id = x.run_id
                   WHERE x.eval_id = ? ORDER BY x.case_id, x.rep""",
                (eval_id,),
            ).fetchall()
        return [{**dict(r), "passed": bool(r["passed"]), "checks": json.loads(r["checks"]),
                 "tags": json.loads(r["tags"])} for r in rows]

    def custom_tool_usage(self, since_iso: str) -> dict[str, dict[str, int]]:
        """{tool name: {calling team: calls}} from `agent.custom_tool_use` events."""
        with self._tx() as c:
            rows = c.execute(
                """SELECT r.team, json_extract(e.payload, '$.name') AS tool, COUNT(*) AS n
                   FROM run_events e JOIN runs r ON r.id = e.run_id
                   WHERE e.type = 'agent.custom_tool_use' AND r.created_at >= ?
                   GROUP BY r.team, tool""",
                (since_iso,),
            ).fetchall()
        usage: dict[str, dict[str, int]] = {}
        for r in rows:
            usage.setdefault(r["tool"], {})[r["team"]] = r["n"]
        return usage
