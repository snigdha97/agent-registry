"""Handler for eng/ci_test_history.

Reads a CSV export here; a real version would query your CI provider's API
or test-results warehouse.
"""

import csv


def handle(input: dict, ctx) -> dict:
    tests = input["tests"][:20]
    rows = {}
    with (ctx.data_dir / "test-history.csv").open() as f:
        for row in csv.DictReader(f):
            rows[row["test"]] = row
    out = []
    for test in tests:
        row = rows.get(test)
        if row is None:
            out.append({"test": test, "known": False})
            continue
        runs, failed = int(row["runs_30d"]), int(row["failed_30d"])
        out.append({
            "test": test, "known": True, "runs_30d": runs, "failed_30d": failed,
            "flake_rate": f"{failed / runs:.0%}" if runs else "n/a",
            "last_failed": row["last_failed"] or None,
        })
    return {"tests": out}
