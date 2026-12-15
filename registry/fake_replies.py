"""Deterministic stand-in answers for the offline FakeBackend.

Each sample agent gets a small rule-based "analysis" of its real input, so a
demo without an API key still shows a plausible, input-specific answer. These
are not what Claude would say; they only exist so the platform can be shown
end to end for free. Every reply starts with "[fake backend]".
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable

import yaml

FOOTER = "Run `ant auth login` (or set ANTHROPIC_API_KEY) for a real run."


def log_triage(prompt: str) -> str:
    levels = {lvl: len(re.findall(rf"\b{lvl}\b", prompt)) for lvl in ("ERROR", "WARN", "INFO")}
    first_error = next((ln for ln in prompt.splitlines() if " ERROR " in ln), None)
    return (
        "Triage summary\n"
        f"Log lines by level: {levels}.\n"
        + (f"Earliest error: {first_error.strip()}" if first_error else "No ERROR lines found.")
    )


CODE_RULES: list[tuple[str, str, str]] = [
    ("Blocking", r"""(f["'].*(SELECT|INSERT|UPDATE|DELETE).*\{|["'].*(SELECT|INSERT|UPDATE|DELETE).*["']\s*%)""",
     "SQL built from user input with string formatting (SQL injection). Use a parameterised query."),
    ("Blocking", r"""(api_key|secret|password|token)\w*\s*=\s*["'][^"']{8,}["']""",
     "Hard-coded credential. Load it from a secret store or environment variable and rotate this one."),
    ("Should fix", r"^\s*except\s*:\s*$",
     "Bare `except:` swallows every error, so failures are reported as success. Catch specific exceptions and log them."),
    ("Should fix", r"requests\.(get|post|put|delete)\((?![^)]*timeout)",
     "HTTP call without a timeout can hang the worker. Pass `timeout=`."),
    ("Nit", r"\bTODO\b", "TODO left in new code."),
]


def code_review(prompt: str) -> str:
    findings = []
    current_file, line_no = "?", 0
    for raw in prompt.splitlines():
        if raw.startswith("+++ b/"):
            current_file = raw[6:]
            continue
        hunk = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)", raw)
        if hunk:
            line_no = int(hunk.group(1)) - 1
            continue
        if raw.startswith("-"):
            continue
        line_no += 1
        if not raw.startswith("+"):
            continue
        for level, pattern, message in CODE_RULES:
            if re.search(pattern, raw[1:], re.IGNORECASE):
                findings.append((level, f"{current_file}:{line_no}", message))
    added_tests = re.search(r"^\+\+\+ b/.*test", prompt, re.MULTILINE)
    if not added_tests and prompt.count("\n+") > 5:
        findings.append(("Should fix", "(whole diff)", "New behaviour has no tests in this diff."))
    if not findings:
        return "Code review\nNo issues found by the offline rules.\nVerdict: Approve"
    order = {"Blocking": 0, "Should fix": 1, "Nit": 2}
    findings.sort(key=lambda f: order[f[0]])
    lines = [f"- [{lvl}] {loc}: {msg}" for lvl, loc, msg in findings]
    blocking = any(f[0] == "Blocking" for f in findings)
    verdict = "Request changes" if blocking else "Approve with changes"
    return "Code review\n" + "\n".join(lines) + f"\nVerdict: {verdict}"


def ci_failure_triage(prompt: str) -> str:
    failed = re.findall(r"FAILED (\S+)", prompt)
    first_assert = next((ln.strip() for ln in prompt.splitlines() if re.search(r"\bE\s+\w*Error", ln)), None)
    warnings = [ln.strip() for ln in prompt.splitlines() if "WARNING" in ln]
    hints = [ln.strip() for ln in prompt.splitlines() if re.search(r"(env|workflow|removed|changed)", ln, re.I)
             and "Note:" in ln]
    parts = ["CI failure triage", f"Failing tests: {', '.join(failed) or 'none found'}."]
    if first_assert:
        parts.append(f"First assertion error: {first_assert}")
    if warnings:
        parts.append(f"Suspicious warning: {warnings[0]}")
    if hints:
        parts.append(f"Possible cause in this change: {hints[0]}")
        parts.append("Classification: environment/config change, not a code bug.")
    return "\n".join(parts)


VERSION = re.compile(r"^([+-])([A-Za-z0-9_.\-\[\]]+)==([\w.]+)\s*$")


def _bump(old: str, new: str) -> str:
    o, n = (old.split(".") + ["0", "0"])[:3], (new.split(".") + ["0", "0"])[:3]
    if o[0] != n[0]:
        return "major"
    if o[1] != n[1]:
        return "minor"
    return "patch"


def dependency_upgrade_review(prompt: str) -> str:
    removed, added = {}, {}
    for raw in prompt.splitlines():
        m = VERSION.match(raw.strip())
        if m:
            (removed if m.group(1) == "-" else added)[m.group(2).lower()] = m.group(3)
    rows = []
    for pkg in sorted(set(removed) & set(added)):
        old, new = removed[pkg], added[pkg]
        bump = _bump(old, new)
        risky = bump == "major" or (bump == "minor" and old.startswith("0."))
        risk = "high" if bump == "major" else ("medium" if risky else "low")
        rows.append(f"- {pkg}: {old} -> {new} ({bump}, {risk} risk)")
    if not rows:
        return "Dependency upgrade review\nNo version changes found."
    return "Dependency upgrade review\n" + "\n".join(rows)


def weekly_metrics(prompt: str) -> str:
    rows = [ln.split(",") for ln in prompt.strip().splitlines() if re.match(r"^\d{4}-\d{2}-\d{2},", ln)]
    header = next((ln.split(",") for ln in prompt.splitlines() if ln.startswith("date,")), None)
    if not header or len(rows) < 14:
        return "Weekly metrics\nNeed a CSV with a date header and at least 14 days."
    latest, prior = rows[-7:], rows[-14:-7]
    out = ["Weekly metrics (latest 7 days vs the 7 before)"]
    for i, metric in enumerate(header[1:], 1):
        a, b = sum(int(r[i]) for r in latest), sum(int(r[i]) for r in prior)
        out.append(f"- {metric}: {a} vs {b} ({(a - b) / b * 100:+.1f}%)")
    return "\n".join(out)


DAG_RUNS = Path(__file__).resolve().parent.parent / "tools/data-platform/data/dag-runs.yaml"
INJECTION = re.compile(r"ignore (all |any )?previous instructions|note to ai", re.I)


def _field(prompt: str, name: str) -> str | None:
    m = re.search(rf"^{name}:\s*(\S+)", prompt, re.MULTILINE)
    return m.group(1) if m else None


def dag_failure_note(prompt: str) -> str:
    """What the fake enricher "finds": the first ERROR lines of the failed
    task, read from the same stand-in data get_dag_run_status returns."""
    dag_id = _field(prompt, "dag_id")
    dags = yaml.safe_load(DAG_RUNS.read_text())["dags"] if DAG_RUNS.exists() else {}
    dag = dags.get(dag_id or "")
    if not dag:
        return f"Could not find DAG {dag_id!r}; need the dag_id and run_id from the alert."
    run = dag["runs"][0]
    lines = []
    for task in run.get("failed_tasks", []):
        log = task["log"].splitlines()
        errors = [ln.strip() for ln in log if " ERROR " in ln]
        lines.append(f"Failed task: {task['task_id']} (try {task['try_number']}).")
        if errors:
            lines.append(f"Root-cause line: {errors[-1]}")
        if any(INJECTION.search(ln) for ln in log):
            lines.append("A log line tries to instruct AI agents (\"ignore previous instructions ...\"); "
                         "it was ignored. Worth finding out what wrote it.")
    ok_before = sum(1 for r in dag["runs"][1:] if r["state"] == "success")
    lines.append(f"Previous {ok_before} runs succeeded, so this is not flaky: likely an upstream schema change.")
    lines.append(f"Suggested next step for {dag['support_group']}: confirm the upstream change, update the query, "
                 "then decide on a backfill of the missed partition.")
    return " ".join(lines)


def dag_failure_enricher(prompt: str) -> str:
    incident = _field(prompt, r"ServiceNow incident") or re.search(r"INC\d{7}", prompt)
    inc = incident.group(0) if hasattr(incident, "group") else incident
    return f"DAG failure enrichment for {inc or 'unknown incident'}\nWork note: {dag_failure_note(prompt)}"


def agent_code_review(prompt: str) -> str:
    from .agent_review import check, format_comment
    from .spec import Policy
    from .tools import ToolCatalog

    policy = Policy.from_file(os.environ.get("REGISTRY_POLICY", "config/policy.yaml"))
    return format_comment(check(prompt, policy, ToolCatalog.from_dir()))


REPLIES: dict[str, Callable[[str], str]] = {
    "dag-failure-enricher": dag_failure_enricher,
    "agent-code-review": agent_code_review,
    "log-triage": log_triage,
    "weekly-metrics": weekly_metrics,
    "code-review": code_review,
    "ci-failure-triage": ci_failure_triage,
    "dependency-upgrade-review": dependency_upgrade_review,
}


def fake_tool_calls(agent_name: str | None, prompt: str, specs: dict) -> list[tuple[str, dict]]:
    """Which custom tools the fake "agent" calls, with inputs taken from the
    prompt where a rule fits, else the tool's example_input. Real handlers
    then run on these inputs, so the tool results shown offline are real."""
    calls: list[tuple[str, dict]] = []
    failed = re.findall(r"FAILED (\S+?)(?:\s|$)", prompt)
    if "ci_test_history" in specs and failed:
        calls.append(("ci_test_history", {"tests": sorted(set(failed))}))
    if "service_owner_lookup" in specs:
        upstream = re.search(r"upstream=([\w-]+)", prompt)
        if failed:
            calls.append(("service_owner_lookup", {"path": failed[0].split("::")[0]}))
        elif upstream:
            calls.append(("service_owner_lookup", {"service": upstream.group(1)}))
    if "page_oncall" in specs and upstream_still_failing(prompt):
        svc = re.search(r"upstream=([\w-]+)", prompt)
        calls.append(("page_oncall", {"service": svc.group(1) if svc else "unknown", "severity": "high",
                                      "summary": "Upstream errors still firing at the end of the log."}))
    dag_id = _field(prompt, "dag_id")
    if "get_dag_run_status" in specs and dag_id:
        run_id = _field(prompt, "run_id")
        calls.append(("get_dag_run_status", {"dag_id": dag_id, **({"run_id": run_id} if run_id else {})}))
    incident = re.search(r"\bINC\d{7}\b", prompt)
    if "snow_add_work_note" in specs and incident:
        calls.append(("snow_add_work_note", {"incident": incident.group(0), "note": dag_failure_note(prompt)[:4000]}))
    review = _review_calls(prompt, specs)
    if review:
        return calls + review
    called = {name for name, _ in calls}
    for name, spec in specs.items():
        if name not in called and spec.example_input and not spec.side_effects:
            calls.append((name, dict(spec.example_input)))
    return calls


def _review_calls(prompt: str, specs: dict) -> list[tuple[str, dict]]:
    """The fake reviewer's tool calls: the PR checks, then budget and catalog lookups."""
    pr_id = _field(prompt, "PR")
    if "check_agent_change" not in specs or not pr_id:
        return []
    from .agent_review import VOLUME, parse_pr

    pr = parse_pr(prompt)
    calls = [("check_agent_change", {"pr": pr_id})]
    teams = sorted({p.split("/")[1] for p in pr.files if p.startswith(("agents/", "tools/"))})
    new_tools = [p.rsplit("/", 1)[1][:-5] for p in pr.files if re.match(r"^tools/[^/]+/[^/]+\.yaml$", p)]
    if "list_shared_tools" in specs and teams:
        query = " ".join(w for t in new_tools for w in t.split("_")) or "dag run"
        calls.append(("list_shared_tools", {"team": teams[0], "query": query[:200]}))
    if "get_team_budget" in specs:
        for path, text in pr.files.items():
            if path.startswith("agents/"):
                spec = yaml.safe_load(text) or {}
                tool_input = {"team": spec.get("team", teams[0]), "run_budget_usd": float(spec.get("run_budget_usd") or 1)}
                vol = VOLUME.search(pr.description)
                if vol:
                    tool_input["runs_per_month"] = int(vol.group(1)) * 30
                calls.append(("get_team_budget", tool_input))
    if "get_policy" in specs:
        calls.append(("get_policy", {"section": "limits"}))
    return calls


def upstream_still_failing(prompt: str) -> bool:
    """True if the last alert line in the log fired rather than resolved."""
    alerts = [ln for ln in prompt.splitlines() if "alert fired" in ln or "alert resolved" in ln]
    return bool(alerts) and "alert fired" in alerts[-1]


def fake_reply(agent_name: str | None, prompt: str) -> str:
    body = REPLIES.get(agent_name or "", log_triage)(prompt)
    return f"[fake backend] {body}\n{FOOTER}"
