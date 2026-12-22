"""Agent specs (what teams submit) and platform policy (what the platform allows)."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

Effort = Literal["low", "medium", "high", "xhigh", "max"]


def usd_to_cents(value: float | Decimal | str) -> int:
    """Convert a dollar amount to integer cents without float drift."""
    return int((Decimal(str(value)) * 100).to_integral_value())


def cents_to_usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


class McpServer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    url: str


class Outcome(BaseModel):
    """What "done" looks like. Managed Agents' built-in grader checks the
    agent's finished file against the rubric, and sends it back to revise
    until it passes or max_iterations is used up."""

    model_config = ConfigDict(extra="forbid")

    rubric: str = Field(min_length=1)
    max_iterations: int = Field(default=3, ge=1, le=20)  # Managed Agents' own default and limit


class AgentSpec(BaseModel):
    """One team-owned agent, as written in agents/<team>/<name>.yaml.

    Shape checks live here; platform rules (allowed models, tools, budgets)
    live in registry.policy so they can change without touching teams' files.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    team: str
    model: str
    system: str = ""
    description: str = ""
    effort: Effort | None = None
    tools: list[str] = Field(default_factory=list)
    mcp_servers: list[McpServer] = Field(default_factory=list)
    # Shared custom tools from the tools/ catalog, by "<owner team>/<tool name>".
    custom_tools: list[str] = Field(default_factory=list)
    run_budget_usd: Decimal | None = None
    outcome: Outcome | None = None

    @property
    def key(self) -> str:
        return f"{self.team}/{self.name}"

    def spec_hash(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()[:16]

    @classmethod
    def from_file(cls, path: str | Path) -> "AgentSpec":
        return cls.model_validate(yaml.safe_load(Path(path).read_text()))


class Limits(BaseModel):
    max_system_prompt_chars: int = 20000
    max_mcp_servers: int = 5
    max_custom_tools: int = 10
    max_run_budget_usd: Decimal = Decimal("5")
    default_run_budget_usd: Decimal = Decimal("1")
    max_run_minutes: int = 30


class TeamPolicy(BaseModel):
    monthly_budget_usd: Decimal


class EnvironmentPolicy(BaseModel):
    name: str = "agent-platform-shared"
    networking: dict = Field(default_factory=lambda: {"type": "limited"})


class Policy(BaseModel):
    allowed_models: list[str]
    allowed_tools: list[str]
    allowed_mcp_hosts: list[str] = Field(default_factory=list)
    limits: Limits = Field(default_factory=Limits)
    environment: EnvironmentPolicy = Field(default_factory=EnvironmentPolicy)
    teams: dict[str, TeamPolicy]
    # One monthly pool for every eval run (registry eval), across teams, so
    # evaluating an agent never uses up the owning team's budget.
    eval_monthly_budget_usd: Decimal = Decimal("10")

    @classmethod
    def from_file(cls, path: str | Path) -> "Policy":
        return cls.model_validate(yaml.safe_load(Path(path).read_text()))
