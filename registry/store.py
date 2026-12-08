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
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._tx() as c:
            c.executescript(SCHEMA)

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
    def create_run(self, run_id: str, team: str, agent: str, agent_version: int, prompt: str, budget_cents: int) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO runs (id, team, agent, agent_version, status, prompt, budget_cents, created_at)
                   VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)""",
                (run_id, team, agent, agent_version, prompt, budget_cents, now_iso()),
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

    def list_runs(self, team: str | None = None, limit: int = 50) -> list[dict]:
        with self._tx() as c:
            if team:
                rows = c.execute(
                    "SELECT * FROM runs WHERE team = ? ORDER BY created_at DESC LIMIT ?", (team, limit)
                ).fetchall()
            else:
                rows = c.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def team_spend(self, team: str, since_iso: str) -> tuple[int, int]:
        """Return (spent_cents, reserved_cents) for a team since a timestamp.

        Finished runs count their reported cost. Runs still in flight count
        their full session cap, so concurrent launches cannot overshoot the
        team's monthly budget.
        """
        with self._tx() as c:
            row = c.execute(
                """SELECT
                     COALESCE(SUM(CASE WHEN status IN ('queued','running') THEN 0
                                       ELSE COALESCE(cost_cents, 0) END), 0) AS spent,
                     COALESCE(SUM(CASE WHEN status IN ('queued','running') THEN budget_cents
                                       ELSE 0 END), 0) AS reserved
                   FROM runs WHERE team = ? AND created_at >= ?""",
                (team, since_iso),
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
