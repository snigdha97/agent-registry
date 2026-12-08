"""Handler for platform/list_shared_tools. Reads the same catalog the registry enforces."""

import re


def _catalog(ctx):
    if "catalog" in ctx.services:
        return ctx.services["catalog"]()
    from registry.tools import ToolCatalog

    return ToolCatalog.from_dir(ctx.data_dir.parent.parent)


def _words(text):
    return set(re.findall(r"[a-z]{3,}", text.lower()))


def handle(input: dict, ctx) -> dict:
    catalog = _catalog(ctx)
    query = _words(input.get("query", ""))
    team = input.get("team")
    rows = []
    for ref, t in sorted(catalog.specs.items()):
        row = {"ref": ref, "owner": t.owner, "shared_with": t.shared_with, "side_effects": t.side_effects,
               "description": " ".join(t.description.split())[:300]}
        if team:
            row["usable_by_" + team] = t.usable_by(team)
        if query:
            hits = query & _words(t.name.replace("_", " ") + " " + t.description)
            row["match"] = round(len(hits) / len(query), 2)
        rows.append(row)
    if query:
        rows.sort(key=lambda r: -r["match"])
    return {"tools": rows, "count": len(rows)}
