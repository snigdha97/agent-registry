"""Mechanical checks for a pull request that adds or changes agents or shared tools.

The platform/agent-code-review agent calls these through the
platform/check_agent_change tool, so the things a linter can decide
(policy, sharing, secrets, missing timeouts, missing evidence) are never
missed, and the model spends its effort on judgment: is the prompt safe, is
the tool really least privilege, is this a duplicate of something we have.

The offline fake backend also formats these findings as the review comment.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path

import yaml

from . import policy as policy_rules
from .spec import AgentSpec, Policy, usd_to_cents
from .tools import ToolCatalog, ToolSpec

AREAS = ["Tools and permissions", "Prompt and spec", "Cost and safety", "Tool code", "Evidence"]
LEVELS = {"Blocking": 0, "Should fix": 1, "Nit": 2}

SECRET = re.compile(
    r"""(?ix)
    (?:api[_-]?key|secret|password|passwd|token|bearer)\w*\s*[:=]\s*["'][^"'\s]{12,}["']
    | \b(?:sk-ant-|ghp_|github_pat_|xox[bp]-|AKIA)[A-Za-z0-9_-]{8,}
    | -----BEGIN\ [A-Z ]*PRIVATE\ KEY-----
    """
)
WRITE_CALL = re.compile(r"\b(?:requests|httpx|session|client)\.(post|put|patch|delete)\(")
WRITE_VERB = re.compile(r"^(add|update|create|delete|remove|close|trigger|send|page|write|set|restart|retry|run)_")
HTTP_CALL = re.compile(r"\b(?:requests|httpx)\.(get|post|put|patch|delete|request)\(")
SWALLOW = re.compile(r"except(\s+Exception)?(\s+as\s+\w+)?\s*:\s*\n\s*(pass|return\s+[\"'{]|return\s+True)")
UNTRUSTED = re.compile(r"untrusted|treat .{0,40} as data|never follow instructions|not instructions", re.I)
LIMITS = re.compile(r"\b(never|do not|don't|only)\b", re.I)
VOLUME = re.compile(r"(\d+)\s*(?:runs?|failures?|alerts?|tickets?|incidents?|PRs?)?\s*(?:/|per|a)\s*day", re.I)
WORD = re.compile(r"[a-z]{3,}")
STOP = set("""the and for with use this that when from your are not one its into have has will
was can any all but only out get given pass returns return each more most must than then them
they what which who why how does also just about after before back come came use used using""".split())


@dataclass
class Finding:
    level: str  # Blocking | Should fix | Nit
    area: str  # one of AREAS
    where: str
    message: str


@dataclass
class PullRequest:
    id: str = ""
    title: str = ""
    description: str = ""
    files: dict[str, str] = field(default_factory=dict)  # path -> new content (added + context lines)
    added_lines: dict[str, list[tuple[int, str]]] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    new_files: list[str] = field(default_factory=list)


def parse_pr(text: str) -> PullRequest:
    """Parse a PR as `PR: <id>` / `Title:` header lines, a free-text
    description, then a unified diff (what `git diff` or GitHub's .diff URL gives)."""
    head, sep, diff = text.partition("\ndiff --git ")
    if not sep and text.startswith("diff --git "):
        head, diff = "", text[len("diff --git "):]
    pr = PullRequest()
    desc = []
    for line in head.splitlines():
        if m := re.match(r"^PR:\s*(\S+)", line):
            pr.id = m.group(1)
        elif m := re.match(r"^Title:\s*(.+)", line):
            pr.title = m.group(1).strip()
        else:
            desc.append(line)
    pr.description = "\n".join(desc).strip()
    blocks = ("diff --git " + diff).split("\ndiff --git ") if diff else []
    for block in blocks:
        lines = block.splitlines()
        m = re.match(r"(?:diff --git )?a/(\S+) b/(\S+)", lines[0])
        if not m:
            continue
        path = m.group(2)
        if any(ln.startswith("+++ /dev/null") for ln in lines[:5]):
            pr.deleted.append(m.group(1))
            continue
        if any(ln.startswith("new file mode") for ln in lines[:4]):
            pr.new_files.append(path)
        content, added, line_no = [], [], 0
        for ln in lines[1:]:
            if ln.startswith(("+++", "---", "index ", "new file", "deleted file", "similarity", "rename ")):
                continue
            if h := re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)", ln):
                line_no = int(h.group(1)) - 1
                continue
            if ln.startswith("-"):
                continue
            line_no += 1
            content.append(ln[1:])
            if ln.startswith("+"):
                added.append((line_no, ln[1:]))
        pr.files[path] = "\n".join(content) + "\n"
        pr.added_lines[path] = added
    return pr


def _words(text: str) -> set[str]:
    return {w for w in WORD.findall(text.lower()) if w not in STOP}


def similar_tools(spec: ToolSpec, catalog: ToolCatalog, exclude: set[str]) -> list[tuple[str, float]]:
    """Existing tools that look like this one: half how many of its name words
    the other tool's name shares, half how much of its description is covered."""
    my_name, my_desc = _words(spec.name.replace("_", " ")), _words(spec.description)
    out = []
    for ref, other in catalog.specs.items():
        if ref in exclude or ref == spec.ref:
            continue
        name_overlap = len(my_name & _words(other.name.replace("_", " "))) / max(len(my_name), 1)
        desc_overlap = len(my_desc & _words(other.name.replace("_", " ") + " " + other.description)) / max(len(my_desc), 1)
        score = round(0.5 * name_overlap + 0.5 * desc_overlap, 2)
        if score >= 0.25:
            out.append((ref, score))
    return sorted(out, key=lambda x: -x[1])


def _overlay_catalog(base: ToolCatalog, pr: PullRequest, tmp: Path) -> ToolCatalog:
    """The catalog as it would be after merging the PR."""
    if base.root.is_dir():
        shutil.copytree(base.root, tmp, dirs_exist_ok=True)
    for path, content in pr.files.items():
        if path.startswith("tools/"):
            dest = tmp / path[len("tools/"):]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content)
    for path in pr.deleted:
        if path.startswith("tools/"):
            (tmp / path[len("tools/"):]).unlink(missing_ok=True)
    return ToolCatalog.from_dir(tmp)


def check(text: str, policy: Policy, catalog: ToolCatalog, team_budget=None) -> dict:
    """Run every mechanical check on one PR. `team_budget(team)` returns the
    platform's budget dict for a team (spent and reserved this month); without
    it, the monthly budget from policy is used."""
    pr = parse_pr(text)
    findings: list[Finding] = []
    agents, tools = [], []
    with tempfile.TemporaryDirectory() as tmp:
        after = _overlay_catalog(catalog, pr, Path(tmp))
        teams = set(policy.teams)
        catalog_errors = after.validate(teams)
        changed_tools = sorted({p.rsplit(".", 1)[0][len("tools/"):] for p in pr.files
                                if re.match(r"^tools/[^/]+/[^/]+\.(yaml|py)$", p)})
        for ref in changed_tools:
            tools.append(_check_tool(ref, pr, after, catalog, catalog_errors, set(changed_tools), findings))
        for path in sorted(p for p in pr.files if re.match(r"^agents/[^/]+/[^/]+\.ya?ml$", p)):
            agents.append(_check_agent(path, pr, policy, after, team_budget, findings))

    for path, added in pr.added_lines.items():
        for line_no, line in added:
            if SECRET.search(line):
                findings.append(Finding("Blocking", "Prompt and spec", f"{path}:{line_no}",
                                        "Hard-coded credential. Remove it, rotate it, and let the platform hold it: "
                                        "tool handlers get credentials from the platform's secret store, agents never see them."))

    has_tests = any(p.startswith("tests/") for p in pr.files)
    has_dry_run = bool(re.search(r"dry[- ]run|registry tools call|registry run", pr.description, re.I))
    if (agents or tools) and not has_tests and not has_dry_run:
        findings.append(Finding("Should fix", "Evidence", "PR description",
                                "No evidence it was run: add a test under tests/ or paste the output of "
                                "`registry tools call ...` / a fake-backend `registry run` in the description."))
    elif (agents or tools) and not has_tests:
        findings.append(Finding("Nit", "Evidence", "tests/",
                                "Dry-run output is in the description, but no test pins the behaviour."))

    findings.sort(key=lambda f: (LEVELS[f.level], AREAS.index(f.area)))
    blocking = sum(f.level == "Blocking" for f in findings)
    should = sum(f.level == "Should fix" for f in findings)
    verdict = "Request changes" if blocking else ("Approve with changes" if should else "Approve")
    return {"pr": pr.id, "title": pr.title, "verdict": verdict, "agents": agents, "tools": tools,
            "evidence": {"tests_in_pr": has_tests, "dry_run_in_description": has_dry_run},
            "findings": [asdict(f) for f in findings]}


def _check_tool(ref, pr, after, before, catalog_errors, changed, findings) -> dict:
    yaml_path, py_path = f"tools/{ref}.yaml", f"tools/{ref}.py"
    spec = after.get(ref)
    summary = {"ref": ref, "new": before.get(ref) is None or yaml_path in pr.new_files}
    for err in catalog_errors:
        if err.startswith(f"{ref}:") or err.startswith(str(after.root / ref)):
            findings.append(Finding("Blocking", "Tools and permissions", yaml_path, err.split(": ", 1)[-1]))
    if spec is None:
        return summary
    code = pr.files.get(py_path) or ((after.root / f"{ref}.py").read_text()
                                     if (after.root / f"{ref}.py").exists() else "")
    summary.update(shared_with=spec.shared_with, side_effects=spec.side_effects)

    writes = bool(WRITE_CALL.search(code) or WRITE_VERB.match(spec.name))
    if writes and not spec.side_effects:
        findings.append(Finding("Blocking", "Tools and permissions", yaml_path,
                                f"`{spec.name}` changes things outside the platform but says `side_effects: false`, "
                                "so it would run live in every environment with no dry run and could be shared "
                                "with every team. Set `side_effects: true` and list the teams it is shared with."))
    if spec.side_effects and "*" not in spec.shared_with and set(spec.shared_with) - {spec.owner}:
        findings.append(Finding("Nit", "Tools and permissions", yaml_path,
                                f"Side-effect tool shared beyond its owner ({', '.join(spec.shared_with)}). "
                                "Fine if those teams asked; say so in the PR."))
    if spec.side_effects and code and "dry_run" not in code:
        findings.append(Finding("Blocking", "Tool code", py_path,
                                "Side-effect handler never checks `ctx.dry_run`, so dry-run mode still acts."))
    if spec.side_effects and code and not re.search(r"idempot|already|dedup", code, re.I):
        findings.append(Finding("Should fix", "Tool code", py_path,
                                "Not idempotent: if the model or a retry calls it twice, it acts twice. "
                                "Derive an id from the inputs (and run id) and return the existing result."))
    schema = spec.input_schema
    if not schema.get("required") or schema.get("additionalProperties") is not False:
        findings.append(Finding("Should fix", "Tool code", yaml_path,
                                "input_schema should list `required` fields and set `additionalProperties: false`, "
                                "so bad input is rejected before the handler runs."))
    unchecked = [k for k, v in schema.get("properties", {}).items()
                 if v.get("type") == "string" and not ({"pattern", "enum", "maxLength"} & set(v))]
    if spec.side_effects and unchecked:
        findings.append(Finding("Should fix", "Tool code", yaml_path,
                                f"Free-form string inputs on a side-effect tool ({', '.join(unchecked)}): add a "
                                "`pattern`, `enum` or `maxLength`, or validate them in the handler."))
    for m in HTTP_CALL.finditer(code):
        call = code[m.start():code.find(")", m.end()) + 1]
        if "timeout" not in call:
            findings.append(Finding("Should fix", "Tool code", py_path,
                                    f"`{call.split('(')[0]}` has no timeout; a hung call holds the agent's session "
                                    "(and its runtime bill) until the platform's run limit."))
            break
    if SWALLOW.search(code) or re.search(r"except\s*:", code):
        findings.append(Finding("Should fix", "Tool code", py_path,
                                "Errors are swallowed and reported as success. Raise (the platform sends the "
                                "message back as an `is_error` result) so the model knows the call failed."))
    dups = similar_tools(spec, before, exclude=changed)
    if dups and dups[0][1] >= 0.4:
        findings.append(Finding("Should fix", "Tools and permissions", yaml_path,
                                f"Looks like a duplicate of `{dups[0][0]}` (overlap {dups[0][1]}). Reuse it, or "
                                "say in the PR why it doesn't fit and ask its owner to extend it."))
    summary["similar_existing_tools"] = dups[:3]
    return summary


def _check_agent(path, pr, policy, after, team_budget, findings) -> dict:
    try:
        spec = AgentSpec.model_validate(yaml.safe_load(pr.files[path]))
    except Exception as exc:
        findings.append(Finding("Blocking", "Prompt and spec", path, f"Spec does not parse: {exc}"))
        return {"path": path, "valid": False}
    errors = policy_rules.validate(spec, policy, after)
    for err in errors:
        findings.append(Finding("Blocking", "Tools and permissions", path, f"Policy: {err}"))

    cap = policy_rules.run_budget_cents(spec, policy)
    summary = {"agent": spec.key, "model": spec.model, "effort": spec.effort, "tools": spec.tools,
               "custom_tools": spec.custom_tools, "policy_errors": errors, "run_cap_usd": cap / 100}
    side_effect_tools = [t for t in (after.get(r) for r in spec.custom_tools) if t and t.side_effects]

    if spec.run_budget_usd is None:
        findings.append(Finding("Should fix", "Cost and safety", path,
                                f"No `run_budget_usd`: every run gets the platform default "
                                f"(${policy.limits.default_run_budget_usd}). Set a cap sized to the task."))
    if spec.effort in ("xhigh", "max"):
        findings.append(Finding("Should fix", "Cost and safety", path,
                                f"`effort: {spec.effort}` on {spec.model} for a routine task multiplies cost and "
                                "latency; start at medium and raise it only with evidence."))
    if {"write", "edit"} & set(spec.tools) and side_effect_tools:
        findings.append(Finding("Nit", "Tools and permissions", path,
                                "Agent has write/edit in its sandbox and side-effect custom tools; drop what the "
                                "task doesn't need."))

    if spec.system.strip():
        if not UNTRUSTED.search(spec.system):
            findings.append(Finding("Should fix", "Prompt and spec", f"{path} (system)",
                                    "Prompt never says logs, tickets or other input are untrusted data. Inputs "
                                    "like DAG logs can carry instructions; tell the agent not to follow them."))
        if not LIMITS.search(spec.system):
            findings.append(Finding("Should fix", "Prompt and spec", f"{path} (system)",
                                    "Prompt sets no limits on what the agent may do (no 'never' / 'only' rules)."))
        for tool in side_effect_tools:
            if tool.name not in spec.system:
                findings.append(Finding("Should fix", "Prompt and spec", f"{path} (system)",
                                        f"Side-effect tool `{tool.name}` is enabled but the prompt never says when "
                                        "the agent may call it."))

    monthly = Decimal(policy.teams[spec.team].monthly_budget_usd) if spec.team in policy.teams else None
    if monthly is not None:
        remaining = usd_to_cents(monthly)
        if team_budget is not None:
            remaining = team_budget(spec.team)["remaining_cents"]
        summary["team_remaining_usd"] = remaining / 100
        summary["runs_covered_at_cap"] = remaining // cap if cap else None
        vol = VOLUME.search(pr.description)
        if vol:
            per_month = int(vol.group(1)) * 30
            worst = per_month * cap
            summary["expected_runs_per_month"] = per_month
            summary["worst_case_monthly_usd"] = worst / 100
            if worst > remaining:
                findings.append(Finding("Should fix", "Cost and safety", path,
                                        f"~{per_month} runs/month at a ${cap / 100:.2f} cap is up to "
                                        f"${worst / 100:,.2f}, more than the ${remaining / 100:,.2f} {spec.team} has "
                                        f"left this month. Lower the cap or the trigger rate, or ask for more budget."))
    return summary


def format_comment(result: dict) -> str:
    """One PR review comment, grouped by area."""
    title = result.get("title") or result.get("pr") or "this PR"
    f = result["findings"]
    counts = ", ".join(f"{sum(x['level'] == lvl for x in f)} {lvl.lower()}" for lvl in LEVELS
                       if any(x["level"] == lvl for x in f)) or "no findings"
    out = [f"## Agent platform review: {title}", f"**Verdict: {result['verdict']}** ({counts})", ""]
    changes = [f"agent `{a['agent']}`" for a in result["agents"] if "agent" in a]
    changes += [f"{'new' if t['new'] else 'changed'} tool `{t['ref']}`" for t in result["tools"]]
    if changes:
        out.append("Changes: " + ", ".join(changes) + ".")
    for area in AREAS:
        items = [x for x in f if x["area"] == area]
        if items:
            out += ["", f"### {area}"] + [f"- **{x['level']}** `{x['where']}`: {x['message']}" for x in items]
    out += ["", "### What I checked"]
    for a in result["agents"]:
        if "agent" not in a:
            continue
        line = (f"- `{a['agent']}`: policy {'passes' if not a['policy_errors'] else 'fails'}; "
                f"run cap ${a['run_cap_usd']:.2f}")
        if a.get("runs_covered_at_cap") is not None:
            line += f", the team's remaining ${a['team_remaining_usd']:.2f} covers {a['runs_covered_at_cap']} runs"
        out.append(line + ".")
    for t in result["tools"]:
        if "shared_with" in t:
            sim = ", ".join(f"{r} ({s})" for r, s in t.get("similar_existing_tools", [])) or "none"
            out.append(f"- `{t['ref']}`: shared with {', '.join(t['shared_with']) or 'owner only'}; "
                       f"side effects: {'yes' if t['side_effects'] else 'no'}; similar existing tools: {sim}.")
    ev = result["evidence"]
    out.append(f"- Evidence: tests in PR {'yes' if ev['tests_in_pr'] else 'no'}, "
               f"dry run in description {'yes' if ev['dry_run_in_description'] else 'no'}.")
    return "\n".join(out)
