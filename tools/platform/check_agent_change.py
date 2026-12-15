"""Handler for platform/check_agent_change.

A real version fetches the PR's diff from GitHub with a token the platform
holds (GET /repos/{owner}/{repo}/pulls/{n} with the diff media type). This
one reads the sample PRs in examples/agent-prs/<pr>.diff. The id is checked
against a strict pattern by the schema, so it can't escape that folder.
"""

import os
from pathlib import Path


def handle(input: dict, ctx) -> dict:
    from registry.agent_review import check
    from registry.spec import Policy
    from registry.tools import ToolCatalog

    repo = Path(ctx.data_dir.parent.parent.parent)
    pr_dir = Path(os.environ.get("REGISTRY_PR_DIR") or repo / "examples/agent-prs")
    path = pr_dir / f"{input['pr']}.diff"
    if not path.is_file():
        known = sorted(p.stem for p in pr_dir.glob("*.diff"))
        raise FileNotFoundError(f"no PR '{input['pr']}' (known: {', '.join(known)})")
    policy = ctx.services["policy"]() if "policy" in ctx.services else Policy.from_file(
        os.environ.get("REGISTRY_POLICY") or repo / "config/policy.yaml")
    catalog = ctx.services["catalog"]() if "catalog" in ctx.services else ToolCatalog.from_dir(repo / "tools")
    return check(path.read_text(), policy, catalog, ctx.services.get("team_budget"))
