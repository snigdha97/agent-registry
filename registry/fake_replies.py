"""Stand-in answers for the offline FakeBackend, so demos and tests are free.

Each sample agent gets a small rule-based "analysis" of its real input. These
are not what Claude would say; they only exist so the platform can be shown
end to end with no API key. Every reply starts with "[fake backend]".
"""

from __future__ import annotations

import json
import re
from math import erfc, sqrt

FOOTER = "Run `ant auth login` (or set ANTHROPIC_API_KEY) for a real run."


def metrics_summary(prompt: str, tool_results: list[dict]) -> str:
    lookup = {r["metric"]: r for r in tool_results if r.get("found")}
    lines = [ln.split(",") for ln in prompt.splitlines() if "," in ln]
    header, rows = (lines[0], lines[1:]) if lines else ([], [])
    if len(rows) < 14:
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


REPLIES = {
    "metrics-summary": metrics_summary,
    "experiment-readout": experiment_readout,
}


def fake_tool_calls(prompt: str, specs: dict) -> list[tuple[str, dict]]:
    """Which shared tools the fake "agent" calls: metric_lookup, once for each
    metric named in the prompt. The real handler then runs on these inputs."""
    if "metric_lookup" not in specs:
        return []
    named = re.search(r"^Metric: (\w+)", prompt, re.MULTILINE)
    header = re.search(r"^date,(.+)$", prompt, re.MULTILINE)
    metrics = [named[1]] if named else header[1].split(",") if header else []
    return [("metric_lookup", {"metric": m}) for m in metrics]


def fake_reply(agent_name: str | None, prompt: str, tool_outputs: list[str]) -> str:
    if agent_name in REPLIES:
        body = REPLIES[agent_name](prompt, [json.loads(o) for o in tool_outputs])
    else:
        body = "There is no offline answer for this agent."
    return f"[fake backend] {body}\n{FOOTER}"
