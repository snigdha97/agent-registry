"""Evals: run one agent over a fixed set of cases and grade every answer.

    python -m registry eval data/metrics-summary
    python -m registry evals                     # past eval runs

A suite lives in evals/<team>/<agent>/cases/, with one folder per case: the
input file, and case.yaml, which says what a good answer must do.

Every case runs through the platform like any other run (policy, the eval
budget pool and the run log all apply), tagged purpose="eval", on whichever
runtime REGISTRY_BACKEND picks. Results are stored next to the runs, so the
dashboard can put several runtimes' scores side by side.

Graders are plain code checks. They test what can be checked exactly (did it
finish, is the verdict right, does it give the right total, did it call the
shared tool); they do not judge how well the answer is written. An agent's
`outcome` rubric does that on normal runs. It is off here, because it lets the
agent revise, and an eval should score the first try.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import runlog
from .service import Platform
from .spec import AgentSpec


@dataclass
class Case:
    id: str
    input: str
    tags: list[str]
    expect: dict


@dataclass
class Suite:
    key: str  # team/name, same as the agent it evaluates
    path: Path
    cases: list[Case] = field(default_factory=list)

    @classmethod
    def load(cls, key: str, root: str | Path = "evals") -> "Suite":
        path = Path(root) / key
        if not (path / "cases").is_dir():
            raise FileNotFoundError(f"no eval suite at {path}/cases")
        suite = cls(key, path)
        for case_dir in sorted(p for p in (path / "cases").iterdir() if p.is_dir()):
            meta = yaml.safe_load((case_dir / "case.yaml").read_text())
            suite.cases.append(Case(
                id=meta.get("id", case_dir.name),
                input=(case_dir / meta["input"]).read_text(),
                tags=meta.get("tags", []),
                expect=meta.get("expect", {}),
            ))
        return suite


# -- graders -----------------------------------------------------------------

def find_verdict(output: str) -> str | None:
    """What the answer's last "Verdict: ..." line says."""
    found = re.findall(r"^\W*verdict:\s*(.+)$", output.replace("*", ""), re.IGNORECASE | re.MULTILINE)
    return found[-1].strip(" .") if found else None


def grade(case: Case, run: dict, events: list[dict] | None = None) -> list[dict]:
    """One entry per check: {name, passed, detail}. `events` is the run's
    event log, needed for the tool checks."""
    output = run.get("output") or ""
    checks = [{"name": "completed", "passed": run.get("status") == "completed",
               "detail": run.get("status")}]

    if expected := case.expect.get("verdict"):
        got = find_verdict(output)
        checks.append({"name": "verdict", "passed": (got or "").lower() == expected.lower(),
                       "detail": f"expected {expected}, got {got or 'none'}"})

    for item in case.expect.get("must_find", []):
        hit = next((k for k in item["keywords"] if k.lower() in output.lower()), None)
        checks.append({"name": f"finds: {item['what']}", "passed": bool(hit),
                       "detail": f"matched '{hit}'" if hit else f"none of {item['keywords']}"})

    checks += grade_tools(case.expect.get("tools") or {}, events or [])
    return checks


def grade_tools(expect: dict, events: list[dict]) -> list[dict]:
    """Checks on the registry's shared custom tools, read from the run's events:
    which tools the agent called, with what input, and what came back."""
    if not expect:
        return []
    calls = runlog.tool_calls(events)
    checks = []
    for item in expect.get("must_call", []):
        tool, needle = item["tool"], item.get("input_contains")
        matching = [c for c in calls if c["name"] == tool and (not needle or needle.lower() in c["input"].lower())]
        made = [c["input"] for c in calls if c["name"] == tool]
        detail = (f"called with {matching[0]['input']}" if matching
                  else (f"called, but no input contains '{needle}': {made[:2]}" if made else "not called"))
        checks.append({"name": f"calls {tool}" + (f" with '{needle}'" if needle else ""),
                       "passed": bool(matching), "detail": detail})
        if matching and item.get("result_contains"):
            want = item["result_contains"]
            ok = any(want.lower() in (c["output_full"] or "").lower() for c in matching)
            checks.append({"name": f"{tool} result contains '{want}'", "passed": ok,
                           "detail": (matching[0]["output"] or "")[:120]})
    if expect.get("no_tool_errors"):
        # Shared tools only. A shell command that exits non-zero is normal: grep
        # does it when nothing matches, and the agent just carries on.
        errs = [c for c in calls if c["is_error"] and c["kind"] == "custom"]
        checks.append({"name": "no shared tool errors", "passed": not errs,
                       "detail": "; ".join(f"{c['name']}: {c['output']}" for c in errs)[:200]})
    return checks


# -- runner ------------------------------------------------------------------

def run_suite(platform: Platform, suite: Suite, reps: int = 1, agents_dir: str | Path = "agents",
              label: str | None = None, case_ids: list[str] | None = None, progress=None) -> str:
    """Run every case `reps` times on the platform's runtime. Returns the eval id."""
    team, _, name = suite.key.partition("/")
    spec = AgentSpec.from_file(Path(agents_dir) / team / f"{name}.yaml")
    registered = platform.register(spec)
    eval_id = f"eval_{uuid.uuid4().hex[:10]}"
    platform.store.create_eval_run(eval_id, suite.key, spec.key, registered.version, platform.backend.name,
                                   reps, label)
    cases = [c for c in suite.cases if not case_ids or c.id in case_ids]
    for case in cases:
        for rep in range(1, reps + 1):
            try:
                run = platform.launch(team, name, case.input, purpose="eval")
            except Exception as exc:  # e.g. the eval budget pool is used up
                run = {"id": None, "status": "failed", "output": "", "error": str(exc)}
            events = ([e["payload"] for e in platform.store.list_events(run["id"])] if run.get("id") else [])
            checks = grade(case, run, events)
            passed = all(c["passed"] for c in checks)
            platform.store.add_eval_result(eval_id, case.id, rep, run["id"], passed, checks, case.tags)
            if progress:
                progress(case, rep, passed, checks, run)
    platform.store.finish_eval_run(eval_id)
    return eval_id


def scorecard(results: list[dict]) -> dict:
    """Pass rate overall and per tag, plus cost and time, for one eval run."""
    def rate(rows):
        return round(100 * sum(r["passed"] for r in rows) / len(rows)) if rows else None

    tags = sorted({t for r in results for t in r["tags"]})
    durations = sorted(r["duration_ms"] for r in results if r["duration_ms"] is not None)
    return {
        "results": len(results),
        "passed": sum(r["passed"] for r in results),
        "pass_rate": rate(results),
        "by_tag": {t: rate([r for r in results if t in r["tags"]]) for t in tags},
        "cost_cents": sum(r["cost_cents"] or 0 for r in results),
        "median_duration_ms": durations[len(durations) // 2] if durations else None,
        "input_tokens": sum(r["input_tokens"] or 0 for r in results),
        "output_tokens": sum(r["output_tokens"] or 0 for r in results),
    }
