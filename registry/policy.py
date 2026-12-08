"""Platform rules that every agent spec must pass, and translation to the
Managed Agents agent payload.

Validation returns *all* violations at once so a team can fix their spec in
one pass instead of playing whack-a-mole.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from .spec import AgentSpec, Policy, usd_to_cents
from .tools import ToolCatalog

ALL_TOOLSET_TOOLS = ["bash", "read", "write", "edit", "glob", "grep", "web_fetch", "web_search"]
SLUG = re.compile(r"^[a-z][a-z0-9-]{1,40}$")


def _host_allowed(host: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if pattern.startswith("*.") and host.endswith(pattern[1:]):
            return True
        if host == pattern:
            return True
    return False


def validate(spec: AgentSpec, policy: Policy, catalog: ToolCatalog | None = None) -> list[str]:
    errors: list[str] = []

    if not SLUG.match(spec.name):
        errors.append(f"name '{spec.name}' must be a lowercase slug (a-z, 0-9, '-')")
    if spec.team not in policy.teams:
        errors.append(f"team '{spec.team}' is not onboarded (known teams: {', '.join(sorted(policy.teams))})")
    if spec.model not in policy.allowed_models:
        errors.append(f"model '{spec.model}' is not allowed (allowed: {', '.join(policy.allowed_models)})")

    for tool in spec.tools:
        if tool not in ALL_TOOLSET_TOOLS:
            errors.append(f"tool '{tool}' does not exist in the Managed Agents toolset")
        elif tool not in policy.allowed_tools:
            errors.append(f"tool '{tool}' needs a platform review before teams can enable it")

    if not spec.system.strip():
        errors.append("system prompt is required")
    elif len(spec.system) > policy.limits.max_system_prompt_chars:
        errors.append(
            f"system prompt is {len(spec.system)} chars (max {policy.limits.max_system_prompt_chars})"
        )

    if len(spec.mcp_servers) > policy.limits.max_mcp_servers:
        errors.append(f"too many MCP servers ({len(spec.mcp_servers)}, max {policy.limits.max_mcp_servers})")
    seen: set[str] = set()
    for server in spec.mcp_servers:
        if server.name in seen:
            errors.append(f"MCP server name '{server.name}' is used twice")
        seen.add(server.name)
        parsed = urlparse(server.url)
        if parsed.scheme != "https":
            errors.append(f"MCP server '{server.name}' must use https")
        if not _host_allowed(parsed.hostname or "", policy.allowed_mcp_hosts):
            errors.append(f"MCP server host '{parsed.hostname}' is not on the platform allowlist")

    errors.extend(validate_custom_tools(spec, policy, catalog))

    if spec.run_budget_usd is not None:
        if spec.run_budget_usd <= 0:
            errors.append("run_budget_usd must be greater than 0")
        elif spec.run_budget_usd > policy.limits.max_run_budget_usd:
            errors.append(
                f"run_budget_usd {spec.run_budget_usd} exceeds the platform max of {policy.limits.max_run_budget_usd}"
            )

    return errors


def validate_custom_tools(spec: AgentSpec, policy: Policy, catalog: ToolCatalog | None) -> list[str]:
    if not spec.custom_tools:
        return []
    catalog = catalog if catalog is not None else ToolCatalog.from_dir()
    errors: list[str] = []
    if len(spec.custom_tools) > policy.limits.max_custom_tools:
        errors.append(f"too many custom tools ({len(spec.custom_tools)}, max {policy.limits.max_custom_tools})")
    if len(set(spec.custom_tools)) != len(spec.custom_tools):
        errors.append("custom_tools lists the same tool twice")
    catalog_errors = catalog.validate(set(policy.teams))
    for ref in spec.custom_tools:
        tool = catalog.get(ref)
        if tool is None:
            errors.append(f"custom tool '{ref}' is not in the shared catalog (tools/<owner>/<name>.yaml)")
            continue
        if not tool.usable_by(spec.team):
            errors.append(f"custom tool '{ref}' is owned by '{tool.owner}' and not shared with team '{spec.team}'")
        errors.extend(f"custom tool {e}" for e in catalog_errors if e.startswith(f"{ref}:"))
    return errors


def run_budget_cents(spec: AgentSpec, policy: Policy) -> int:
    value = spec.run_budget_usd if spec.run_budget_usd is not None else policy.limits.default_run_budget_usd
    return min(usd_to_cents(value), usd_to_cents(policy.limits.max_run_budget_usd))


def to_agent_payload(spec: AgentSpec, catalog: ToolCatalog | None = None) -> dict:
    """Build the body for client.beta.agents.create / update.

    Platform defaults applied to every agent:
    - Every toolset tool not requested is explicitly disabled (including web
      tools), so a bare toolset can never silently turn everything on.
    - Built-in tools use the `auto` permission policy: the server runs safe
      calls, denies high-risk ones, and pauses on the rest (the launcher
      denies paused calls because runs are unattended).
    - MCP toolsets keep `always_ask`, so third-party calls are never
      auto-approved; the launcher denies them unless a human is in the loop.
    - Shared custom tools are copied in from the catalog, so the agent's
      version changes whenever a tool it uses changes its schema or
      description; sessions already running keep the old definition.
    """
    model: dict = {"id": spec.model}
    if spec.effort:
        model["effort"] = spec.effort

    tools: list[dict] = [
        {
            "type": "agent_toolset_20260401",
            "default_config": {"enabled": False, "permission_policy": {"type": "auto"}},
            "configs": [{"name": t, "enabled": t in spec.tools} for t in ALL_TOOLSET_TOOLS],
        }
    ]
    for server in spec.mcp_servers:
        tools.append(
            {
                "type": "mcp_toolset",
                "mcp_server_name": server.name,
                "default_config": {"permission_policy": {"type": "always_ask"}},
            }
        )

    if spec.custom_tools and catalog is None:
        catalog = ToolCatalog.from_dir()
    for ref in spec.custom_tools:
        tool = catalog.get(ref)
        if tool is None:
            raise ValueError(f"custom tool '{ref}' is not in the catalog")
        tools.append(tool.to_payload())

    return {
        "name": f"{spec.team}--{spec.name}",
        "description": spec.description or None,
        "model": model,
        "system": spec.system,
        "tools": tools,
        "mcp_servers": [{"type": "url", "name": s.name, "url": s.url} for s in spec.mcp_servers],
        "metadata": {"team": spec.team, "registry": "agent-registry", "spec_hash": spec.spec_hash()},
    }
