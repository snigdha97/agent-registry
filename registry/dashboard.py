"""The HTML dashboard: runs, run timelines, refusals (and, later, evals).

Runtime-neutral on purpose. The platform team is comparing several agent
runtimes, so every page groups or filters by `runtime` and measures each one
the same way, from the run's own events. Fields that only one runtime
provides (a cost Managed Agents reports itself, the Console session link)
are labelled as such.

Data can come from more than one database: the platform's own, plus any
listed in REGISTRY_DASHBOARD_DBS (comma-separated globs, default
`registry-*.db,.compare/*.db`). Each backend keeps its own database, so this
is how runs from Managed Agents, the self-hosted loop and any future runtime
end up side by side on one page.
"""

from __future__ import annotations

import glob
import html
import os
import statistics
from pathlib import Path

from . import runlog
from .spec import cents_to_usd
from .store import Store

e = html.escape

# What each runtime does itself and what the registry fills in. A runtime not
# listed here (say a new backend for another platform) still shows up; it
# just gets its name as the label.
RUNTIMES = {
    "managed-agents": {
        "label": "Claude Managed Agents",
        "cost": "reported by Managed Agents (session usage.list_cost)",
        "budget": "hard cap enforced by Managed Agents before each model request",
        "trace": "Console session viewer (link on each run)",
    },
    "self-hosted": {
        "label": "Self-hosted loop (Messages API + local sandbox)",
        "cost": "computed by the registry from tokens x list price",
        "budget": "enforced by the registry's own loop",
        "trace": "events.jsonl next to the session's workspace",
    },
    "fake": {
        "label": "Offline fake (no model calls)",
        "cost": "fixed fake cost per run",
        "budget": "simulated",
        "trace": "none",
    },
}


def runtime_label(name: str | None) -> str:
    return RUNTIMES.get(name or "", {}).get("label", name or "unknown")


# -- data --------------------------------------------------------------------

_STORES: dict[str, Store] = {}  # extra databases, opened once per process

class RunSources:
    """Every store the dashboard reads, with runs tagged by runtime."""

    def __init__(self, primary: Store, extra_paths: list[str] | None = None):
        self.stores: list[tuple[str, Store]] = [(primary.path, primary)]
        seen = {os.path.realpath(primary.path)} if primary.path != ":memory:" else set()
        for path in extra_paths if extra_paths is not None else self._paths_from_env():
            real = os.path.realpath(path)
            if real in seen or not os.path.isfile(path):
                continue
            seen.add(real)
            if real not in _STORES:
                _STORES[real] = Store(path)
            self.stores.append((path, _STORES[real]))

    @staticmethod
    def _paths_from_env() -> list[str]:
        patterns = os.environ.get("REGISTRY_DASHBOARD_DBS", "registry-*.db,.compare/*.db")
        return sorted(p for pat in patterns.split(",") if pat.strip() for p in glob.glob(pat.strip()))

    @staticmethod
    def _runtime_from_path(path: str) -> str | None:
        # registry-<backend>.db / compare-<backend>.db, for runs logged before
        # the runtime column existed.
        stem = Path(path).stem
        for prefix in ("registry-", "compare-"):
            if stem.startswith(prefix):
                return stem[len(prefix):]
        return None

    def _tag(self, path: str, run: dict) -> dict:
        run = dict(run)
        run["runtime"] = run.get("runtime") or self._runtime_from_path(path)
        run["purpose"] = run.get("purpose") or "run"
        run["source"] = path
        return run

    def runs(self, limit: int = 500, **filters) -> list[dict]:
        rows = []
        for path, store in self.stores:
            rows += [self._tag(path, r) for r in store.list_runs(limit=limit)]
        for key, value in filters.items():
            if value:
                rows = [r for r in rows if str(r.get(key)) == value]
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return rows[:limit]

    def run(self, run_id: str) -> tuple[dict, list[dict]] | None:
        for path, store in self.stores:
            run = store.get_run(run_id)
            if run:
                return self._tag(path, run), [ev["payload"] for ev in store.list_events(run_id)]
        return None

    def decisions(self, limit: int = 200) -> list[dict]:
        rows = []
        for path, store in self.stores:
            rows += [{**d, "source": path} for d in store.list_decisions(limit=limit)]
        rows.sort(key=lambda d: d["at"], reverse=True)
        return rows[:limit]


def _median(values: list) -> float | None:
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def runtime_stats(runs: list[dict]) -> list[dict]:
    """Per runtime: how many runs, how many finished, and typical time,
    tokens and cost. Only finished runs count towards medians."""
    out = []
    for name in sorted({r["runtime"] or "unknown" for r in runs}):
        rs = [r for r in runs if (r["runtime"] or "unknown") == name]
        done = [r for r in rs if r["status"] not in ("queued", "running")]
        ok = [r for r in done if r["status"] == "completed"]
        out.append({
            "runtime": name,
            "runs": len(rs),
            "completed": len(ok),
            "success_pct": round(100 * len(ok) / len(done)) if done else None,
            "median_duration_ms": _median([r["duration_ms"] for r in done]),
            "median_first_action_ms": _median([r["first_action_ms"] for r in done]),
            "median_input_tokens": _median([r["input_tokens"] for r in done]),
            "median_output_tokens": _median([r["output_tokens"] for r in done]),
            "median_cost_cents": _median([r["cost_cents"] for r in done]),
            "total_cost_cents": sum(r["cost_cents"] or 0 for r in done),
            "tool_errors": sum(r["tool_errors"] or 0 for r in done),
        })
    return out


# -- formatting ----------------------------------------------------------------

def secs(ms) -> str:
    return "–" if ms is None else (f"{ms / 1000:.1f}s" if ms < 60_000 else f"{ms / 60_000:.1f}m")


def num(n) -> str:
    return "–" if n is None else f"{int(n):,}"


def usd(cents) -> str:
    return "–" if cents is None else cents_to_usd(round(cents))


def runtime_chip(name: str | None) -> str:
    return f"<span class='chip rt-{e(name or 'unknown')}' title='{e(runtime_label(name))}'>{e(name or '?')}</span>"


def status_chip(status: str) -> str:
    return f"<span class='st st-{e(status)}'>{e(status.replace('_', ' '))}</span>"


CSS = """
:root{--bg:#fafaf9;--card:#fff;--fg:#1c1917;--muted:#78716c;--line:#e7e5e4;--accent:#2563eb;
--bad:#dc2626;--warn:#b45309;--ok:#15803d;--chip:#f5f5f4;--ma:#7c3aed;--sh:#0e7490;--fk:#a8a29e}
@media (prefers-color-scheme:dark){:root{--bg:#1c1917;--card:#292524;--fg:#f5f5f4;--muted:#a8a29e;
--line:#44403c;--chip:#44403c;--accent:#60a5fa}}
*{box-sizing:border-box} body{background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,sans-serif;margin:0}
header{border-bottom:1px solid var(--line);background:var(--card)}
.wrap{max-width:1180px;margin:0 auto;padding:0 20px}
header .wrap{display:flex;align-items:center;gap:28px;height:52px}
header b{font-size:15px} nav a{color:var(--muted);text-decoration:none;margin-right:18px;padding:15px 0}
nav a.on{color:var(--fg);border-bottom:2px solid var(--accent)}
main{padding:20px 0 48px} h1{font-size:20px;margin:6px 0 4px} h2{font-size:15px;margin:28px 0 10px}
.sub{color:var(--muted);margin:0 0 14px} .muted{color:var(--muted)} a{color:var(--accent)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px}
.kpi .v{font-size:22px;font-weight:600} .kpi .l{color:var(--muted);font-size:12px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
td,th{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:500;font-size:12px;background:var(--chip)} tr:last-child td{border-bottom:0}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
code{font-size:12px} .chip{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;
background:var(--chip);white-space:nowrap} .chip:before{content:"";display:inline-block;width:7px;height:7px;
border-radius:50%;background:var(--fk);margin-right:5px;vertical-align:1px}
.rt-managed-agents:before{background:var(--ma)} .rt-self-hosted:before{background:var(--sh)}
.st{font-size:12px;font-weight:500} .st-completed{color:var(--ok)} .st-failed{color:var(--bad)}
.st-budget_reached,.st-refusal{color:var(--warn)} .st-running,.st-queued{color:var(--accent)}
.tag{font-size:11px;color:var(--muted);border:1px solid var(--line);border-radius:4px;padding:0 5px;margin-left:4px}
.bar{background:var(--line);height:8px;border-radius:4px;min-width:80px}
.bar span{display:block;height:8px;border-radius:4px;background:var(--accent)}
form.filters{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 12px} select,button{font:inherit;padding:4px 8px;
border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg)}
.tl{list-style:none;padding:0;margin:0} .tl li{display:grid;grid-template-columns:64px 230px 1fr;gap:10px;
padding:7px 10px;border-bottom:1px solid var(--line);background:var(--card)}
.tl li:first-child{border-radius:10px 10px 0 0} .tl li:last-child{border-radius:0 0 10px 10px;border-bottom:0}
.tl{border:1px solid var(--line);border-radius:10px}
.tl .k{font-weight:500} .tl pre{margin:0;white-space:pre-wrap;font:12px/1.45 ui-monospace,monospace}
.k-tool .k{color:var(--sh)} .k-tool-error .k,.k-error .k{color:var(--bad)} .k-message .k{color:var(--ma)}
.k-stop .k{color:var(--ok)} .k-model .k{color:var(--muted)}
.note{font-size:12px;color:var(--muted);margin-top:8px}
dl.meta{display:grid;grid-template-columns:160px 1fr;gap:4px 12px;margin:0} dl.meta dt{color:var(--muted)}
.pass{color:var(--ok);font-weight:600} .fail{color:var(--bad);font-weight:600}
"""

NAV = [("/", "Overview"), ("/ui/runs", "Runs"), ("/ui/refusals", "Refusals")]


def page(title: str, active: str, body: str) -> str:
    links = "".join(f"<a href='{href}' class='{'on' if href == active else ''}'>{label}</a>"
                    for href, label in NAV)
    return (f"<!doctype html><html><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'><title>{e(title)} · Agent Registry</title>"
            f"<style>{CSS}</style></head><body><header><div class=wrap><b>Agent Registry</b><nav>{links}</nav>"
            f"</div></header><main class=wrap>{body}</main></body></html>")


def runs_table(runs: list[dict], show_purpose: bool = True) -> str:
    if not runs:
        return "<p class=muted>No runs yet.</p>"
    rows = []
    for r in runs:
        tools = num(r["tool_calls"]) + (f" <span class=fail>({r['tool_errors']} err)</span>" if r["tool_errors"] else "")
        purpose = f"<span class=tag>{e(r['purpose'])}</span>" if show_purpose and r["purpose"] != "run" else ""
        rows.append(
            f"<tr><td><a href='/ui/runs/{e(r['id'])}'><code>{e(r['id'])}</code></a>{purpose}</td>"
            f"<td>{e(r['team'])}/{e(r['agent'])}</td><td>{runtime_chip(r['runtime'])}</td>"
            f"<td>{status_chip(r['status'])}</td>"
            f"<td class=n>{usd(r['cost_cents'])} <span class=muted>/ {usd(r['budget_cents'])}</span></td>"
            f"<td class=n>{secs(r['duration_ms'])}</td><td class=n>{secs(r['first_action_ms'])}</td>"
            f"<td class=n>{num(r['input_tokens'])} / {num(r['output_tokens'])}</td><td class=n>{tools}</td>"
            f"<td class=muted>{e(r['created_at'][:16].replace('T', ' '))}</td></tr>"
        )
    return ("<table><tr><th>Run</th><th>Agent</th><th>Runtime</th><th>Status</th><th class=n>Cost / cap</th>"
            "<th class=n>Time</th><th class=n>First action</th><th class=n>Tokens in / out</th>"
            "<th class=n>Tool calls</th><th>Started (UTC)</th></tr>" + "".join(rows) + "</table>")


def runtime_table(stats: list[dict]) -> str:
    if not stats:
        return "<p class=muted>No runs yet.</p>"
    rows = "".join(
        f"<tr><td>{runtime_chip(s['runtime'])} <span class=muted>{e(runtime_label(s['runtime']))}</span></td>"
        f"<td class=n>{s['runs']}</td>"
        f"<td class=n>{'–' if s['success_pct'] is None else str(s['success_pct']) + '%'}</td>"
        f"<td class=n>{secs(s['median_duration_ms'])}</td><td class=n>{secs(s['median_first_action_ms'])}</td>"
        f"<td class=n>{num(s['median_input_tokens'])} / {num(s['median_output_tokens'])}</td>"
        f"<td class=n>{usd(s['median_cost_cents'])}</td><td class=n>{usd(s['total_cost_cents'])}</td>"
        f"<td class=n>{s['tool_errors']}</td></tr>"
        for s in stats
    )
    return ("<table><tr><th>Runtime</th><th class=n>Runs</th><th class=n>Completed</th><th class=n>Median time</th>"
            "<th class=n>Median first action</th><th class=n>Median tokens in / out</th>"
            "<th class=n>Median cost</th><th class=n>Total cost</th><th class=n>Tool errors</th></tr>"
            + rows + "</table>")


def runtime_notes(names: set[str]) -> str:
    rows = []
    for name in sorted(names):
        info = RUNTIMES.get(name)
        if not info:
            rows.append(f"<tr><td>{runtime_chip(name)}</td><td colspan=3 class=muted>No notes for this runtime yet "
                        "(add it to RUNTIMES in registry/dashboard.py).</td></tr>")
            continue
        rows.append(f"<tr><td>{runtime_chip(name)}</td><td>{e(info['cost'])}</td><td>{e(info['budget'])}</td>"
                    f"<td>{e(info['trace'])}</td></tr>")
    return ("<h2>What each runtime provides itself</h2><table><tr><th>Runtime</th><th>Cost figure</th>"
            "<th>Budget cap</th><th>Trace viewer</th></tr>" + "".join(rows) + "</table>"
            "<p class=note>Time, tokens and tool calls are measured by the registry from each run's events, "
            "the same way for every runtime. Cost is not: compare it knowing where each figure comes from.</p>")


# -- pages ---------------------------------------------------------------------

def overview(platform, sources: RunSources) -> str:
    runs = sources.runs(purpose="run")
    stats = runtime_stats(runs)
    team_rows = []
    for t in sorted(platform.policy.teams):
        b = platform.team_budget(t)
        used = b["spent_cents"] + b["reserved_cents"]
        pct = min(100, round(100 * used / b["monthly_cents"])) if b["monthly_cents"] else 0
        team_rows.append(
            f"<tr><td>{e(t)}</td><td class=n>{usd(b['spent_cents'])}</td><td class=n>{usd(b['reserved_cents'])}</td>"
            f"<td class=n>{usd(b['monthly_cents'])}</td><td><div class=bar><span style='width:{pct}%'></span></div></td></tr>")
    agents = platform.store.list_agents()
    agent_rows = "".join(
        f"<tr><td>{e(a['team'])}/{e(a['name'])}</td><td><code>{e(a['remote_id'])}</code></td>"
        f"<td>v{a['version']}</td><td class=muted>{e(a['updated_at'][:16].replace('T', ' '))}</td></tr>" for a in agents)
    refusals = sources.decisions(limit=1000)
    kpis = [
        ("Runs logged", num(len(runs)), f"across {len(stats)} runtime(s)"),
        ("Completed", f"{sum(s['completed'] for s in stats)}", "status completed"),
        ("Spend logged", usd(sum(s["total_cost_cents"] for s in stats)), "all runtimes, all time"),
        ("Refusals", num(len(refusals)), "policy, budget and tool"),
    ]
    kpi_html = "".join(f"<div class='card kpi'><div class=l>{e(label)}</div><div class=v>{v}</div>"
                       f"<div class=l>{e(sub)}</div></div>" for label, v, sub in kpis)
    sources_note = ", ".join(e(p) for p, _ in sources.stores)
    body = (f"<h1>Overview</h1><p class=sub>Live backend for new runs: {runtime_chip(platform.backend.name)}. "
            f"Reading runs from: {sources_note}.</p><div class=grid>{kpi_html}</div>"
            f"<h2>Runtimes side by side</h2>{runtime_table(stats)}"
            f"{runtime_notes({s['runtime'] for s in stats} | {platform.backend.name})}"
            f"<h2>Recent runs</h2>{runs_table(runs[:10], show_purpose=False)}"
            f"<p class=note><a href='/ui/runs'>All runs</a></p>"
            f"<h2>Team budgets this month <span class=tag>{e(platform.backend.name)}</span></h2>"
            "<table><tr><th>Team</th><th class=n>Spent</th><th class=n>Reserved</th><th class=n>Cap</th><th>Used</th></tr>"
            + "".join(team_rows) + "</table>"
            f"<h2>Registered agents <span class=tag>{e(platform.backend.name)}</span></h2>"
            + ("<table><tr><th>Agent</th><th>Remote ID</th><th>Version</th><th>Updated (UTC)</th></tr>"
               + agent_rows + "</table>" if agents else "<p class=muted>None yet.</p>"))
    return page("Overview", "/", body)


def runs_page(sources: RunSources, runtime: str = "", team: str = "", agent: str = "", purpose: str = "",
              status: str = "") -> str:
    every = sources.runs()
    runs = sources.runs(runtime=runtime, team=team, agent=agent, purpose=purpose, status=status)

    def select(name: str, current: str, values) -> str:
        opts = "".join(f"<option value='{e(v)}' {'selected' if v == current else ''}>{e(v)}</option>"
                       for v in sorted({v for v in values if v}))
        return f"<select name={name}><option value=''>all {name}s</option>{opts}</select>"

    filters = ("<form class=filters method=get>"
               + select("runtime", runtime, (r["runtime"] for r in every))
               + select("team", team, (r["team"] for r in every))
               + select("agent", agent, (r["agent"] for r in every))
               + select("purpose", purpose, (r["purpose"] for r in every))
               + select("status", status, (r["status"] for r in every))
               + "<button>Filter</button></form>")
    body = (f"<h1>Runs</h1><p class=sub>{len(runs)} of {len(every)} runs. Eval runs are tagged "
            f"<span class=tag>eval</span>.</p>{filters}<h2>By runtime</h2>{runtime_table(runtime_stats(runs))}"
            f"<h2>Runs</h2>{runs_table(runs)}")
    return page("Runs", "/ui/runs", body)


def run_page(sources: RunSources, run_id: str) -> str | None:
    found = sources.run(run_id)
    if not found:
        return None
    run, events = found
    s = runlog.summarize(events)
    url = runlog.console_url(run)
    meta = [
        ("Agent", f"{e(run['team'])}/{e(run['agent'])} v{run['agent_version']}"),
        ("Runtime", f"{runtime_chip(run['runtime'])} {e(runtime_label(run['runtime']))}"),
        ("Purpose", e(run["purpose"])),
        ("Status", f"{status_chip(run['status'])} <span class=muted>stop reason: {e(run['stop_reason'] or '–')}</span>"),
        ("Cost", f"{usd(run['cost_cents'])} of {usd(run['budget_cents'])} cap "
                 f"<span class=tag>{e(run['cost_source'] or 'reported by backend')}</span>"),
        ("Time", f"{secs(run['duration_ms'])} total, first action after {secs(run['first_action_ms'])}"),
        ("Model requests", f"{s['model_requests']} · {num(s['input_tokens'])} tokens in "
                           f"({num(s['cache_read_tokens'])} from cache) · {num(s['output_tokens'])} out"),
        ("Tool calls", f"{s['tool_calls']} ({s['tool_errors']} errors, {s['tools_denied']} denied): "
                       f"{e(', '.join(s['tools_used']) or 'none')}"),
        ("Session", f"<code>{e(run['session_id'] or '–')}</code>"
                    + (f" · <a href='{e(url)}' target=_blank>Open in Console</a> <span class=tag>Managed Agents only</span>"
                       if url else "")),
        ("Started", f"{e(run['created_at'])} · logged in <code>{e(run['source'])}</code>"),
    ]
    if run["error"]:
        meta.append(("Error", f"<span class=fail>{e(run['error'])}</span>"))
    meta_html = "".join(f"<dt>{k}</dt><dd style='margin:0'>{v}</dd>" for k, v in meta)
    rows = []
    for row in runlog.timeline(events):
        offset = f"+{row['offset_s']:.1f}s" if row["offset_s"] is not None else ""
        rows.append(f"<li class='k-{e(row['kind'])}'><span class=muted>{offset}</span><span class=k>{e(row['label'])}</span>"
                    f"<pre>{e(row['detail'])}</pre></li>")
    calls = runlog.tool_calls(events)
    call_rows = "".join(
        f"<tr><td>{e(c['name'])} <span class=tag>{e(c['kind'])}</span></td><td><code>{e(c['input'])}</code></td>"
        f"<td>{'<span class=fail>denied</span>' if c['denied'] else ('<span class=fail>error</span>' if c['is_error'] else 'ok')}</td>"
        f"<td class=n>{secs(c['duration_ms'])}</td></tr>" for c in calls)
    body = (f"<p class=sub><a href='/ui/runs'>← Runs</a></p><h1><code>{e(run['id'])}</code></h1>"
            f"<div class=card><dl class=meta>{meta_html}</dl></div>"
            + (f"<h2>Tool calls</h2><table><tr><th>Tool</th><th>Input</th><th>Result</th><th class=n>Time</th></tr>"
               f"{call_rows}</table>" if calls else "")
            + f"<h2>Timeline</h2><ul class=tl>{''.join(rows) or '<li>No events logged.</li>'}</ul>"
            f"<p class=note>Raw events: <a href='/runs/{e(run['id'])}/events'>JSON</a>"
            f" (only for runs in the platform's own database).</p>")
    return page(run["id"], "/ui/runs", body)


REFUSAL_LABELS = {
    "policy_rejected": "Spec rejected by policy",
    "budget_refused": "Run refused: team budget used up",
    "tool_denied": "Tool call denied",
    "tool_blocked": "Shared tool blocked by sharing rules",
}


def _refusal_detail(d: dict) -> str:
    detail = d["detail"]
    if d["kind"] == "policy_rejected":
        return "<br>".join(e(x) for x in detail.get("errors", []))
    if d["kind"] == "budget_refused":
        return (f"spent {usd(detail.get('spent_cents'))} + reserved {usd(detail.get('reserved_cents'))} "
                f"of {usd(detail.get('monthly_cents'))}")
    if d["kind"] == "tool_denied":
        why = ("needed human approval; runs are unattended" if detail.get("permission") == "ask"
               else "denied by the runtime's permission policy")
        return f"<code>{e(str(detail.get('tool')))}</code>: {why}"
    return f"<code>{e(str(detail.get('tool')))}</code>: {e(str(detail.get('reason', '')))}"


def _run_link(run_id: str | None) -> str:
    return f"<a href='/ui/runs/{e(run_id)}'><code>{e(run_id)}</code></a>" if run_id else "–"


def refusals_page(sources: RunSources, kind: str = "") -> str:
    every = sources.decisions(limit=1000)
    rows = [d for d in every if not kind or d["kind"] == kind]
    counts = {k: sum(1 for d in every if d["kind"] == k) for k in REFUSAL_LABELS}
    cards = "".join(
        f"<a class='card kpi' style='text-decoration:none;color:inherit' href='/ui/refusals?kind={k}'>"
        f"<div class=l>{e(label)}</div><div class=v>{counts[k]}</div></a>" for k, label in REFUSAL_LABELS.items())
    table_rows = "".join(
        f"<tr><td class=muted>{e(d['at'][:16].replace('T', ' '))}</td><td>{e(REFUSAL_LABELS.get(d['kind'], d['kind']))}</td>"
        f"<td>{e(d['team'] or '?')}/{e(d['agent'] or '?')}</td>"
        f"<td>{_run_link(d['run_id'])}</td>"
        f"<td>{_refusal_detail(d)}</td></tr>" for d in rows)
    body = (f"<h1>Refusals</h1><p class=sub>What the platform stopped: specs that broke policy, runs over budget, "
            f"and tool calls that were denied or blocked.{' Showing: ' + e(REFUSAL_LABELS.get(kind, kind)) + '. <a href=/ui/refusals>Show all</a>' if kind else ''}</p>"
            f"<div class=grid>{cards}</div><h2>Log</h2>"
            + ("<table><tr><th>When (UTC)</th><th>What</th><th>Agent</th><th>Run</th><th>Detail</th></tr>"
               + table_rows + "</table>" if rows else "<p class=muted>Nothing refused yet.</p>"))
    return page("Refusals", "/ui/refusals", body)
