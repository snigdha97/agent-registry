"""Handler for sre/page_oncall.

A real version would call your paging provider with a key the platform holds.
This one appends to a local outbox file, and in dry-run mode (the default)
not even that.
"""

import json
import time
import uuid
from pathlib import Path

import yaml


def handle(input: dict, ctx) -> dict:
    services = yaml.safe_load((ctx.data_dir / "services.yaml").read_text())["services"]
    svc = next((s for s in services if input["service"] in [s["name"], *s.get("aliases", [])]), None)
    if svc is None:
        raise ValueError(f"unknown service '{input['service']}'; look it up with service_owner_lookup first")

    page = {
        "page_id": f"page_{uuid.uuid4().hex[:8]}",
        "service": svc["name"],
        "paged": svc["oncall"],
        "severity": input["severity"],
        "summary": input["summary"],
        "requested_by": f"{ctx.caller_team}/{ctx.caller_agent} ({ctx.run_id})",
    }
    if ctx.dry_run:
        return {**page, "sent": False, "note": "dry run: nothing was sent (set REGISTRY_TOOLS_LIVE=1 to send)"}
    outbox = Path(".tool-outbox")
    outbox.mkdir(exist_ok=True)
    with (outbox / "pages.jsonl").open("a") as f:
        f.write(json.dumps({**page, "at": time.time()}) + "\n")
    return {**page, "sent": True}
