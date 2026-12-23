"""The HTML dashboard: runs, run timelines, refusals and evals.

Runtime-neutral on purpose. The platform team is comparing several agent
runtimes, so every page groups or filters by `runtime` and measures each one
the same way, from the run's own events. Fields that only one runtime
provides (a cost Managed Agents reports itself, the Console session link)
are labelled as such.

Data can come from more than one database: the platform's own, plus any
listed in REGISTRY_DASHBOARD_DBS (comma-separated globs, default
`registry-*.db,.compare/*.db`). Each backend keeps its own database, so this
is how runs from Managed Agents and any future runtime end up side by side on
one page. Runs logged by the self-hosted loop, which this repo used to have,
still show up from their old databases.
"""

from __future__ import annotations

import glob
import html
import os
import statistics
from pathlib import Path

from . import evals as evals_mod
from . import runlog
from .spec import cents_to_usd
from .store import Store

e = html.escape

# The platform checks used to be an eval suite that kept its runs in separate
# "<db>.platform-eval.db" files. They are regular tests now, but old files may
# still be there: old eval results link to those runs, and they must not be
# counted as real ones.
SCRATCH_SUFFIX = ".platform-eval.db"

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
        "label": "Self-hosted loop (removed; old runs only)",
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
        paths = list(extra_paths if extra_paths is not None else self._paths_from_env())
        if primary.path != ":memory:":
            paths.append(str(Path(primary.path).with_name(Path(primary.path).stem + SCRATCH_SUFFIX)))
        for path in paths:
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
        stem = Path(path).name.split(".")[0]
        for prefix in ("registry-", "compare-"):
            if stem.startswith(prefix):
                return stem[len(prefix):]
        return None

    def _visible(self):
        """Stores whose runs and refusals count (see SCRATCH_SUFFIX)."""
        return [(p, s) for p, s in self.stores if not p.endswith(SCRATCH_SUFFIX)]

    def _tag(self, path: str, run: dict) -> dict:
        run = dict(run)
        run["runtime"] = run.get("runtime") or self._runtime_from_path(path)
        run["purpose"] = run.get("purpose") or "run"
        run["source"] = path
        return run

    def runs(self, limit: int = 500, **filters) -> list[dict]:
        rows = []
        for path, store in self._visible():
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

    def eval_runs(self) -> list[dict]:
        """Every eval run in every store, newest first, each with its results and scorecard."""
        rows = []
        for path, store in self.stores:
            for ev in store.list_eval_runs():
                results = store.list_eval_results(ev["id"])
                rows.append({**ev, "source": path, "results": results, "card": evals_mod.scorecard(results)})
        rows.sort(key=lambda ev: ev["started_at"], reverse=True)
        return rows

    def eval_run(self, eval_id: str) -> dict | None:
        return next((ev for ev in self.eval_runs() if ev["id"] == eval_id), None)

    def decisions(self, limit: int = 200) -> list[dict]:
        rows = []
        for path, store in self._visible():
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
.k-grader .k{color:var(--warn)} .k-stop .k{color:var(--ok)} .k-model .k{color:var(--muted)}
.note{font-size:12px;color:var(--muted);margin-top:8px}
dl.meta{display:grid;grid-template-columns:160px 1fr;gap:4px 12px;margin:0} dl.meta dt{color:var(--muted)}
.pass{color:var(--ok);font-weight:600} .fail{color:var(--bad);font-weight:600}
td.cell{text-align:center;font-weight:600;font-variant-numeric:tabular-nums} td.c-all{background:#dcfce7;color:#166534}
td.c-none{background:#fee2e2;color:#991b1b} td.c-some{background:#fef3c7;color:#92400e}
@media (prefers-color-scheme:dark){td.c-all{background:#14532d;color:#bbf7d0} td.c-none{background:#7f1d1d;color:#fecaca}
td.c-some{background:#78350f;color:#fde68a}}
.score{display:flex;align-items:center;gap:8px} .score .bar{flex:1;max-width:140px}
details summary{cursor:pointer;color:var(--accent)} details pre{white-space:pre-wrap;font:12px/1.45 ui-monospace,monospace;
background:var(--chip);padding:8px;border-radius:6px;margin:6px 0 0}
ul.checks{margin:0;padding:0;list-style:none} ul.checks li{font-size:12px}
"""

NAV = [("/", "Overview"), ("/ui/runs", "Runs"), ("/ui/evals", "Evals"), ("/ui/refusals", "Refusals")]


def page(title: str, active: str, body: str) -> str:
    links = "".join(f"<a href='{href}' class='{'on' if href == active else ''}'>{label}</a>"
                    for href, label in NAV)
    return (f"<!doctype html><html><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'><title>{e(title)} · Agent Registry</title>"
            f"<style>{CSS}</style></head><body><header><div class=wrap><b>Agent Registry</b><nav>{links}</nav>"
            f"</div></header><main class=wrap>{body}</main></body></html>")


def runs_table(runs: list[dict], show_purpose: bool = True, empty: str = "No runs yet.") -> str:
    if not runs:
        return f"<p class=muted>{empty}</p>"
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


def runtime_table(stats: list[dict], empty: str = "No runs yet.") -> str:
    if not stats:
        return f"<p class=muted>{empty}</p>"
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

    # Picking an option applies it straight away; the button is only for browsers without JavaScript.
    def select(name: str, current: str, values, plural: str = "") -> str:
        opts = "".join(f"<option value='{e(v)}' {'selected' if v == current else ''}>{e(v)}</option>"
                       for v in sorted({v for v in values if v}))
        return (f"<select name={name} onchange='this.form.submit()'>"
                f"<option value=''>all {plural or name + 's'}</option>{opts}</select>")

    filters = ("<form class=filters method=get>"
               + select("runtime", runtime, (r["runtime"] for r in every))
               + select("team", team, (r["team"] for r in every))
               + select("agent", agent, (r["agent"] for r in every))
               + select("purpose", purpose, (r["purpose"] for r in every))
               + select("status", status, (r["status"] for r in every), "statuses")
               + "<noscript><button>Filter</button></noscript></form>"
               # After the Back button, show the filters this page was built with, not the last pick.
               "<script>addEventListener('pageshow',()=>document.querySelector('form.filters').reset())</script>")
    empty = "No runs match these filters." if every else "No runs yet."
    body = (f"<h1>Runs</h1><p class=sub>{len(runs)} of {len(every)} runs. Eval runs are tagged "
            f"<span class=tag>eval</span>.</p>{filters}<h2>By runtime</h2>{runtime_table(runtime_stats(runs), empty)}"
            f"<h2>Runs</h2>{runs_table(runs, empty=empty)}")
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
    if verdicts := runlog.grader_verdicts(events):
        meta.append(("Grader", e(", then ".join(f"draft {v['draft']}: {v['result'].replace('_', ' ')}" for v in verdicts))
                     + " <span class=tag>Managed Agents only</span>"))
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


# -- evals -----------------------------------------------------------------------

KNOWN_RUNTIMES = ["managed-agents"]

SUITE_NOTES = {
    "data/metrics-summary": "Does the Data agent get the weekly totals right, and spot the odd day?",
    "product/experiment-readout": "Does the Product agent call a clear winner, and say it is too early when there "
                                  "is too little data?",
}


def _pct(p) -> str:
    return "–" if p is None else f"{p}%"


def _score(p) -> str:
    if p is None:
        return "–"
    return f"<div class=score><b>{p}%</b><div class=bar><span style='width:{p}%'></span></div></div>"


def _cell(passed: int, total: int) -> str:
    cls = "c-all" if passed == total else ("c-none" if passed == 0 else "c-some")
    return f"<td class='cell {cls}'>{passed}/{total}</td>"


def evals_page(sources: RunSources) -> str:
    every = sources.eval_runs()
    if not every:
        body = ("<h1>Evals</h1><p class=sub>No eval runs yet.</p><div class=card>Run one offline:"
                "<pre>REGISTRY_BACKEND=fake python -m registry eval data/metrics-summary</pre></div>")
        return page("Evals", "/ui/evals", body)
    parts = ["<h1>Evals</h1><p class=sub>Each suite runs one agent over fixed cases and grades every answer with "
             "code checks. Same cases, same graders, whatever the runtime, so scores line up side by side.</p>"]
    # Suites that are still in the repo first, then old results.
    for suite in sorted({ev["suite"] for ev in every}, key=lambda name: (name not in SUITE_NOTES, name)):
        runs = [ev for ev in every if ev["suite"] == suite]
        latest: dict[str, dict] = {}
        for ev in runs:  # newest first, so the first per runtime is its latest
            latest.setdefault(ev["runtime"], ev)
        tags = sorted({t for ev in latest.values() for t in ev["card"]["by_tag"]})
        head = "".join(f"<th class=n>{e(t)}</th>" for t in tags)
        rows = []
        for rt, ev in sorted(latest.items()):
            c = ev["card"]
            rows.append(
                f"<tr><td>{runtime_chip(rt)}</td><td>{_score(c['pass_rate'])}<span class=muted>{c['passed']}/{c['results']} "
                f"answers</span></td>" + "".join(f"<td class=n>{_pct(c['by_tag'].get(t))}</td>" for t in tags)
                + f"<td class=n>{usd(c['cost_cents'])}</td><td class=n>{secs(c['median_duration_ms'])}</td>"
                f"<td class=n>{num(c['input_tokens'])} / {num(c['output_tokens'])}</td>"
                f"<td><a href='/ui/evals/{e(ev['id'])}'>{e(ev['started_at'][:16].replace('T', ' '))}</a>"
                f"<br><span class=muted>v{ev['agent_version'] or '?'} · {ev['reps']} rep(s)"
                f"{' · ' + e(ev['label']) if ev['label'] else ''}</span></td></tr>")
        missing = [rt for rt in KNOWN_RUNTIMES if rt not in latest and suite in SUITE_NOTES]
        hint = "".join(
            f"<p class=note>{runtime_chip(rt)} not evaluated yet. On your machine: "
            f"<code>REGISTRY_BACKEND={e(rt)} python -m registry eval {e(suite)} --reps 2</code></p>" for rt in missing)
        about = SUITE_NOTES.get(suite, "Old results: this suite is no longer in the repo.")
        parts.append(
            f"<h2>{e(suite)}: latest score per runtime</h2><p class=sub>{e(about)}</p><table><tr><th>Runtime</th><th>Pass rate</th>{head}"
            "<th class=n>Cost</th><th class=n>Median time</th><th class=n>Tokens in / out</th><th>Run</th></tr>"
            + "".join(rows) + f"</table>{hint}")

        # Case by runtime: which cases each runtime gets right.
        rts = sorted(latest)
        case_ids = sorted({r["case_id"] for ev in latest.values() for r in ev["results"]})
        matrix = []
        for cid in case_ids:
            tags_for = next((r["tags"] for ev in latest.values() for r in ev["results"] if r["case_id"] == cid), [])
            cells = []
            for rt in rts:
                rs = [r for r in latest[rt]["results"] if r["case_id"] == cid]
                cells.append(_cell(sum(r["passed"] for r in rs), len(rs)) if rs else "<td class=cell>–</td>")
            matrix.append(f"<tr><td>{e(cid)}</td><td class=muted>{e(', '.join(tags_for))}</td>{''.join(cells)}</tr>")
        parts.append(
            "<h2>Cases by runtime</h2><table><tr><th>Case</th><th>Tags</th>"
            + "".join(f"<th class=cell>{runtime_chip(rt)}</th>" for rt in rts) + "</tr>" + "".join(matrix) + "</table>"
            "<p class=note>Each cell is answers passed out of reps. Open a run above to see why a case failed.</p>")

        hist = "".join(
            f"<tr><td><a href='/ui/evals/{e(ev['id'])}'><code>{e(ev['id'])}</code></a></td><td>{runtime_chip(ev['runtime'])}</td>"
            f"<td>v{ev['agent_version'] or '?'}</td><td>{e(ev['label'] or '')}</td><td class=n>{_pct(ev['card']['pass_rate'])}</td>"
            f"<td class=n>{ev['card']['passed']}/{ev['card']['results']}</td><td class=n>{usd(ev['card']['cost_cents'])}</td>"
            f"<td class=muted>{e(ev['started_at'][:16].replace('T', ' '))}</td></tr>" for ev in runs)
        parts.append("<h2>History</h2><table><tr><th>Eval run</th><th>Runtime</th><th>Agent version</th><th>Label</th>"
                     "<th class=n>Pass rate</th><th class=n>Passed</th><th class=n>Cost</th><th>Started (UTC)</th></tr>"
                     + hist + "</table>")
    if any(ev["runtime"] == "fake" for ev in every):
        parts.append("<p class=note>The fake runtime answers with a few regex rules, not a model. Its score shows "
                     "the harness works, not how good Claude is.</p>")
    return page("Evals", "/ui/evals", "".join(parts))


def eval_run_page(sources: RunSources, eval_id: str) -> str | None:
    ev = sources.eval_run(eval_id)
    if ev is None:
        return None
    c = ev["card"]
    tags = "".join(f"<div class='card kpi'><div class=l>{e(t)}</div><div class=v>{_pct(p)}</div></div>"
                   for t, p in c["by_tag"].items())
    rows = []
    for r in ev["results"]:
        checks = "".join(f"<li class={'pass' if ch['passed'] else 'fail'}>{'✓' if ch['passed'] else '✗'} "
                         f"<span style='font-weight:400;color:var(--fg)'>{e(ch['name'])}</span>"
                         f"<span class=muted> {e(ch['detail'] or '')}</span></li>" for ch in r["checks"])
        answer = (f"<details><summary>Answer</summary><pre>{e(r['output'] or '')}</pre></details>"
                  if r.get("output") else "")
        run_link = (f"<a href='/ui/runs/{e(r['run_id'])}'><code>{e(r['run_id'])}</code></a>" if r["run_id"] else "–")
        rows.append(f"<tr><td>{e(r['case_id'])}<br><span class=muted>#{r['rep']} · {e(', '.join(r['tags']))}</span></td>"
                    f"<td class={'pass' if r['passed'] else 'fail'}>{'pass' if r['passed'] else 'fail'}</td>"
                    f"<td><ul class=checks>{checks}</ul>{answer}</td><td>{run_link}</td>"
                    f"<td class=n>{usd(r['cost_cents'])}</td><td class=n>{secs(r['duration_ms'])}</td></tr>")
    body = (f"<p class=sub><a href='/ui/evals'>← Evals</a></p><h1>{e(ev['suite'])} on {runtime_chip(ev['runtime'])}</h1>"
            f"<p class=sub><code>{e(ev['id'])}</code>{f' · agent v' + str(ev['agent_version']) if ev['agent_version'] else ''} · {ev['reps']} rep(s) · "
            f"{e(ev['started_at'])}{' · ' + e(ev['label']) if ev['label'] else ''}</p>"
            f"<div class=grid><div class='card kpi'><div class=l>Pass rate</div><div class=v>{_pct(c['pass_rate'])}</div>"
            f"<div class=l>{c['passed']} of {c['results']} answers</div></div>"
            f"<div class='card kpi'><div class=l>Cost</div><div class=v>{usd(c['cost_cents'])}</div>"
            f"<div class=l>{e(RUNTIMES.get(ev['runtime'], {}).get('cost', 'reported by backend'))}</div></div>"
            f"<div class='card kpi'><div class=l>Median time per case</div><div class=v>{secs(c['median_duration_ms'])}</div></div>"
            f"</div><h2>Pass rate by tag</h2><div class=grid>{tags}</div>"
            "<h2>Cases</h2><table><tr><th>Case</th><th>Result</th><th>Checks</th><th>Run</th><th class=n>Cost</th>"
            "<th class=n>Time</th></tr>" + "".join(rows) + "</table>")
    return page(ev["id"], "/ui/evals", body)
