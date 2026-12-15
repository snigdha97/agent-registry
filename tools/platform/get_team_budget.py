"""Handler for platform/get_team_budget.

Inside the platform it reads live spend from the run log (ctx.services);
called on its own it falls back to the monthly caps in policy.
"""

import os
from pathlib import Path


def handle(input: dict, ctx) -> dict:
    team = input["team"]
    if ctx.caller_team not in (team, "platform"):
        raise PermissionError(f"team '{ctx.caller_team}' may only read its own budget")
    if "team_budget" in ctx.services:
        b = ctx.services["team_budget"](team)  # raises NotFound for unknown teams
        source = "run log"
    else:
        from registry.spec import Policy, usd_to_cents

        repo = ctx.data_dir.parent.parent.parent
        policy = Policy.from_file(os.environ.get("REGISTRY_POLICY") or Path(repo) / "config/policy.yaml")
        if team not in policy.teams:
            raise ValueError(f"unknown team '{team}' (known: {', '.join(sorted(policy.teams))})")
        monthly = usd_to_cents(policy.teams[team].monthly_budget_usd)
        b = {"monthly_cents": monthly, "spent_cents": 0, "reserved_cents": 0, "remaining_cents": monthly}
        source = "policy only (no run log available)"
    out = {"team": team, "source": source,
           **{k.replace("_cents", "_usd"): b[k] / 100 for k in
              ("monthly_cents", "spent_cents", "reserved_cents", "remaining_cents")}}
    cap = input.get("run_budget_usd")
    if cap:
        out["runs_covered_at_cap"] = int(out["remaining_usd"] // cap)
        if "runs_per_month" in input:
            worst = round(cap * input["runs_per_month"], 2)
            out["worst_case_monthly_usd"] = worst
            out["fits"] = worst <= out["remaining_usd"]
    return out
