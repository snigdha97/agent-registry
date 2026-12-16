"""Command line for platform operators and teams.

    python -m registry validate agents/sre/log-triage.yaml
    python -m registry apply agents/
    python -m registry run sre/log-triage --prompt-file examples/sample-incident.log
    python -m registry runs
    python -m registry events <run_id>
    python -m registry show <run_id>               # readable summary + timeline of one run
    python -m registry audit                       # policy, budget and tool refusals
    python -m registry eval eng/code-review --reps 2   # run an eval suite on the current backend
    python -m registry eval platform/guarantees   # policy, budgets, shared tools, run log on this runtime
    python -m registry evals                       # past eval runs and their scores
    python -m registry budgets
    python -m registry serve
    python -m registry compare --all
    python -m registry tools                       # shared custom tool catalog
    python -m registry tools call sre/service_owner_lookup --as eng --input '{"service": "billing"}'
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import runlog
from .service import BudgetExceeded, NotFound, Platform, PolicyViolation
from .spec import AgentSpec, cents_to_usd


def _platform() -> Platform:
    return Platform.from_env()


def cmd_validate(args) -> int:
    platform = _platform()
    status = 0
    for path in args.files:
        spec = AgentSpec.from_file(path)
        errors = platform.validate(spec)
        if errors:
            status = 1
            print(f"REJECTED {path} ({spec.key})")
            for err in errors:
                print(f"  - {err}")
        else:
            print(f"OK       {path} ({spec.key})")
    return status


def cmd_apply(args) -> int:
    platform = _platform()
    status = 0
    for path, result in platform.register_dir(args.directory):
        if isinstance(result, PolicyViolation):
            status = 1
            print(f"REJECTED {path}")
            for err in result.errors:
                print(f"  - {err}")
        else:
            print(f"{result.action.upper():8} {result.key} -> {result.remote_id} (v{result.version})")
    return status


def cmd_run(args) -> int:
    platform = _platform()
    team, _, name = args.agent.partition("/")
    prompt = args.prompt or ""
    if args.prompt_file:
        prompt = (prompt + "\n\n" if prompt else "") + Path(args.prompt_file).read_text()
    if not prompt:
        print("give --prompt and/or --prompt-file", file=sys.stderr)
        return 2
    try:
        run = platform.launch(team, name, prompt)
    except (NotFound, BudgetExceeded) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"run {run['id']}  session {run['session_id']}  status {run['status']}  "
          f"cost {cents_to_usd(run['cost_cents'] or 0)} of {cents_to_usd(run['budget_cents'])} cap")
    if run["output"]:
        print("\n" + run["output"])
    if run["error"]:
        print(f"\nerror: {run['error']}", file=sys.stderr)
    return 0 if run["status"] == "completed" else 1


def _secs(ms) -> str:
    return f"{ms / 1000:.1f}s" if ms is not None else "-"


def cmd_runs(args) -> int:
    for r in _platform().store.list_runs(args.team, args.limit):
        tokens = f"{r['input_tokens'] or 0:,}/{r['output_tokens'] or 0:,}" if r["input_tokens"] is not None else "-"
        print(f"{r['id']}  {r['team']}/{r['agent']:<28} {r['runtime'] or '?':<14} {r['status']:<15} "
              f"{cents_to_usd(r['cost_cents'] or 0):>7} / {cents_to_usd(r['budget_cents']):<7} "
              f"{_secs(r['duration_ms']):>7} {tokens:>15}  {r['created_at']}")
    return 0


def cmd_show(args) -> int:
    platform = _platform()
    run = platform.store.get_run(args.run_id)
    if run is None:
        print(f"no run {args.run_id}", file=sys.stderr)
        return 1
    events = [e["payload"] for e in platform.store.list_events(args.run_id)]
    s = runlog.summarize(events)
    print(f"{run['id']}  {run['team']}/{run['agent']} v{run['agent_version']}  on {run['runtime'] or '?'}"
          f"  ({run['purpose'] or 'run'})")
    print(f"status {run['status']} ({run['stop_reason'] or '-'}), cost {cents_to_usd(run['cost_cents'] or 0)}"
          f" of {cents_to_usd(run['budget_cents'])} cap [{run['cost_source'] or 'reported by backend'}]")
    print(f"time {_secs(run['duration_ms'])}, first action {_secs(run['first_action_ms'])}, "
          f"{s['model_requests']} model requests, {s['input_tokens']:,} tokens in / {s['output_tokens']:,} out, "
          f"{s['tool_calls']} tool calls ({s['tool_errors']} errors, {s['tools_denied']} denied)")
    if url := runlog.console_url(run):
        print(f"Console: {url}")
    print()
    for row in runlog.timeline(events):
        offset = f"+{row['offset_s']:>5.1f}s" if row["offset_s"] is not None else "       "
        detail = row["detail"] if row["kind"] == "message" else row["detail"][:110]
        print(f"{offset}  {row['label']:<34} {detail}")
    return 0


def cmd_audit(args) -> int:
    for d in _platform().store.list_decisions(args.team, args.kind, args.limit):
        who = f"{d['team'] or '?'}/{d['agent'] or '?'}"
        detail = json.dumps(d["detail"], sort_keys=True)
        print(f"{d['at']}  {d['kind']:<16} {who:<32} {d['run_id'] or '':<17} {detail[:120]}")
    return 0


def cmd_events(args) -> int:
    for e in _platform().store.list_events(args.run_id):
        if args.json:
            print(json.dumps(e["payload"]))
        else:
            print(f"{e['seq']:>4}  {e['type']}")
    return 0


def cmd_eval(args) -> int:
    from . import evals

    platform = _platform()
    if args.suite == "platform/guarantees":
        return _eval_platform(platform, args)
    suite = evals.Suite.load(args.suite, args.evals_dir)
    case_ids = args.cases.split(",") if args.cases else None
    print(f"eval {suite.key} on {platform.backend.name}: "
          f"{len([c for c in suite.cases if not case_ids or c.id in case_ids])} cases x {args.reps} reps")

    def progress(case, rep, passed, checks, run):
        failed = [c["name"] for c in checks if not c["passed"]]
        print(f"  {'PASS' if passed else 'FAIL'}  {case.id} #{rep}  {run.get('id') or ''}"
              + (f"  failed: {', '.join(failed)}" if failed else ""))

    eval_id = evals.run_suite(platform, suite, reps=args.reps, agents_dir=args.agents_dir, label=args.label,
                              case_ids=case_ids, progress=progress)
    card = evals.scorecard(platform.store.list_eval_results(eval_id))
    print(f"\n{eval_id}: {card['passed']}/{card['results']} passed ({card['pass_rate']}%), "
          f"cost {cents_to_usd(card['cost_cents'])}, median time {_secs(card['median_duration_ms'])}")
    for tag, pct in card["by_tag"].items():
        print(f"  {tag:<12} {pct}%")
    return 0


def _eval_platform(platform, args) -> int:
    from . import evals, platform_evals

    print(f"eval platform/guarantees on {platform.backend.name} (scratch database: "
          f"{platform_evals.scratch_path(platform.store)})")

    def progress(case_id, passed, checks):
        failed = [f"{c['name']} ({c['detail']})" if c["detail"] else c["name"] for c in checks if not c["passed"]]
        print(f"  {'PASS' if passed else 'FAIL'}  {case_id}" + (f"  failed: {'; '.join(failed)}" if failed else ""))

    case_ids = args.cases.split(",") if args.cases else None
    eval_id = platform_evals.run_platform_suite(platform, args.agents_dir, args.label, case_ids, progress)
    card = evals.scorecard(platform.store.list_eval_results(eval_id))
    print(f"\n{eval_id}: {card['passed']}/{card['results']} scenarios passed ({card['pass_rate']}%)")
    return 0


def cmd_evals(args) -> int:
    from . import evals

    store = _platform().store
    for ev in store.list_eval_runs(args.suite):
        card = evals.scorecard(store.list_eval_results(ev["id"]))
        print(f"{ev['id']}  {ev['suite']:<20} {ev['runtime']:<14} v{ev['agent_version'] or '?'}  "
              f"{card['passed']:>3}/{card['results']:<3} {str(card['pass_rate']) + '%':>5}  "
              f"{cents_to_usd(card['cost_cents']):>7}  {ev['started_at']}  {ev['label'] or ''}")
    return 0


def cmd_budgets(args) -> int:
    platform = _platform()
    for team in sorted(platform.policy.teams):
        b = platform.team_budget(team)
        print(f"{team:<10} spent {cents_to_usd(b['spent_cents']):>8}  reserved {cents_to_usd(b['reserved_cents']):>8}  "
              f"remaining {cents_to_usd(b['remaining_cents']):>8} of {cents_to_usd(b['monthly_cents'])}")
    return 0


def cmd_compare(args) -> int:
    import os

    from .compare import SAMPLES, compare, to_markdown
    from .spec import Policy

    if args.all:
        jobs = [(k, Path(v).read_text()) for k, v in SAMPLES.items()]
    elif args.agent and (args.prompt or args.prompt_file):
        prompt = (args.prompt + "\n\n" if args.prompt else "") + (
            Path(args.prompt_file).read_text() if args.prompt_file else "")
        jobs = [(args.agent, prompt)]
    else:
        print("give an agent with --prompt/--prompt-file, or --all", file=sys.stderr)
        return 2
    from .service import has_claude_credentials

    if "fake" not in args.backends and not has_claude_credentials():
        print("error: real backends need Claude credentials: run `ant auth login` or set ANTHROPIC_API_KEY",
              file=sys.stderr)
        return 2
    policy = Policy.from_file(os.environ.get("REGISTRY_POLICY", "config/policy.yaml"))
    results = compare(policy, Path(args.agents_dir), jobs, args.backends, Path(args.db_dir))
    report = to_markdown(results)
    print(report)
    if args.out:
        Path(args.out).write_text(report)
        print(f"wrote {args.out}", file=sys.stderr)
    return 0


def cmd_tools(args) -> int:
    platform = _platform()
    catalog = platform.catalog
    errors = catalog.validate(set(platform.policy.teams))
    used_by: dict[str, list[str]] = {}
    for path in sorted(Path(args.agents_dir).rglob("*.yaml")):
        spec = AgentSpec.from_file(path)
        for ref in spec.custom_tools:
            used_by.setdefault(ref, []).append(spec.key)
    usage = platform.tool_usage()
    print(f"Shared custom tools in {catalog.root}/\n")
    for ref, tool in sorted(catalog.specs.items()):
        shared = "everyone" if "*" in tool.shared_with else ", ".join(dict.fromkeys([tool.owner, *tool.shared_with]))
        calls = usage.get(tool.name, {})
        calls_txt = ", ".join(f"{t} {n}" for t, n in sorted(calls.items())) or "none"
        print(f"{ref}{'  [side effects]' if tool.side_effects else ''}")
        print(f"  usable by:  {shared}")
        print(f"  used by:    {', '.join(used_by.get(ref, [])) or 'no agents yet'}")
        print(f"  calls this month by team: {calls_txt}")
        print(f"  {' '.join(tool.description.split())[:160]}...\n")
    for err in errors:
        print(f"PROBLEM {err}")
    return 1 if errors else 0


def cmd_tools_call(args) -> int:
    """Run one tool's handler directly, as a given team, without an agent.
    The quickest way for a tool's owner to test it, and for another team to
    see what it returns before adding it to their agent."""
    from .tools import ToolExecutor

    platform = _platform()
    tool = platform.catalog.get(args.ref)
    if tool is None:
        print(f"error: no tool '{args.ref}' in {platform.catalog.root}/", file=sys.stderr)
        return 2
    tool_input = json.loads(args.input) if args.input else dict(tool.example_input)
    executor = ToolExecutor(platform.catalog, [tool], team=args.team, agent="cli", run_id="manual",
                            dry_run=None if args.live else True)
    output, is_error = executor(tool.name, tool_input)
    print(f"{tool.ref} as team '{args.team}' input={json.dumps(tool_input)}")
    print(("ERROR " if is_error else "") + output)
    return 1 if is_error else 0


def cmd_serve(args) -> int:
    import uvicorn

    uvicorn.run("registry.api:create_app", factory=True, host=args.host, port=args.port)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="registry", description="Internal agent platform on Claude Managed Agents")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("validate", help="check agent specs against platform policy")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("apply", help="validate and register every spec in a directory")
    p.add_argument("directory", nargs="?", default="agents")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("run", help="run a registered agent and wait for the result")
    p.add_argument("agent", help="team/name")
    p.add_argument("--prompt")
    p.add_argument("--prompt-file")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("runs", help="list recent runs")
    p.add_argument("--team")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_runs)

    p = sub.add_parser("events", help="show the event log for a run")
    p.add_argument("run_id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_events)

    p = sub.add_parser("show", help="readable summary and timeline of one run")
    p.add_argument("run_id")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("audit", help="list what the platform refused: policy, budget, tool calls")
    p.add_argument("--team")
    p.add_argument("--kind", choices=["policy_rejected", "budget_refused", "tool_denied", "tool_blocked"])
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("eval", help="run an eval suite on the current backend")
    p.add_argument("suite", help="an agent suite under evals/ (e.g. eng/code-review), or platform/guarantees")
    p.add_argument("--reps", type=int, default=1, help="runs per case (more reps, less noise)")
    p.add_argument("--cases", help="comma-separated case ids to run (default: all)")
    p.add_argument("--label", help="a note shown with the results, e.g. 'shorter system prompt'")
    p.add_argument("--evals-dir", default="evals")
    p.add_argument("--agents-dir", default="agents")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("evals", help="list past eval runs and their scores")
    p.add_argument("--suite")
    p.set_defaults(func=cmd_evals)

    p = sub.add_parser("budgets", help="show each team's spend this month")
    p.set_defaults(func=cmd_budgets)

    p = sub.add_parser("compare", help="run the same agent on several backends and compare")
    p.add_argument("agent", nargs="?", help="team/name")
    p.add_argument("--prompt")
    p.add_argument("--prompt-file")
    p.add_argument("--all", action="store_true", help="run every sample agent with its sample input")
    p.add_argument("--backends", nargs="+", default=["managed-agents", "self-hosted"],
                   choices=["managed-agents", "self-hosted", "fake"])
    p.add_argument("--agents-dir", default="agents")
    p.add_argument("--db-dir", default=".compare")
    p.add_argument("--out", help="also write the markdown report to this file")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("tools", help="list the shared custom tool catalog, or call a tool directly")
    p.add_argument("--agents-dir", default="agents")
    p.set_defaults(func=cmd_tools)
    tools_sub = p.add_subparsers(dest="tools_cmd")
    c = tools_sub.add_parser("call", help="run a tool's handler directly, as a given team")
    c.add_argument("ref", help="owner/tool_name, e.g. sre/service_owner_lookup")
    c.add_argument("--as", dest="team", required=True, help="calling team (sharing rules apply)")
    c.add_argument("--input", help="JSON input; defaults to the tool's example_input")
    c.add_argument("--live", action="store_true",
                   help="let side-effecting tools act (otherwise dry run, unless REGISTRY_TOOLS_LIVE=1)")
    c.set_defaults(func=cmd_tools_call)

    p = sub.add_parser("serve", help="start the HTTP API and dashboard")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    return args.func(args)
