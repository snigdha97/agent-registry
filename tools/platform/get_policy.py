"""Handler for platform/get_policy. Reads the live policy the registry enforces."""

import os
from pathlib import Path


def _policy(ctx):
    if "policy" in ctx.services:
        return ctx.services["policy"]()
    from registry.spec import Policy

    repo = ctx.data_dir.parent.parent.parent
    return Policy.from_file(os.environ.get("REGISTRY_POLICY") or Path(repo) / "config/policy.yaml")


def handle(input: dict, ctx) -> dict:
    p = _policy(ctx).model_dump(mode="json")
    parts = {
        "models": {"allowed_models": p["allowed_models"]},
        "tools": {"allowed_tools": p["allowed_tools"],
                  "note": "web_search and web_fetch need a platform review; custom tools come from the shared catalog"},
        "mcp_hosts": {"allowed_mcp_hosts": p["allowed_mcp_hosts"]},
        "limits": {"limits": p["limits"]},
        "teams": {"teams": p["teams"]},
    }
    section = input.get("section", "all")
    if section == "all":
        return {k: v for part in parts.values() for k, v in part.items()}
    return parts[section]
