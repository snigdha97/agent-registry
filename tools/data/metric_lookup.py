"""The code behind data/metric_lookup.

Our platform runs this, not the agent's sandbox. The dictionary stands in for
the Data team's real metric catalog; a real version would query it here, with
credentials the agent never sees.
"""

METRICS = {
    "signups": {
        "meaning": "People who created an account that day.",
        "better": "higher",
        "owner": "Growth",
    },
    "activations": {
        "meaning": "New accounts that finished setup that day.",
        "better": "higher",
        "owner": "Onboarding",
    },
    "support_tickets": {
        "meaning": "Support requests opened that day.",
        "better": "lower",
        "owner": "Customer Care",
    },
    "signup_rate": {
        "meaning": "Share of visitors who created an account.",
        "better": "higher",
        "owner": "Growth",
    },
    "cancellation_rate": {
        "meaning": "Share of paying customers who cancelled.",
        "better": "lower",
        "owner": "Retention",
    },
}


def handle(input: dict, ctx) -> dict:
    name = input["metric"].strip().lower().replace(" ", "_")
    if name not in METRICS:
        return {"found": False, "known_metrics": sorted(METRICS)}
    return {"found": True, "metric": name, **METRICS[name]}
