"""Run the same agent and prompt on several backends and compare the runs.

    python -m registry compare sre/log-triage --prompt-file examples/sample-incident.log
    python -m registry compare --all          # every sample agent, both runtimes

Each backend gets its own database, so the comparison never mixes state.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from .service import Platform
from .spec import AgentSpec, Policy
from .store import Store

SAMPLES = {
    "sre/log-triage": "examples/sample-incident.log",
    "growth/weekly-metrics": "examples/weekly-metrics.csv",
    "eng/code-review": "examples/code-review.diff",
    "eng/ci-failure-triage": "examples/ci-failure.log",
    "eng/dependency-upgrade-review": "examples/dependency-update.diff",
}


@dataclass
class RunMetrics:
    backend: str
    agent: str
    status: str
    wall_s: float
    first_action_s: float | None
    model_requests: int
    tool_calls: int
    input_tokens: int
    output_tokens: int
    cost_cents: int
    budget_cents: int
    output: str


class _Timed:
    """Wraps a backend to time the run and note when the agent first acts."""

    def __init__(self, backend):
        self._b = backend
        self.name = backend.name
        self.first_action_s: float | None = None
        self.wall_s = 0.0

    def __getattr__(self, attr):
        return getattr(self._b, attr)

    def run(self, session_id, prompt, on_event, max_seconds, tools=None):
        start = time.monotonic()

        def timed(event):
            if self.first_action_s is None and event.get("type", "").startswith("agent."):
                self.first_action_s = time.monotonic() - start
            on_event(event)

        try:
            return self._b.run(session_id, prompt, timed, max_seconds, tools=tools)
        finally:
            self.wall_s = time.monotonic() - start


def run_one(policy: Policy, backend, db_path: str, spec: AgentSpec, prompt: str) -> RunMetrics:
    timed = _Timed(backend)
    platform = Platform(policy, Store(db_path), timed)
    platform.register(spec)
    run = platform.launch(spec.team, spec.name, prompt)
    events = [e["payload"] for e in platform.store.list_events(run["id"])]
    usage = [e.get("model_usage", {}) for e in events if e.get("type") == "span.model_request_end"]
    return RunMetrics(
        backend=backend.name,
        agent=spec.key,
        status=run["status"],
        wall_s=timed.wall_s,
        first_action_s=timed.first_action_s,
        model_requests=len(usage),
        tool_calls=sum(1 for e in events if e.get("type") in ("agent.tool_use", "agent.mcp_tool_use")),
        input_tokens=sum(u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                         + u.get("cache_creation_input_tokens", 0) for u in usage),
        output_tokens=sum(u.get("output_tokens", 0) for u in usage),
        cost_cents=run["cost_cents"] or 0,
        budget_cents=run["budget_cents"],
        output=run["output"] or run["error"] or "",
    )


def to_markdown(results: list[RunMetrics]) -> str:
    head = ("| Agent | Backend | Status | Wall time | First action | Model requests | Tool calls "
            "| Tokens in / out | Cost / cap |\n|---|---|---|---|---|---|---|---|---|\n")
    rows = []
    for r in results:
        first = f"{r.first_action_s:.1f}s" if r.first_action_s is not None else "-"
        rows.append(
            f"| {r.agent} | {r.backend} | {r.status} | {r.wall_s:.1f}s | {first} | {r.model_requests} "
            f"| {r.tool_calls} | {r.input_tokens:,} / {r.output_tokens:,} "
            f"| ${r.cost_cents / 100:.2f} / ${r.budget_cents / 100:.2f} |"
        )
    outputs = "\n\n".join(f"### {r.agent} on {r.backend}\n\n```\n{r.output.strip()}\n```" for r in results)
    return head + "\n".join(rows) + "\n\n" + outputs + "\n"


def make_backend(name: str):
    from .backends import FakeBackend, ManagedAgentsBackend
    from .selfhosted import SelfHostedBackend

    return {"managed-agents": ManagedAgentsBackend, "self-hosted": SelfHostedBackend,
            "fake": FakeBackend}[name]()


def compare(policy: Policy, agents_dir: Path, jobs: list[tuple[str, str]], backends: list[str],
            db_dir: Path) -> list[RunMetrics]:
    results = []
    db_dir.mkdir(parents=True, exist_ok=True)
    for name in backends:
        backend = make_backend(name)
        for agent_key, prompt in jobs:
            team, _, agent = agent_key.partition("/")
            spec = AgentSpec.from_file(agents_dir / team / f"{agent}.yaml")
            results.append(run_one(policy, backend, str(db_dir / f"compare-{name}.db"), spec, prompt))
    return results
