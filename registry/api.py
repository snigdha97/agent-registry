"""HTTP API: the one shared entry point teams use to register and run agents.

Auth is deliberately minimal for the sample: callers identify their team with
an `X-Team` header and may only act on that team's agents. In production
this would come from your SSO / service identity instead.
"""


import html
from typing import Annotated

import yaml
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ValidationError

from .service import BudgetExceeded, NotFound, Platform, PolicyViolation
from .spec import AgentSpec, cents_to_usd


class RunRequest(BaseModel):
    prompt: str


def create_app(platform: Platform | None = None) -> FastAPI:
    app = FastAPI(title="Agent Registry", version="0.1.0")
    app.state.platform = platform or Platform.from_env()

    def get_platform() -> Platform:
        return app.state.platform

    P = Annotated[Platform, Depends(get_platform)]

    def require_team(team: str, x_team: str | None) -> None:
        if x_team != team:
            raise HTTPException(403, f"X-Team header must be '{team}' to act on this team's agents")

    async def read_spec(request: Request) -> AgentSpec:
        body = await request.body()
        try:
            data = yaml.safe_load(body)  # YAML is a superset of JSON
            return AgentSpec.model_validate(data)
        except (yaml.YAMLError, ValidationError) as exc:
            raise HTTPException(422, f"invalid agent spec: {exc}") from exc

    # -- registry ------------------------------------------------------------
    @app.post("/agents/validate")
    async def validate_agent(platform: P, request: Request):
        spec = await read_spec(request)
        errors = platform.validate(spec)
        return {"agent": spec.key, "valid": not errors, "errors": errors}

    @app.post("/agents", status_code=201)
    async def register_agent(platform: P, request: Request, x_team: Annotated[str | None, Header()] = None):
        spec = await read_spec(request)
        require_team(spec.team, x_team)
        try:
            result = platform.register(spec)
        except PolicyViolation as exc:
            raise HTTPException(422, {"message": "agent rejected by platform policy", "errors": exc.errors})
        return {"agent": result.key, "remote_id": result.remote_id, "version": result.version,
                "action": result.action}

    @app.get("/agents")
    def list_agents(platform: P, team: str | None = None):
        return [
            {"agent": f"{a['team']}/{a['name']}", "remote_id": a["remote_id"], "version": a["version"],
             "updated_at": a["updated_at"]}
            for a in platform.store.list_agents(team)
        ]

    # -- runs ----------------------------------------------------------------
    @app.post("/agents/{team}/{name}/runs", status_code=202)
    def start_run(team: str, name: str, body: RunRequest, platform: P, background: BackgroundTasks,
                  x_team: Annotated[str | None, Header()] = None):
        require_team(team, x_team)
        try:
            run = platform.create_run(team, name, body.prompt)
        except NotFound as exc:
            raise HTTPException(404, str(exc))
        except BudgetExceeded as exc:
            raise HTTPException(402, str(exc))
        background.add_task(platform.execute_run, run["id"])
        return run

    @app.get("/runs")
    def list_runs(platform: P, team: str | None = None, limit: int = 50):
        return platform.store.list_runs(team, limit)

    @app.get("/runs/{run_id}")
    def get_run(run_id: str, platform: P):
        run = platform.store.get_run(run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        return run

    @app.get("/runs/{run_id}/events")
    def get_run_events(run_id: str, platform: P):
        if platform.store.get_run(run_id) is None:
            raise HTTPException(404, "run not found")
        return platform.store.list_events(run_id)

    # -- budgets -------------------------------------------------------------
    @app.get("/teams")
    def list_teams(platform: P):
        return [platform.team_budget(t) for t in sorted(platform.policy.teams)]

    @app.get("/teams/{team}/budget")
    def team_budget(team: str, platform: P):
        try:
            return platform.team_budget(team)
        except NotFound as exc:
            raise HTTPException(404, str(exc))

    # -- dashboard -----------------------------------------------------------
    @app.get("/tools")
    def list_tools(platform: P, team: str | None = None):
        """The shared custom tool catalog; with ?team=, only what that team may use."""
        usage = platform.tool_usage()
        return [
            {"ref": t.ref, "name": t.name, "owner": t.owner, "shared_with": t.shared_with,
             "side_effects": t.side_effects, "description": t.description.strip(),
             "input_schema": t.input_schema, "calls_this_month": usage.get(t.name, {})}
            for t in sorted(platform.catalog.specs.values(), key=lambda t: t.ref)
            if team is None or t.usable_by(team)
        ]

    @app.get("/", response_class=HTMLResponse)
    def dashboard(platform: P):
        return render_dashboard(platform)

    return app


def render_dashboard(platform: Platform) -> str:
    e = html.escape
    team_rows = []
    for t in sorted(platform.policy.teams):
        b = platform.team_budget(t)
        used = b["spent_cents"] + b["reserved_cents"]
        pct = min(100, round(100 * used / b["monthly_cents"])) if b["monthly_cents"] else 0
        team_rows.append(
            f"<tr><td>{e(t)}</td><td>{cents_to_usd(b['spent_cents'])}</td>"
            f"<td>{cents_to_usd(b['reserved_cents'])}</td><td>{cents_to_usd(b['monthly_cents'])}</td>"
            f"<td><div class=bar><span style='width:{pct}%'></span></div></td></tr>"
        )
    agent_rows = [
        f"<tr><td>{e(a['team'])}/{e(a['name'])}</td><td><code>{e(a['remote_id'])}</code></td>"
        f"<td>v{a['version']}</td><td>{e(a['updated_at'])}</td></tr>"
        for a in platform.store.list_agents()
    ]
    run_rows = [
        f"<tr><td><a href='/runs/{e(r['id'])}/events'>{e(r['id'])}</a></td>"
        f"<td>{e(r['team'])}/{e(r['agent'])}</td><td class='s-{e(r['status'])}'>{e(r['status'])}</td>"
        f"<td>{cents_to_usd(r['cost_cents'] or 0)} / {cents_to_usd(r['budget_cents'])}</td>"
        f"<td>{e(r['created_at'])}</td></tr>"
        for r in platform.store.list_runs(limit=25)
    ]
    empty = "<tr><td colspan=5 class=muted>none yet</td></tr>"
    return f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Agent Registry</title>
<style>
:root{{--bg:#fafaf9;--fg:#1c1917;--muted:#78716c;--line:#e7e5e4;--accent:#2563eb;--bad:#dc2626;--warn:#d97706;--ok:#16a34a}}
@media (prefers-color-scheme:dark){{:root{{--bg:#1c1917;--fg:#f5f5f4;--muted:#a8a29e;--line:#44403c}}}}
body{{background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,sans-serif;margin:0 auto;max-width:960px;padding:24px 16px}}
h1{{font-size:20px}} h2{{font-size:15px;margin-top:28px}} table{{width:100%;border-collapse:collapse}}
td,th{{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}} th{{color:var(--muted);font-weight:500}}
.muted{{color:var(--muted)}} a{{color:var(--accent)}} code{{font-size:12px}}
.bar{{background:var(--line);height:8px;border-radius:4px;min-width:80px}} .bar span{{display:block;height:8px;border-radius:4px;background:var(--accent)}}
.s-completed{{color:var(--ok)}} .s-failed{{color:var(--bad)}} .s-budget_reached{{color:var(--warn)}}
</style></head><body>
<h1>Agent Registry</h1><p class=muted>Backend: {e(platform.backend.name)}</p>
<h2>Team budgets (this month)</h2><table><tr><th>Team</th><th>Spent</th><th>Reserved</th><th>Cap</th><th>Used</th></tr>{''.join(team_rows) or empty}</table>
<h2>Registered agents</h2><table><tr><th>Agent</th><th>Managed Agents ID</th><th>Version</th><th>Updated</th></tr>{''.join(agent_rows) or empty}</table>
<h2>Recent runs</h2><table><tr><th>Run</th><th>Agent</th><th>Status</th><th>Cost / cap</th><th>Started</th></tr>{''.join(run_rows) or empty}</table>
</body></html>"""

