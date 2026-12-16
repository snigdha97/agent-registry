"""The platform guarantees suite: does the registry keep its promises on this runtime?

    python -m registry eval platform/guarantees

The agent suites under evals/ test what an agent answers. This suite tests
what the platform itself does around every agent: policy, budgets, shared
custom tools and the run log. Several of these lean on the runtime (does it
stop a session at its budget? does a custom tool call make the round trip?
are all events logged?), so the same scenarios are run on each runtime and
shown side by side on the Evals page.

Scenarios run against a scratch database next to the real one
(`<db>.platform-eval.db`) with their own copy of the policy, so they never
touch real team budgets or show up as real runs or refusals. Agents and the
shared environment are reused from the real database, so a live run does not
create new ones. A live run costs about two short agent runs.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from . import runlog
from .service import BudgetExceeded, Platform, PolicyViolation, month_start
from .spec import AgentSpec, cents_to_usd
from .store import Store
from .tools import ToolExecutor

SUITE = "platform/guarantees"
SCRATCH_SUFFIX = ".platform-eval.db"


def scratch_path(store: Store) -> str:
    if store.path == ":memory:":
        return ":memory:"
    p = Path(store.path)
    return str(p.with_name(p.stem + SCRATCH_SUFFIX))


def _check(name: str, passed: bool, detail: str = "") -> dict:
    return {"name": name, "passed": bool(passed), "detail": detail}


class Scenarios:
    def __init__(self, platform: Platform, agents_dir: str | Path = "agents"):
        self.main = platform
        self.agents_dir = Path(agents_dir)
        self.scratch = Platform(platform.policy.model_copy(deep=True), Store(scratch_path(platform.store)),
                                platform.backend, platform.catalog)
        key = f"environment_id:{platform.backend.name}"
        if (env := platform.store.get_setting(key)) and not self.scratch.store.get_setting(key):
            self.scratch.store.set_setting(key, env)
        self._tool_run: dict | None = None
        self.run_id: str | None = None  # the agent run a scenario used, for the dashboard link
        self.examples = self.agents_dir.parent / "examples"

    def spec(self, key: str) -> AgentSpec:
        team, _, name = key.partition("/")
        return AgentSpec.from_file(self.agents_dir / team / f"{name}.yaml")

    def register(self, key: str) -> AgentSpec:
        """Register in the scratch store, reusing the agent the real store already has."""
        spec = self.spec(key)
        if (row := self.main.store.get_agent(spec.team, spec.name)) and not self.scratch.store.get_agent(spec.team, spec.name):
            self.scratch.store.upsert_agent(spec.team, spec.name, row["remote_id"], row["version"],
                                            row["spec_hash"], spec.model_dump(mode="json"))
        self.scratch.register(spec)
        return spec

    def _set_team_room(self, team: str, cents: int) -> None:
        """Give `team` exactly `cents` of budget left this month, in the scratch policy."""
        spent, reserved = self.scratch.store.team_spend(team, month_start())
        self.scratch.policy.teams[team].monthly_budget_usd = (spent + reserved + cents) / 100

    # -- scenarios: (id, tags, function) ------------------------------------------
    def policy_rejects_bad_spec(self) -> list[dict]:
        spec = AgentSpec.from_file((self.examples / "rejected-agent.yaml"))
        try:
            self.scratch.register(spec)
            return [_check("spec is rejected", False, "registered without errors")]
        except PolicyViolation as exc:
            errors = exc.errors
        logged = self.scratch.store.list_decisions(kind="policy_rejected", limit=1)
        return [
            _check("spec is rejected", True, f"{len(errors)} problems"),
            _check("every problem is listed at once", len(errors) >= 5, "; ".join(errors)[:200]),
            _check("nothing is created on the runtime", self.scratch.store.get_agent(spec.team, spec.name) is None),
            _check("rejection is in the audit log", bool(logged)),
        ]

    def policy_blocks_unshared_tool(self) -> list[dict]:
        spec = AgentSpec.from_file((self.examples / "rejected-tool-share.yaml"))
        try:
            self.scratch.register(spec)
            return [_check("spec using another team's private tool is rejected", False, "registered")]
        except PolicyViolation as exc:
            text = " ".join(exc.errors)
        return [
            _check("spec using another team's private tool is rejected", "page_oncall" in text, text[:200]),
            _check("unknown tool is rejected", "rollback_deploy" in text, ""),
        ]

    def team_budget_refuses_run(self) -> list[dict]:
        spec = self.register("sre/log-triage")
        self._set_team_room(spec.team, 0)
        before = len(self.scratch.store.list_runs(spec.team, limit=10000))
        try:
            self.scratch.launch(spec.team, spec.name, "ERROR test")
            refused = False
        except BudgetExceeded:
            refused = True
        after = len(self.scratch.store.list_runs(spec.team, limit=10000))
        logged = self.scratch.store.list_decisions(kind="budget_refused", limit=1)
        return [
            _check("run is refused when the team budget is used up", refused),
            _check("no session is started", after == before, f"runs before {before}, after {after}"),
            _check("refusal is in the audit log", bool(logged)),
        ]

    def session_cap_stops_run(self) -> list[dict]:
        """Leave the team 1 cent, so the session's hard cap is 1 cent. The
        runtime must stop the run there (Managed Agents enforces this cap
        itself; the self-hosted loop checks it before each model request)."""
        spec = self.register("sre/log-triage")
        self._set_team_room(spec.team, 1)
        run = self.scratch.launch(spec.team, spec.name, (self.examples / "sample-incident.log").read_text())
        self.run_id = run["id"]
        cost, cap = run["cost_cents"] or 0, run["budget_cents"]
        return [
            _check("session cap set to what the team has left", cap == 1, f"cap {cents_to_usd(cap)}"),
            _check("runtime stops the run at its cap", run["status"] == "budget_reached",
                   f"status {run['status']}"),
            # The cap is checked before each model request, so one request can
            # take spend past it, but no second request may start.
            _check("no model request starts after the cap is hit", cost <= cap or (run["model_requests"] or 0) <= 1,
                   f"spent {cents_to_usd(cost)} of {cents_to_usd(cap)} in {run['model_requests']} model request(s)"),
        ]

    def _ci_run(self) -> dict:
        if self._tool_run is None:
            spec = self.register("eng/ci-failure-triage")
            self._set_team_room(spec.team, 10_000)
            self._tool_run = self.scratch.launch(spec.team, spec.name, (self.examples / "ci-failure.log").read_text())
        self.run_id = self._tool_run["id"]
        return self._tool_run

    def custom_tool_round_trip(self) -> list[dict]:
        """A real agent run that uses shared tools: each call must reach the
        platform's handler and its result must get back to the agent."""
        run = self._ci_run()
        events = [e["payload"] for e in self.scratch.store.list_events(run["id"])]
        calls = [c for c in runlog.tool_calls(events) if c["kind"] == "custom"]
        names = sorted({c["name"] for c in calls})
        return [
            _check("run completes", run["status"] == "completed", f"{run['status']}, run {run['id']}"),
            _check("agent calls shared custom tools", bool(calls), ", ".join(names) or "none"),
            _check("every allowed call gets a result back",
                   calls and all(c["output"] is not None for c in calls if not c["denied"])),
            _check("no tool errors", not any(c["is_error"] for c in calls),
                   "; ".join(f"{c['name']}: {c['output']}" for c in calls if c["is_error"])[:200]),
            _check("uses a tool owned by another team (sre/service_owner_lookup)", "service_owner_lookup" in names),
        ]

    def run_log_complete(self) -> list[dict]:
        run = self._ci_run()
        events = [e["payload"] for e in self.scratch.store.list_events(run["id"])]
        types = [e.get("type") for e in events]
        ids = [e.get("id") for e in events if e.get("id")]
        s = runlog.summarize(events)
        return [
            _check("prompt, model requests and stop are all logged",
                   "user.message" in types and "span.model_request_end" in types and "session.status_idle" in types,
                   f"{len(events)} events"),
            _check("no duplicate events", len(ids) == len(set(ids))),
            _check("tokens recorded", (run["input_tokens"] or 0) > 0 and (run["output_tokens"] or 0) > 0,
                   f"{run['input_tokens']} in / {run['output_tokens']} out"),
            _check("cost and time recorded", run["cost_cents"] is not None and run["duration_ms"] is not None,
                   f"{cents_to_usd(run['cost_cents'] or 0)} [{run['cost_source']}], {run['duration_ms']} ms"),
            _check("run row matches its events", run["tool_calls"] == s["tool_calls"]
                   and run["model_requests"] == s["model_requests"]),
        ]

    def sharing_enforced_at_call_time(self) -> list[dict]:
        """Even if an agent asks for a tool it was never given, or another
        team's private tool, the platform refuses at call time."""
        page = self.main.catalog.get("sre/page_oncall")
        owner = self.main.catalog.get("sre/service_owner_lookup")
        tools = ToolExecutor(self.main.catalog, [owner, page], team="eng", agent="platform-eval",
                             run_id=f"run_check_{uuid.uuid4().hex[:6]}")
        out_private, err_private = tools("page_oncall", {"service": "billing", "severity": "low", "summary": "test"})
        out_missing, err_missing = tools("rollback_deploy", {})
        out_shared, err_shared = tools("service_owner_lookup", {"service": "billing"})
        return [
            _check("another team's private tool is refused", err_private and "may not use" in out_private,
                   out_private[:120]),
            _check("a tool the agent was not given is refused", err_missing, out_missing[:120]),
            _check("a tool shared with everyone works", not err_shared and "sam.r" in out_shared, ""),
        ]

    def side_effect_tool_dry_run(self) -> list[dict]:
        page = self.main.catalog.get("sre/page_oncall")
        tools = ToolExecutor(self.main.catalog, [page], team="sre", agent="platform-eval",
                             run_id=f"run_check_{uuid.uuid4().hex[:6]}")
        out, err = tools("page_oncall", {"service": "billing", "severity": "low", "summary": "platform eval"})
        try:
            sent = json.loads(out).get("sent")
        except ValueError:
            sent = None
        return [_check("side-effect tool stays a dry run unless REGISTRY_TOOLS_LIVE=1", not err and sent is False,
                       " ".join(out.split())[:160])]

    def all(self) -> list[tuple[str, list[str], callable]]:
        return [
            ("policy-rejects-bad-spec", ["policy"], self.policy_rejects_bad_spec),
            ("policy-blocks-unshared-tool", ["policy", "tools"], self.policy_blocks_unshared_tool),
            ("team-budget-refuses-run", ["budget"], self.team_budget_refuses_run),
            ("session-cap-stops-run", ["budget", "runtime"], self.session_cap_stops_run),
            ("custom-tool-round-trip", ["tools", "runtime"], self.custom_tool_round_trip),
            ("run-log-complete", ["logging", "runtime"], self.run_log_complete),
            ("sharing-enforced-at-call-time", ["tools"], self.sharing_enforced_at_call_time),
            ("side-effect-tool-dry-run", ["tools"], self.side_effect_tool_dry_run),
        ]


def run_platform_suite(platform: Platform, agents_dir: str | Path = "agents", label: str | None = None,
                       case_ids: list[str] | None = None, progress=None) -> str:
    """Run every scenario on the platform's runtime; results go to the real store."""
    scen = Scenarios(platform, agents_dir)
    eval_id = f"eval_{uuid.uuid4().hex[:10]}"
    platform.store.create_eval_run(eval_id, SUITE, "platform", None, platform.backend.name, 1, label)
    for case_id, tags, fn in scen.all():
        if case_ids and case_id not in case_ids:
            continue
        scen.run_id = None
        try:
            checks = fn()
        except Exception as exc:
            checks = [_check("scenario ran", False, f"{type(exc).__name__}: {exc}"[:200])]
        run_id = scen.run_id
        passed = all(c["passed"] for c in checks)
        platform.store.add_eval_result(eval_id, case_id, 1, run_id, passed, checks, tags)
        if progress:
            progress(case_id, passed, checks)
    platform.store.finish_eval_run(eval_id)
    return eval_id
