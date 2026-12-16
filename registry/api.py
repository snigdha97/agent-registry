"""HTTP API: the one shared entry point teams use to register and run agents.

Auth is deliberately minimal for the sample: callers identify their team with
an `X-Team` header and may only act on that team's agents. In production
this would come from your SSO / service identity instead.
"""


from typing import Annotated

import yaml
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ValidationError

from . import dashboard, runlog
from .service import BudgetExceeded, NotFound, Platform, PolicyViolation
from .spec import AgentSpec


class RunRequest(BaseModel):
    prompt: str


def create_app(platform: Platform | None = None, extra_dbs: list[str] | None = None) -> FastAPI:
    """`extra_dbs`: more run databases for the dashboard to read (other
    runtimes). Defaults to REGISTRY_DASHBOARD_DBS when the platform comes from
    the environment, and to none when a platform is passed in (tests)."""
    app = FastAPI(title="Agent Registry", version="0.1.0")
    app.state.platform = platform or Platform.from_env()
    extra_paths = extra_dbs if extra_dbs is not None else ([] if platform is not None else None)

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

    @app.get("/runs/{run_id}/summary")
    def get_run_summary(run_id: str, platform: P):
        run = platform.store.get_run(run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        events = [ev["payload"] for ev in platform.store.list_events(run_id)]
        return {"run": run, "summary": runlog.summarize(events), "tool_calls": runlog.tool_calls(events),
                "console_url": runlog.console_url(run)}

    @app.get("/audit")
    def audit(platform: P, team: str | None = None, kind: str | None = None, limit: int = 100):
        """What the platform refused: policy rejections, budget refusals, denied or blocked tool calls."""
        return platform.store.list_decisions(team, kind, limit)

    # -- dashboard -----------------------------------------------------------
    def sources(platform: Platform) -> dashboard.RunSources:
        return dashboard.RunSources(platform.store, extra_paths)

    @app.get("/", response_class=HTMLResponse)
    def overview(platform: P):
        return dashboard.overview(platform, sources(platform))

    @app.get("/ui/runs", response_class=HTMLResponse)
    def runs_view(platform: P, runtime: str = "", team: str = "", agent: str = "", purpose: str = "",
                  status: str = ""):
        return dashboard.runs_page(sources(platform), runtime, team, agent, purpose, status)

    @app.get("/ui/runs/{run_id}", response_class=HTMLResponse)
    def run_view(run_id: str, platform: P):
        html_page = dashboard.run_page(sources(platform), run_id)
        if html_page is None:
            raise HTTPException(404, "run not found")
        return html_page

    @app.get("/ui/evals", response_class=HTMLResponse)
    def evals_view(platform: P):
        return dashboard.evals_page(sources(platform))

    @app.get("/ui/evals/{eval_id}", response_class=HTMLResponse)
    def eval_view(eval_id: str, platform: P):
        html_page = dashboard.eval_run_page(sources(platform), eval_id)
        if html_page is None:
            raise HTTPException(404, "eval run not found")
        return html_page

    @app.get("/evals")
    def list_evals(platform: P, suite: str | None = None):
        """Eval runs in the platform's own database, with their scorecards."""
        from . import evals

        return [{**ev, "scorecard": evals.scorecard(platform.store.list_eval_results(ev["id"]))}
                for ev in platform.store.list_eval_runs(suite)]

    @app.get("/ui/refusals", response_class=HTMLResponse)
    def refusals_view(platform: P, kind: str = ""):
        return dashboard.refusals_page(sources(platform), kind)

    return app
