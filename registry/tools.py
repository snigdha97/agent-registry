"""Shared custom tools: one team writes a tool, other teams' agents reuse it.

A custom tool on Managed Agents is a schema the agent sees plus code that
*your* side runs. When the agent calls it, the session emits
`agent.custom_tool_use` and goes idle; the platform runs the handler and
answers with `user.custom_tool_result`. The handler runs here, in the
platform process, so it can use internal APIs and credentials that never
enter the agent's sandbox.

Layout of the shared catalog (one folder per owning team):

    tools/<owner>/<tool_name>.yaml   definition + who may use it
    tools/<owner>/<tool_name>.py     `def handle(input: dict, ctx: ToolContext) -> str | dict`

Agents opt in by reference in their spec: `custom_tools: [sre/service_owner_lookup]`.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml
from pydantic import BaseModel, ConfigDict, Field

DEFAULT_TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
BUILTIN_NAMES = {"bash", "read", "write", "edit", "glob", "grep", "web_fetch", "web_search"}
RESERVED_PREFIXES = ("mcp__", "ant__")
MAX_RESULT_CHARS = 20_000


class ToolSpec(BaseModel):
    """One shared tool, as written in tools/<owner>/<name>.yaml."""

    model_config = ConfigDict(extra="forbid")

    name: str
    owner: str
    description: str
    input_schema: dict
    # Teams whose agents may use this tool. "*" means every onboarded team.
    shared_with: list[str] = Field(default_factory=list)
    # True if a call changes something outside the platform (pages a human,
    # writes a ticket). Such tools can't be shared with "*" and run in dry-run
    # mode unless REGISTRY_TOOLS_LIVE=1.
    side_effects: bool = False
    # Used by the offline fake backend when it has nothing better to send.
    example_input: dict = Field(default_factory=dict)

    @property
    def ref(self) -> str:
        return f"{self.owner}/{self.name}"

    def usable_by(self, team: str) -> bool:
        return team == self.owner or "*" in self.shared_with or team in self.shared_with

    def to_payload(self) -> dict:
        """The `custom` tool entry for client.beta.agents.create / update."""
        return {"type": "custom", "name": self.name, "description": self.description.strip(),
                "input_schema": self.input_schema}


@dataclass
class ToolContext:
    """What a handler knows about the call. Handlers can use it for audit,
    per-team rate limits, or to refuse callers they don't trust."""

    tool: str
    caller_team: str
    caller_agent: str
    run_id: str
    dry_run: bool
    data_dir: Path
    # Platform lookups a handler may use, e.g. "team_budget": team -> budget
    # dict. Empty when a tool is called outside a running platform.
    services: dict[str, Callable] = field(default_factory=dict)


Handler = Callable[[dict, ToolContext], Any]


@dataclass
class ToolCatalog:
    root: Path
    specs: dict[str, ToolSpec] = field(default_factory=dict)  # by ref "owner/name"
    load_errors: list[str] = field(default_factory=list)

    @classmethod
    def from_dir(cls, root: str | Path | None = None) -> "ToolCatalog":
        root = Path(root or os.environ.get("REGISTRY_TOOLS_DIR") or DEFAULT_TOOLS_DIR)
        catalog = cls(root)
        if not root.is_dir():
            return catalog
        for path in sorted(root.glob("*/*.yaml")):
            try:
                spec = ToolSpec.model_validate(yaml.safe_load(path.read_text()))
            except Exception as exc:  # bad YAML / shape: report, don't crash the platform
                catalog.load_errors.append(f"{path}: {exc}")
                continue
            if spec.owner != path.parent.name or spec.name != path.stem:
                catalog.load_errors.append(
                    f"{path}: must live at tools/{spec.owner}/{spec.name}.yaml (owner and name match the path)")
                continue
            catalog.specs[spec.ref] = spec
        return catalog

    def get(self, ref: str) -> ToolSpec | None:
        return self.specs.get(ref)

    def handler(self, spec: ToolSpec) -> Handler:
        path = self.root / spec.owner / f"{spec.name}.py"
        mod_name = f"_registry_tool_{spec.owner}_{spec.name}"
        module_spec = importlib.util.spec_from_file_location(mod_name, path)
        if module_spec is None or not path.exists():
            raise FileNotFoundError(f"handler file {path} is missing")
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        return module.handle

    def validate(self, teams: set[str]) -> list[str]:
        """Catalog-wide rules, checked by `registry tools` and before registering agents."""
        errors = list(self.load_errors)
        seen: dict[str, str] = {}
        for ref, spec in self.specs.items():
            if not TOOL_NAME.match(spec.name):
                errors.append(f"{ref}: name must be snake_case, 3-64 chars")
            if spec.name in BUILTIN_NAMES or spec.name.startswith(RESERVED_PREFIXES):
                errors.append(f"{ref}: name clashes with a built-in or reserved Managed Agents tool name")
            if spec.name in seen:
                errors.append(f"{ref}: name already used by {seen[spec.name]} (tool names are global)")
            seen[spec.name] = ref
            if spec.owner not in teams:
                errors.append(f"{ref}: owner team '{spec.owner}' is not onboarded")
            for team in spec.shared_with:
                if team != "*" and team not in teams:
                    errors.append(f"{ref}: shared_with names unknown team '{team}'")
            if spec.side_effects and "*" in spec.shared_with:
                errors.append(f"{ref}: tools with side effects must list the teams they are shared with, not '*'")
            if spec.input_schema.get("type") != "object":
                errors.append(f"{ref}: input_schema must be a JSON Schema object")
            if len(spec.description.strip()) < 40:
                errors.append(f"{ref}: description is too short; say what it does, when to use it, and what it returns")
            if not (self.root / spec.owner / f"{spec.name}.py").exists():
                errors.append(f"{ref}: handler tools/{spec.owner}/{spec.name}.py is missing")
        return errors


def check_input(schema: dict, value: Any, path: str = "input") -> list[str]:
    """A small JSON Schema subset check (type, required, properties, enum,
    additionalProperties, pattern, minLength/maxLength, minimum/maximum,
    maxItems). The model usually sends valid input, but a handler
    that other teams' agents call should never trust it blindly."""
    errors: list[str] = []
    types = {"object": dict, "string": str, "integer": int, "number": (int, float),
             "boolean": bool, "array": list}
    expected = schema.get("type")
    if expected in types and (not isinstance(value, types[expected])
                              or (expected in ("integer", "number") and isinstance(value, bool))):
        return [f"{path} should be {expected}"]
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path} must be one of {schema['enum']}")
    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path} does not match {schema['pattern']}")
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{path} is shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path} is longer than {schema['maxLength']} characters")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path} must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path} must be at most {schema['maximum']}")
    if isinstance(value, list) and "maxItems" in schema and len(value) > schema["maxItems"]:
        errors.append(f"{path} has more than {schema['maxItems']} items")
    if expected == "object":
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}.{key} is required")
        for key, item in value.items():
            if key in props:
                errors.extend(check_input(props[key], item, f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}.{key} is not a known field")
    if expected == "array" and "items" in schema:
        for i, item in enumerate(value):
            errors.extend(check_input(schema["items"], item, f"{path}[{i}]"))
    return errors


@dataclass
class ToolCall:
    name: str
    input: dict
    output: str
    is_error: bool
    ms: int


class ToolExecutor:
    """Runs the custom tools one agent is allowed to use, for one run.

    Backends call it when the agent emits `agent.custom_tool_use` and send
    the result back as `user.custom_tool_result`. Unknown tools, bad input
    and handler exceptions all come back as `is_error` results, so the agent
    can recover instead of the run crashing.
    """

    def __init__(self, catalog: ToolCatalog, specs: list[ToolSpec], *, team: str, agent: str,
                 run_id: str, dry_run: bool | None = None, services: dict[str, Callable] | None = None):
        self.catalog = catalog
        self.specs = {s.name: s for s in specs}
        self.team, self.agent, self.run_id = team, agent, run_id
        self.dry_run = (os.environ.get("REGISTRY_TOOLS_LIVE") != "1") if dry_run is None else dry_run
        self.calls: list[ToolCall] = []
        self.services = services or {}

    def __call__(self, name: str, tool_input: dict) -> tuple[str, bool]:
        start = time.monotonic()
        output, is_error = self._run(name, tool_input or {})
        if len(output) > MAX_RESULT_CHARS:
            output = output[:MAX_RESULT_CHARS] + "\n[truncated]"
        self.calls.append(ToolCall(name, tool_input, output, is_error, int((time.monotonic() - start) * 1000)))
        return output, is_error

    def _run(self, name: str, tool_input: dict) -> tuple[str, bool]:
        spec = self.specs.get(name)
        if spec is None:
            return f"Error: tool '{name}' is not enabled for this agent.", True
        if not spec.usable_by(self.team):  # re-checked at call time: sharing can be revoked
            return f"Error: team '{self.team}' may not use {spec.ref}.", True
        problems = check_input(spec.input_schema, tool_input)
        if problems:
            return "Error: invalid input: " + "; ".join(problems), True
        ctx = ToolContext(tool=spec.ref, caller_team=self.team, caller_agent=self.agent, run_id=self.run_id,
                          dry_run=self.dry_run and spec.side_effects,
                          data_dir=self.catalog.root / spec.owner / "data", services=self.services)
        try:
            result = self.catalog.handler(spec)(tool_input, ctx)
        except Exception as exc:
            return f"Error: {spec.ref} failed: {type(exc).__name__}: {exc}", True
        return (result if isinstance(result, str) else json.dumps(result, indent=1, sort_keys=True)), False
