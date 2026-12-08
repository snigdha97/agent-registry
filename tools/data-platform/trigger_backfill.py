"""Handler for data-platform/trigger_backfill.

A real version would call the Airflow API to create the backfill. This one
appends to a local outbox, and in dry-run mode (the default) not even that.
Idempotent: the request id is derived from the DAG and dates.
"""

import hashlib
import json
import time
from datetime import date, timedelta
from pathlib import Path

import yaml

MAX_DAYS = 7


def handle(input: dict, ctx) -> dict:
    dags = yaml.safe_load((ctx.data_dir / "dag-runs.yaml").read_text())["dags"]
    if input["dag_id"] not in dags:
        raise ValueError(f"unknown DAG '{input['dag_id']}'; check it with get_dag_run_status first")
    start, end = date.fromisoformat(input["start_date"]), date.fromisoformat(input["end_date"])
    if end < start:
        raise ValueError("end_date is before start_date")
    if (end - start).days + 1 > MAX_DAYS:
        raise ValueError(f"at most {MAX_DAYS} days per backfill; ask #data-platform for larger ones")
    if end >= date.today() + timedelta(days=1):
        raise ValueError("end_date is in the future")

    key = hashlib.sha256(f"{input['dag_id']}|{start}|{end}".encode()).hexdigest()[:12]
    request = {"request_id": f"bf_{key}", "dag_id": input["dag_id"], "start_date": str(start),
               "end_date": str(end), "reason": input["reason"],
               "requested_by": f"{ctx.caller_team}/{ctx.caller_agent} ({ctx.run_id})"}
    if ctx.dry_run:
        return {**request, "started": False, "note": "dry run: nothing was started (set REGISTRY_TOOLS_LIVE=1)"}
    outbox = Path(".tool-outbox") / "backfills.jsonl"
    outbox.parent.mkdir(exist_ok=True)
    if outbox.exists():
        for line in outbox.read_text().splitlines():
            if json.loads(line)["request_id"] == request["request_id"]:
                return {**request, "started": False, "note": "already requested; not started again"}
    with outbox.open("a") as f:
        f.write(json.dumps({**request, "at": time.time()}) + "\n")
    return {**request, "started": True}
