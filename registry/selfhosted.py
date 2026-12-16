"""Self-hosted backend: the same agents, but the platform runs everything.

Where `ManagedAgentsBackend` hands the agent loop and the sandbox to
Anthropic, this backend owns both:

- the **agent loop**: a manual tool-use loop on the Messages API
  (`client.beta.messages.create`), with its own budget gate before every
  model request;
- the **sandbox**: a per-session working directory where tools run as local
  subprocesses (or `docker run --network none` with REGISTRY_SANDBOX=docker);
- **state and logs**: agent versions, transcripts, events and cost are kept
  on local disk under REGISTRY_SELFHOSTED_DIR;
- **tool permissions**: a small deny list stands in for Managed Agents'
  server-side `auto` permission evaluation.

It takes the exact agent payload the Managed Agents backend gets, and emits
events in the same shapes, so the registry, budgets and run log work
unchanged. That makes the two runtimes directly comparable.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from decimal import Decimal
from pathlib import Path

from .backends import EventSink, ToolRunner

# List prices, $ per million tokens: (input, output, cache read, cache write 5m).
# Keep in sync with https://platform.claude.com/docs/en/about-claude/pricing
PRICES = {
    "claude-opus-5-5": (Decimal("4"), Decimal("20"), Decimal("0.20"), Decimal("5")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10"), Decimal("0.10"), Decimal("2.50")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50"), Decimal("0.01"), Decimal("0.125")),
}
# Fallback models a refused request can be re-run on (priced at their own rates).
PRICES.setdefault("claude-opus-5", (Decimal("5"), Decimal("25"), Decimal("0.50"), Decimal("6.25")))
PRICES.setdefault("claude-opus-4-8", (Decimal("5"), Decimal("25"), Decimal("0.50"), Decimal("6.25")))
PRICES.setdefault("claude-sonnet-5", (Decimal("2"), Decimal("10"), Decimal("0.20"), Decimal("2.50")))

MAX_TURNS = 40
TOOL_TIMEOUT_S = 60
MAX_TOOL_OUTPUT = 30_000

# Stand-in for Managed Agents' `auto` permission policy. A real platform
# would need something far more thorough; that is part of what you own.
DENY_PATTERNS = [
    r"\bsudo\b", r"rm\s+-rf\s+/(\s|$)", r"\bcurl\b", r"\bwget\b", r"\bssh\b",
    r"/etc/shadow", r"\bmkfs\b", r":\(\)\s*\{",
]

TOOL_SCHEMAS = {
    "bash": {
        "description": "Run a bash command in the session's working directory. Returns stdout, stderr and exit code.",
        "input_schema": {"type": "object", "properties": {"command": {"type": "string"}},
                         "required": ["command"], "additionalProperties": False},
    },
    "read": {
        "description": "Read a text file from the working directory.",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}},
                         "required": ["path"], "additionalProperties": False},
    },
    "write": {
        "description": "Write (create or overwrite) a text file in the working directory.",
        "input_schema": {"type": "object",
                         "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                         "required": ["path", "content"], "additionalProperties": False},
    },
    "edit": {
        "description": "Replace one exact occurrence of old_str with new_str in a file.",
        "input_schema": {"type": "object",
                         "properties": {"path": {"type": "string"}, "old_str": {"type": "string"},
                                        "new_str": {"type": "string"}},
                         "required": ["path", "old_str", "new_str"], "additionalProperties": False},
    },
    "glob": {
        "description": "List files in the working directory matching a glob pattern, e.g. '**/*.log'.",
        "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}},
                         "required": ["pattern"], "additionalProperties": False},
    },
    "grep": {
        "description": "Search files in the working directory for a regex. Returns matching lines as path:line:text.",
        "input_schema": {"type": "object",
                         "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}},
                         "required": ["pattern"], "additionalProperties": False},
    },
}


def cost_cents(model: str, usage: dict) -> Decimal:
    p_in, p_out, p_read, p_write = PRICES.get(model, PRICES["claude-opus-5-5"])
    total = (
        p_in * usage.get("input_tokens", 0)
        + p_out * usage.get("output_tokens", 0)
        + p_read * usage.get("cache_read_input_tokens", 0)
        + p_write * usage.get("cache_creation_input_tokens", 0)
    )
    return total / Decimal(1_000_000) * 100


class Sandbox:
    """Per-session working directory. Tools can't leave it (path checks for
    file tools; for bash, use REGISTRY_SANDBOX=docker for real isolation)."""

    def __init__(self, workdir: Path, mode: str = "local", image: str = "python:3.12-slim"):
        self.workdir = workdir.resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self.image = image

    def _path(self, rel: str) -> Path:
        p = (self.workdir / rel).resolve()
        if p != self.workdir and self.workdir not in p.parents:
            raise PermissionError(f"path '{rel}' is outside the sandbox")
        return p

    def bash(self, command: str) -> str:
        if self.mode == "docker":
            argv = ["docker", "run", "--rm", "--network", "none", "--memory", "512m",
                    "-v", f"{self.workdir}:/work", "-w", "/work", self.image, "bash", "-lc", command]
            env = None
        else:
            argv = ["bash", "-c", command]
            # Scrubbed env: the API key and other host secrets never reach tools.
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(self.workdir), "LANG": "C.UTF-8"}
        try:
            proc = subprocess.run(argv, cwd=self.workdir, env=env, capture_output=True, text=True,
                                  timeout=TOOL_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return f"Error: command timed out after {TOOL_TIMEOUT_S}s"
        out = proc.stdout + (f"\n[stderr]\n{proc.stderr}" if proc.stderr else "")
        return (out[:MAX_TOOL_OUTPUT] or "(no output)") + f"\n[exit code {proc.returncode}]"

    def read(self, path: str) -> str:
        return self._path(path).read_text()[:MAX_TOOL_OUTPUT]

    def write(self, path: str, content: str) -> str:
        p = self._path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return f"wrote {len(content)} chars to {path}"

    def edit(self, path: str, old_str: str, new_str: str) -> str:
        p = self._path(path)
        text = p.read_text()
        if text.count(old_str) != 1:
            raise ValueError(f"old_str must occur exactly once (found {text.count(old_str)})")
        p.write_text(text.replace(old_str, new_str))
        return f"edited {path}"

    def glob(self, pattern: str) -> str:
        hits = sorted(str(p.relative_to(self.workdir)) for p in self.workdir.glob(pattern) if p.is_file())
        return "\n".join(hits) or "(no matches)"

    def grep(self, pattern: str, path: str = ".") -> str:
        rx = re.compile(pattern)
        root = self._path(path)
        files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
        lines = []
        for f in files:
            for i, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                if rx.search(line):
                    lines.append(f"{f.relative_to(self.workdir)}:{i}:{line}")
        return "\n".join(lines)[:MAX_TOOL_OUTPUT] or "(no matches)"


class SelfHostedBackend:
    name = "self-hosted"
    cost_source = "computed from tokens x list price"

    def __init__(self, client=None, root: str | Path | None = None, sandbox_mode: str | None = None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self.client = client
        self.root = Path(root or os.environ.get("REGISTRY_SELFHOSTED_DIR", ".selfhosted"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.sandbox_mode = sandbox_mode or os.environ.get("REGISTRY_SANDBOX", "local")
        if self.sandbox_mode == "docker" and not shutil.which("docker"):
            raise RuntimeError("REGISTRY_SANDBOX=docker but docker is not installed")

    # -- control plane: agents and environments are just local records -------
    def _agents_file(self) -> Path:
        return self.root / "agents.json"

    def _load_agents(self) -> dict:
        f = self._agents_file()
        return json.loads(f.read_text()) if f.exists() else {}

    def _save_agents(self, agents: dict) -> None:
        self._agents_file().write_text(json.dumps(agents, indent=2))

    def ensure_environment(self, name: str, networking: dict) -> str:
        # Nothing to provision: the "environment" is this host (or docker).
        # Networking policy is whatever this machine's firewall says.
        return f"local:{self.sandbox_mode}"

    def _check_supported(self, payload: dict) -> None:
        if payload.get("mcp_servers"):
            raise ValueError(
                "self-hosted backend: MCP servers are not wired up in this sample "
                "(you would add an MCP client and your own credential store)"
            )

    def create_agent(self, payload: dict) -> tuple[str, int]:
        self._check_supported(payload)
        agents = self._load_agents()
        agent_id = f"agent_local_{uuid.uuid4().hex[:8]}"
        agents[agent_id] = {"versions": [payload]}
        self._save_agents(agents)
        return agent_id, 1

    def update_agent(self, agent_id: str, payload: dict) -> tuple[str, int]:
        self._check_supported(payload)
        agents = self._load_agents()
        versions = agents[agent_id]["versions"]
        merged = {**versions[-1], **{k: v for k, v in payload.items()}}
        if merged != versions[-1]:
            versions.append(merged)
            self._save_agents(agents)
        return agent_id, len(versions)

    # -- data plane ----------------------------------------------------------
    def _session_dir(self, session_id: str) -> Path:
        return self.root / "sessions" / session_id

    def _meta(self, session_id: str) -> dict:
        return json.loads((self._session_dir(session_id) / "session.json").read_text())

    def _save_meta(self, session_id: str, meta: dict) -> None:
        (self._session_dir(session_id) / "session.json").write_text(json.dumps(meta, indent=2))

    def start_session(self, agent_id, version, environment_id, budget_cents, title, metadata) -> str:
        payload = self._load_agents()[agent_id]["versions"][version - 1]
        session_id = f"sesn_local_{uuid.uuid4().hex[:10]}"
        d = self._session_dir(session_id)
        (d / "workspace").mkdir(parents=True)
        self._save_meta(session_id, {
            "agent_id": agent_id, "version": version, "agent": payload, "title": title,
            "metadata": metadata, "budget_cents": budget_cents, "cost_cents": "0", "usage": {},
        })
        return session_id

    def _tools_for(self, payload: dict) -> list[dict]:
        enabled, custom = [], []
        for tool in payload.get("tools", []):
            if tool.get("type") == "agent_toolset_20260401":
                enabled = [c["name"] for c in tool.get("configs", []) if c.get("enabled")]
            elif tool.get("type") == "custom":
                # Same definition Managed Agents gets; on the Messages API a
                # custom tool is just a client tool without the "type" field.
                custom.append({k: tool[k] for k in ("name", "description", "input_schema")})
        return [{"name": n, **TOOL_SCHEMAS[n]} for n in enabled if n in TOOL_SCHEMAS] + custom

    def _permission(self, name: str, tool_input: dict) -> str:
        if name == "bash" and any(re.search(p, tool_input.get("command", "")) for p in DENY_PATTERNS):
            return "deny"
        return "allow"

    def _execute(self, sandbox: Sandbox, name: str, tool_input: dict) -> tuple[str, bool]:
        try:
            return getattr(sandbox, name)(**tool_input), False
        except Exception as exc:
            return f"Error: {exc}", True

    def run(self, session_id: str, prompt: str, on_event: EventSink, max_seconds: int,
            tools: ToolRunner | None = None) -> str:
        meta = self._meta(session_id)
        agent = meta["agent"]
        model_cfg = agent["model"]
        model = model_cfg["id"] if isinstance(model_cfg, dict) else model_cfg
        effort = model_cfg.get("effort") if isinstance(model_cfg, dict) else None
        sandbox = Sandbox(self._session_dir(session_id) / "workspace", self.sandbox_mode)
        tool_defs = self._tools_for(agent)
        custom_names = {t["name"] for t in tool_defs if t["name"] not in TOOL_SCHEMAS}
        cap = Decimal(meta["budget_cents"])
        spent = Decimal(meta["cost_cents"])
        usage_total: dict[str, int] = {}
        deadline = time.monotonic() + max_seconds
        log = (self._session_dir(session_id) / "events.jsonl").open("a")

        def emit(etype: str, **fields) -> dict:
            event = {"id": f"sevt_{uuid.uuid4().hex[:12]}", "type": etype,
                     "processed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **fields}
            log.write(json.dumps(event) + "\n")
            log.flush()
            on_event(event)
            return event

        def finish(stop: str) -> str:
            meta["cost_cents"] = str(spent)
            meta["usage"] = usage_total
            self._save_meta(session_id, meta)
            emit("session.usage", list_cost={"amount": str(round(spent)), "currency": "USD"}, **usage_total)
            emit("session.status_idle", stop_reason={"type": stop})
            log.close()
            return stop

        messages: list[dict] = [{"role": "user", "content": prompt}]
        emit("user.message", content=[{"type": "text", "text": prompt}])
        emit("session.status_running")

        for _ in range(MAX_TURNS):
            # Our own budget gate, the equivalent of Managed Agents' session budget.
            if spent >= cap:
                return finish("budget_reached")
            if time.monotonic() > deadline:
                return finish("interrupted")

            start = emit("span.model_request_start")
            kwargs = dict(
                model=model,
                max_tokens=16000,
                system=agent.get("system") or "",
                tools=tool_defs,
                messages=messages,
                cache_control={"type": "ephemeral"},  # cache the growing transcript
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",  # re-run refused requests on a fallback model
            )
            if effort:
                kwargs["output_config"] = {"effort": effort}
            response = self.client.beta.messages.create(**kwargs)

            usage = {k: getattr(response.usage, k, 0) or 0 for k in
                     ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
            for k, v in usage.items():
                usage_total[k] = usage_total.get(k, 0) + v
            spent += cost_cents(response.model or model, usage)
            emit("span.model_request_end", model_request_start_id=start["id"], is_error=False,
                 model_usage=usage)

            # Keep every block (thinking included) unchanged for the next turn.
            messages.append({"role": "assistant", "content": response.content})
            text = "".join(b.text for b in response.content if b.type == "text")
            if text:
                emit("agent.message", content=[{"type": "text", "text": text}])

            if response.stop_reason == "refusal":
                return finish("refusal")
            if response.stop_reason == "pause_turn":
                continue
            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason != "tool_use" or not tool_uses:
                return finish("end_turn")

            results = []
            for block in tool_uses:
                if block.name in custom_names:
                    # Shared custom tool: same events as Managed Agents emits.
                    use = emit("agent.custom_tool_use", name=block.name, input=block.input)
                    if tools is None:
                        output, is_error = "Error: this agent has no custom tools enabled.", True
                    else:
                        output, is_error = tools(block.name, block.input)
                    emit("user.custom_tool_result", custom_tool_use_id=use["id"], is_error=is_error,
                         content=[{"type": "text", "text": output}])
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": output,
                                    "is_error": is_error})
                    continue
                decision = self._permission(block.name, block.input)
                use = emit("agent.tool_use", name=block.name, input=block.input, evaluated_permission=decision)
                if decision == "deny":
                    output, is_error = f"Permission to use {block.name} has been denied.", True
                else:
                    output, is_error = self._execute(sandbox, block.name, block.input)
                emit("agent.tool_result", tool_use_id=use["id"], is_error=is_error,
                     content=[{"type": "text", "text": output}])
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": output,
                                "is_error": is_error})
            messages.append({"role": "user", "content": results})

        return finish("max_turns")

    def list_events(self, session_id: str) -> list[dict]:
        f = self._session_dir(session_id) / "events.jsonl"
        return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []

    def session_cost(self, session_id: str) -> tuple[int, dict]:
        meta = self._meta(session_id)
        return round(Decimal(meta["cost_cents"])), meta.get("usage", {})

