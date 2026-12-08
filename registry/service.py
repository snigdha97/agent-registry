"""The platform service: register agents and launch runs under team budgets.

This is the layer both the HTTP API and the CLI call. It owns the three
platform guarantees:

1. Policy: nothing reaches Managed Agents unless it passes registry.policy.
2. Budgets: every run gets a hard Managed Agents session budget, sized so the
   team can never exceed its monthly cap, even with runs in flight.
3. Run log: every session event is recorded against the run that caused it.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import policy as policy_rules
from .backends import Backend, FakeBackend, ManagedAgentsBackend
from .spec import AgentSpec, Policy, usd_to_cents
from .store import Store, now_iso
from .tools import ToolCatalog, ToolExecutor


class PolicyViolation(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


class NotFound(Exception):
    pass


class BudgetExceeded(Exception):
    pass


@dataclass
class RegisterResult:
    key: str
    remote_id: str
    version: int
    action: str  # created | updated | unchanged


def month_start(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")


def anthropic_config_dir() -> Path:
    if os.environ.get("ANTHROPIC_CONFIG_DIR"):
        return Path(os.environ["ANTHROPIC_CONFIG_DIR"])
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "Anthropic"
    return Path.home() / ".config" / "anthropic"


def has_claude_credentials() -> bool:
    """True if the Anthropic SDK will find credentials: an API key or token in
    the environment, workload identity federation, or a profile saved by
    `ant auth login` (which the SDK reads from disk with no env var set)."""
    if any(os.environ.get(v) for v in (
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_FEDERATION_RULE_ID",
    )):
        return True
    creds = anthropic_config_dir() / "credentials"
    return creds.is_dir() and any(creds.glob("*.json"))


def backend_from_env() -> Backend:
    """REGISTRY_BACKEND=managed-agents|self-hosted|fake. Defaults to Managed
    Agents when Claude credentials are available (API key or `ant auth
    login`), otherwise the offline fake."""
    choice = os.environ.get("REGISTRY_BACKEND")
    if choice is None:
        choice = "managed-agents" if has_claude_credentials() else "fake"
    if choice == "fake":
        return FakeBackend()
    if choice == "managed-agents":
        return ManagedAgentsBackend()
    if choice == "self-hosted":
        from .selfhosted import SelfHostedBackend

        return SelfHostedBackend()
    raise ValueError(f"unknown REGISTRY_BACKEND '{choice}'")


class Platform:
    def __init__(self, policy: Policy, store: Store, backend: Backend, catalog: ToolCatalog | None = None):
        self.policy = policy
        self.store = store
        self.backend = backend
        self.catalog = catalog if catalog is not None else ToolCatalog.from_dir()
        self._launch_lock = threading.Lock()

    @classmethod
    def from_env(cls) -> "Platform":
        policy = Policy.from_file(os.environ.get("REGISTRY_POLICY", "config/policy.yaml"))
        backend = backend_from_env()
        # One database per backend, so fake IDs never leak into real calls.
        store = Store(os.environ.get("REGISTRY_DB", f"registry-{backend.name}.db"))
        return cls(policy, store, backend)

    # -- environment ---------------------------------------------------------
    def environment_id(self) -> str:
        """One shared sandbox environment, created once and reused."""
        key = f"environment_id:{self.backend.name}"
        env_id = self.store.get_setting(key)
        if env_id is None:
            env = self.policy.environment
            env_id = self.backend.ensure_environment(env.name, env.networking)
            self.store.set_setting(key, env_id)
        return env_id

    # -- registry ------------------------------------------------------------
    def validate(self, spec: AgentSpec) -> list[str]:
        return policy_rules.validate(spec, self.policy, self.catalog)

    def register(self, spec: AgentSpec) -> RegisterResult:
        errors = self.validate(spec)
        if errors:
            raise PolicyViolation(errors)

        payload = policy_rules.to_agent_payload(spec, self.catalog)
        existing = self.store.get_agent(spec.team, spec.name)
        # Include the shared tools' definitions, so a change to a tool another
        # team owns re-versions this agent on the next apply.
        spec_hash = spec.spec_hash()
        if spec.custom_tools:
            tools_json = json.dumps([t for t in payload["tools"] if t["type"] == "custom"], sort_keys=True)
            spec_hash = hashlib.sha256((spec_hash + tools_json).encode()).hexdigest()[:16]

        if existing and existing["spec_hash"] == spec_hash:
            return RegisterResult(spec.key, existing["remote_id"], existing["version"], "unchanged")

        if existing:
            remote_id, version = self.backend.update_agent(existing["remote_id"], payload)
            action = "updated"
        else:
            create_payload = {k: v for k, v in payload.items() if v is not None}
            remote_id, version = self.backend.create_agent(create_payload)
            action = "created"

        self.store.upsert_agent(spec.team, spec.name, remote_id, version, spec_hash, spec.model_dump(mode="json"))
        return RegisterResult(spec.key, remote_id, version, action)

    def register_dir(self, directory: str | Path) -> list[tuple[Path, RegisterResult | PolicyViolation]]:
        results = []
        for path in sorted(Path(directory).rglob("*.yaml")):
            spec = AgentSpec.from_file(path)
            try:
                results.append((path, self.register(spec)))
            except PolicyViolation as exc:
                results.append((path, exc))
        return results

    # -- budgets -------------------------------------------------------------
    def team_budget(self, team: str) -> dict:
        if team not in self.policy.teams:
            raise NotFound(f"unknown team '{team}'")
        monthly = usd_to_cents(self.policy.teams[team].monthly_budget_usd)
        spent, reserved = self.store.team_spend(team, month_start())
        return {
            "team": team,
            "monthly_cents": monthly,
            "spent_cents": spent,
            "reserved_cents": reserved,
            "remaining_cents": max(monthly - spent - reserved, 0),
        }

    # -- runs ----------------------------------------------------------------
    def create_run(self, team: str, name: str, prompt: str) -> dict:
        """Admit a run: check budget, reserve its cap, open the session.
        Fast; the agent itself runs in execute_run()."""
        agent = self.store.get_agent(team, name)
        if agent is None:
            raise NotFound(f"agent '{team}/{name}' is not registered")
        spec = AgentSpec.model_validate_json(agent["spec_json"])

        with self._launch_lock:  # check-and-reserve must be atomic
            budget = self.team_budget(team)
            cap = min(policy_rules.run_budget_cents(spec, self.policy), budget["remaining_cents"])
            if cap <= 0:
                raise BudgetExceeded(
                    f"team '{team}' has no budget left this month "
                    f"(spent {budget['spent_cents']}c + reserved {budget['reserved_cents']}c "
                    f"of {budget['monthly_cents']}c)"
                )
            run_id = f"run_{uuid.uuid4().hex[:12]}"
            self.store.create_run(run_id, team, name, agent["version"], prompt, cap)

        try:
            session_id = self.backend.start_session(
                agent_id=agent["remote_id"],
                version=agent["version"],
                environment_id=self.environment_id(),
                budget_cents=cap,
                title=f"{team}/{name} {run_id}",
                metadata={"team": team, "agent": name, "run_id": run_id},
            )
        except Exception as exc:  # release the reservation
            self.store.update_run(run_id, status="failed", error=str(exc), cost_cents=0, finished_at=now_iso())
            raise
        self.store.update_run(run_id, session_id=session_id)
        return self.store.get_run(run_id)

    def execute_run(self, run_id: str) -> dict:
        run = self.store.get_run(run_id)
        if run is None:
            raise NotFound(run_id)
        session_id = run["session_id"]
        self.store.update_run(run_id, status="running")
        tools = self.tool_executor(run)
        texts: list[str] = []

        def on_event(event: dict) -> None:
            self.store.append_event(run_id, event)
            if event.get("type") == "agent.message":
                texts.extend(b.get("text", "") for b in event.get("content", []) if b.get("type") == "text")

        try:
            stop_reason = self.backend.run(
                session_id, run["prompt"], on_event, max_seconds=self.policy.limits.max_run_minutes * 60,
                tools=tools,
            )
            # Backfill anything the stream missed (dropped connection etc.);
            # the store de-duplicates by event id.
            for event in self.backend.list_events(session_id):
                self.store.append_event(run_id, event)
            cost, _usage = self.backend.session_cost(session_id)
            status = "budget_reached" if stop_reason == "budget_reached" else (
                "completed" if stop_reason == "end_turn" else "failed")
            self.store.update_run(
                run_id, status=status, stop_reason=stop_reason, cost_cents=cost,
                output="\n".join(texts).strip() or None, finished_at=now_iso(),
            )
        except Exception as exc:
            # Charge whatever the session actually used, if we can find out.
            try:
                cost, _ = self.backend.session_cost(session_id)
            except Exception:
                cost = run["budget_cents"]  # unknown: assume the worst
            self.store.update_run(run_id, status="failed", error=str(exc), cost_cents=cost, finished_at=now_iso())
        return self.store.get_run(run_id)

    def tool_executor(self, run: dict) -> ToolExecutor | None:
        """The custom tools this run's agent may call, bound to its team and run."""
        agent = self.store.get_agent(run["team"], run["agent"])
        spec = AgentSpec.model_validate_json(agent["spec_json"])
        if not spec.custom_tools:
            return None
        specs = [t for t in (self.catalog.get(ref) for ref in spec.custom_tools) if t is not None]
        return ToolExecutor(self.catalog, specs, team=spec.team, agent=spec.name, run_id=run["id"],
                            services=self.tool_services())

    def tool_services(self) -> dict:
        """Platform lookups handed to tool handlers (see ToolContext.services)."""
        return {"team_budget": self.team_budget, "policy": lambda: self.policy, "catalog": lambda: self.catalog}

    def tool_usage(self, since_iso: str | None = None) -> dict[str, dict[str, int]]:
        """Custom tool calls per tool name, split by calling team, since the
        start of the month. Read from the run log, so nothing extra is stored."""
        return self.store.custom_tool_usage(since_iso or month_start())

    def launch(self, team: str, name: str, prompt: str) -> dict:
        """create_run + execute_run, synchronously (used by the CLI)."""
        run = self.create_run(team, name, prompt)
        return self.execute_run(run["id"])
