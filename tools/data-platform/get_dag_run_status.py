"""Handler for data-platform/get_dag_run_status.

Reads a YAML export here; a real version would call the Airflow REST API
(or Cloud Composer's) with a service account the platform holds, never one
the agent's sandbox can see.
"""

import yaml

MAX_LOG_LINES = 15


def handle(input: dict, ctx) -> dict:
    dags = yaml.safe_load((ctx.data_dir / "dag-runs.yaml").read_text())["dags"]
    dag = dags.get(input["dag_id"])
    if dag is None:
        return {"found": False, "dag_id": input["dag_id"], "known_dags": sorted(dags)}
    runs = dag["runs"]
    run = runs[0] if "run_id" not in input else next((r for r in runs if r["run_id"] == input["run_id"]), None)
    if run is None:
        return {"found": False, "dag_id": input["dag_id"], "run_id": input["run_id"],
                "recent_run_ids": [r["run_id"] for r in runs[:10]]}
    return {
        "found": True,
        "dag_id": input["dag_id"],
        "gcp_project": dag["gcp_project"],
        "support_group": dag["support_group"],
        "sla": dag["sla"],
        "run": {
            "run_id": run["run_id"],
            "state": run["state"],
            "started": run["started"],
            "failed_tasks": [
                {"task_id": t["task_id"], "try_number": t["try_number"],
                 "log_tail_untrusted": t["log"].strip().splitlines()[-MAX_LOG_LINES:]}
                for t in run.get("failed_tasks", [])
            ],
        },
        "last_10_runs": [f"{r['run_id']}: {r['state']}" for r in runs[:10]],
    }
