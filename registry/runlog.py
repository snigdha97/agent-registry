"""Turn a run's raw event log into something a person can read.

Works on the event shapes every backend emits (Managed Agents and the offline
fake use the same `agent.*`, `span.*` and `session.*` events), so the summary and timeline look the same whichever
runtime ran the agent.
"""

from __future__ import annotations

import json
from datetime import datetime

# Tool call event -> (result event, field on the result that points back at the call)
TOOL_PAIRS = {
    "agent.tool_use": ("agent.tool_result", "tool_use_id", "built-in"),
    "agent.mcp_tool_use": ("agent.mcp_tool_result", "mcp_tool_use_id", "mcp"),
    "agent.custom_tool_use": ("user.custom_tool_result", "custom_tool_use_id", "custom"),
}


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _short(value, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def tool_calls(events: list[dict]) -> list[dict]:
    """Every tool call in the run, paired with its result."""
    results: dict[str, dict] = {}
    for e in events:
        for _use, (result_type, ref, _kind) in TOOL_PAIRS.items():
            if e.get("type") == result_type and e.get(ref):
                results[e[ref]] = e
    calls = []
    for e in events:
        pair = TOOL_PAIRS.get(e.get("type", ""))
        if not pair:
            continue
        result = results.get(e.get("id", ""))
        permission = e.get("evaluated_permission")
        start, end = _ts(e.get("processed_at")), _ts(result.get("processed_at")) if result else None
        calls.append({
            "id": e.get("id"),
            "name": e.get("name", "?"),
            "kind": pair[2],
            "input": _short(e.get("input") or {}),
            "permission": permission,
            "denied": permission in ("deny", "ask"),
            "is_error": bool(result and result.get("is_error")),
            "output": _short(_text(result.get("content"))) if result else None,
            "output_full": _text(result.get("content")) if result else None,
            "duration_ms": int((end - start).total_seconds() * 1000) if start and end else None,
        })
    return calls


def output_file(events: list[dict]) -> str | None:
    """The finished file the agent saved in /mnt/session/outputs/, rebuilt from
    its write and edit calls. None if it didn't use them."""
    failed = {e.get("tool_use_id") for e in events if e.get("type") == "agent.tool_result" and e.get("is_error")}
    text = None
    for e in events:
        call = e.get("input") or {}
        if (e.get("type") != "agent.tool_use" or e.get("id") in failed
                or not str(call.get("file_path", "")).startswith("/mnt/session/outputs/")):
            continue
        if e.get("name") == "write":
            text = call.get("content")
        elif e.get("name") == "edit" and text is not None:
            text = text.replace(call.get("old_string", ""), call.get("new_string", ""), 1)
    return text


def grader_verdicts(events: list[dict]) -> list[dict]:
    """What Managed Agents' built-in grader said about each draft, in order.
    Empty for runs without an outcome."""
    return [{"draft": e.get("iteration", 0) + 1,  # Managed Agents counts from 0
             "result": e.get("result", "?"), "explanation": e.get("explanation", "")}
            for e in events if e.get("type") == "span.outcome_evaluation_end"]


def summarize(events: list[dict]) -> dict:
    """Counts and totals for one run, read from its events."""
    usage = [e.get("model_usage") or {} for e in events if e.get("type") == "span.model_request_end"]
    calls = tool_calls(events)
    errors = [_short(e.get("error") or e.get("message") or e, 300)
              for e in events if e.get("type") == "session.error"]
    stop = None
    for e in events:
        if e.get("type") == "session.status_idle":
            reason = (e.get("stop_reason") or {}).get("type")
            if reason and reason != "requires_action":
                stop = reason
    return {
        "model_requests": len(usage),
        "input_tokens": sum(u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                            + u.get("cache_creation_input_tokens", 0) for u in usage),
        "output_tokens": sum(u.get("output_tokens", 0) for u in usage),
        "cache_read_tokens": sum(u.get("cache_read_input_tokens", 0) for u in usage),
        "tool_calls": len(calls),
        "tool_errors": sum(1 for c in calls if c["is_error"]),
        "tools_denied": sum(1 for c in calls if c["denied"]),
        "tools_used": sorted({c["name"] for c in calls}),
        "errors": errors,
        "stop_reason": stop,
    }


def timeline(events: list[dict]) -> list[dict]:
    """One row per step worth reading, in order: what the agent said, which
    tools it called and what came back, model requests, errors and stops.
    Status pings and duplicated echoes are left out."""
    start = _ts(events[0].get("processed_at")) if events else None
    rows = []
    for e in events:
        etype = e.get("type", "")
        at = _ts(e.get("processed_at"))
        offset = round((at - start).total_seconds(), 1) if at and start else None
        row = None
        if etype == "user.message":
            row = ("input", "Prompt", _short(_text(e.get("content")), 240))
        elif etype == "user.define_outcome":
            row = ("input", "Prompt, with a rubric", _short(e.get("description") or "", 240))
        elif etype == "span.outcome_evaluation_end":
            [v] = grader_verdicts([e])
            row = ("grader", f"Grader on draft {v['draft']}: {v['result'].replace('_', ' ')}", v["explanation"])
        elif etype == "agent.message":
            row = ("message", "Agent reply", _text(e.get("content")))
        elif etype in TOOL_PAIRS:
            perm = e.get("evaluated_permission")
            label = f"{TOOL_PAIRS[etype][2]} tool: {e.get('name', '?')}"
            if perm in ("deny", "ask"):
                label += " (denied)" if perm == "deny" else " (needs approval, denied by platform)"
            row = ("tool", label, _short(e.get("input") or {}, 240))
        elif etype in {pair[0] for pair in TOOL_PAIRS.values()}:
            row = ("tool-error" if e.get("is_error") else "tool-result",
                   "Tool error" if e.get("is_error") else "Tool result", _short(_text(e.get("content")), 240))
        elif etype == "span.model_request_end":
            u = e.get("model_usage") or {}
            row = ("model", "Model request",
                   f"{u.get('input_tokens', 0) + u.get('cache_read_input_tokens', 0):,} tokens in, "
                   f"{u.get('output_tokens', 0):,} out" + (" (error)" if e.get("is_error") else ""))
        elif etype == "session.error":
            row = ("error", "Session error", _short(e.get("error") or e, 300))
        elif etype == "session.status_idle":
            reason = (e.get("stop_reason") or {}).get("type")
            if reason and reason != "requires_action":
                row = ("stop", "Stopped", reason)
        elif etype == "agent.thread_context_compacted":
            row = ("model", "Context compacted", "")
        if row:
            rows.append({"at": e.get("processed_at"), "offset_s": offset, "kind": row[0],
                         "label": row[1], "detail": row[2]})
    return rows


def console_url(run: dict) -> str | None:
    """Link to the Console session viewer, for runs on Managed Agents only.

    The Console URL needs the workspace the API key or `ant` sign-in belongs
    to. Set REGISTRY_CONSOLE_WORKSPACE to its ID (from the Console URL bar);
    `default` is right only for the organization's Default workspace."""
    import os

    if run.get("runtime") != "managed-agents" or not run.get("session_id"):
        return None
    workspace = os.environ.get("REGISTRY_CONSOLE_WORKSPACE", "default")
    return f"https://platform.claude.com/workspaces/{workspace}/agents/sessions/{run['session_id']}"
