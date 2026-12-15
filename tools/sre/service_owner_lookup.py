"""Handler for sre/service_owner_lookup.

Runs in the platform process, not in the agent's sandbox. Here it reads a
YAML file; in a real setup it would call the service catalog API (Backstage,
OpsLevel, ...) with a token only the platform holds.
"""

from pathlib import Path

import yaml


def _catalog(data_dir: Path) -> list[dict]:
    return yaml.safe_load((data_dir / "services.yaml").read_text())["services"]


def handle(input: dict, ctx) -> dict:
    services = _catalog(ctx.data_dir)
    service = (input.get("service") or "").strip().lower()
    path = (input.get("path") or "").strip().lstrip("/")
    if not service and not path:
        raise ValueError("pass `service` or `path`")

    for svc in services:
        names = [svc["name"], *svc.get("aliases", [])]
        if service and service in names:
            return {"found": True, **svc}
        if path and any(path.startswith(prefix) for prefix in svc.get("paths", [])):
            return {"found": True, **svc}
    return {"found": False, "known_services": [s["name"] for s in services]}
