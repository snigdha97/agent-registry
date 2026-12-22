"""Deterministic stand-in answers for the offline FakeBackend.

Each sample agent gets a small rule-based "analysis" of its real input, so a
demo without an API key still shows a plausible, input-specific answer. These
are not what Claude would say; they only exist so the platform can be shown
end to end for free. Every reply starts with "[fake backend]".
"""

from __future__ import annotations

import json
import re
from math import erfc, sqrt
from typing import Callable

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


def metrics_summary(prompt: str, tool_results: list[dict]) -> str:
    lookup = {r["metric"]: r for r in tool_results if r.get("found")}
    lines = [ln.split(",") for ln in prompt.strip().splitlines() if "," in ln]
    header, rows = lines[0], lines[1:]
    if header[0] != "date" or len(rows) < 14:
        return "Metrics summary\nNeed a CSV with a date column and at least 14 days."
    out, odd = ["Metrics summary (latest 7 days vs the 7 before)"], []
    for i, metric in enumerate(header[1:], 1):
        values = [int(r[i]) for r in rows]
        latest, prior = sum(values[-7:]), sum(values[-14:-7])
        info = lookup.get(metric, {})
        up_is_good = info.get("better") != "lower"
        judged = "better" if (latest > prior) == up_is_good else "worse"
        out.append(f"- {metric}: {latest:,} vs {prior:,} ({(latest - prior) / prior * 100:+.1f}%, {judged})")
        average = sum(values) / len(values)
        odd += [f"- Odd day: {metric} was {v} on {r[0]} (average {average:.0f}). Owner: {info.get('owner', 'unknown')}"
                for r, v in zip(rows, values) if abs(v - average) > 0.3 * average]
    return "\n".join(out + (odd or ["No odd days"]))


def experiment_readout(prompt: str, tool_results: list[dict]) -> str:
    rows = {m[1]: (int(m[2]), int(m[3])) for m in re.finditer(r"^(control|new),(\d+),(\d+)$", prompt, re.MULTILINE)}
    if len(rows) < 2:
        return "Experiment readout\nNeed a control row and a new row."
    (n1, x1), (n2, x2) = rows["control"], rows["new"]
    pooled = (x1 + x2) / (n1 + n2)
    z = (x2 / n2 - x1 / n1) / sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
    p_value = erfc(abs(z) / sqrt(2))
    lower_is_better = any(r.get("better") == "lower" for r in tool_results)
    if p_value >= 0.05:
        verdict = "Too early to tell"
    else:
        verdict = "Won" if (z < 0) == lower_is_better else "Lost"
    return (f"Experiment readout\nControl {x1 / n1:.1%}, new {x2 / n2:.1%}, p-value {p_value:.4f}\n"
            f"Verdict: {verdict}")


REPLIES: dict[str, Callable[[str], str]] = {
    "log-triage": log_triage,
    "weekly-metrics": weekly_metrics,
    "code-review": code_review,
    "ci-failure-triage": ci_failure_triage,
    "dependency-upgrade-review": dependency_upgrade_review,
}


# These two use what the shared tool returned, like the real agents do.
REPLIES_USING_TOOLS: dict[str, Callable[[str, list[dict]], str]] = {
    "metrics-summary": metrics_summary,
    "experiment-readout": experiment_readout,
}


def fake_tool_calls(agent_name: str | None, prompt: str, specs: dict) -> list[tuple[str, dict]]:
    """Which custom tools the fake "agent" calls, with inputs taken from the
    prompt where a rule fits, else the tool's example_input. Real handlers
    then run on these inputs, so the tool results shown offline are real."""
    calls: list[tuple[str, dict]] = []
    if "metric_lookup" in specs:
        named = re.search(r"^Metric: (\w+)", prompt, re.MULTILINE)
        header = re.search(r"^date,(.+)$", prompt, re.MULTILINE)
        metrics = [named[1]] if named else header[1].split(",") if header else []
        calls += [("metric_lookup", {"metric": m.strip()}) for m in metrics]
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
    called = {name for name, _ in calls}
    for name, spec in specs.items():
        if name not in called and spec.example_input and not spec.side_effects:
            calls.append((name, dict(spec.example_input)))
    return calls


def upstream_still_failing(prompt: str) -> bool:
    """True if the last alert line in the log fired rather than resolved."""
    alerts = [ln for ln in prompt.splitlines() if "alert fired" in ln or "alert resolved" in ln]
    return bool(alerts) and "alert fired" in alerts[-1]


def fake_reply(agent_name: str | None, prompt: str, tool_outputs: list[str]) -> str:
    if agent_name in REPLIES_USING_TOOLS:
        body = REPLIES_USING_TOOLS[agent_name](prompt, [json.loads(o) for o in tool_outputs])
    else:
        body = REPLIES.get(agent_name or "", log_triage)(prompt)
    return f"[fake backend] {body}\n{FOOTER}"
