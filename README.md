# Agent Registry

A small sample of an **internal agent platform** on [Claude Managed Agents](https://platform.claude.com/docs/en/managed-agents/overview). Teams describe an agent in one file. The platform checks it, runs it within a budget, logs what it did, and evaluates it.

**The story in one line:** the Data team publishes a tool once, and another team's agent can use it safely.

| Team | Agent | What it does | Shared tool | Evals |
|---|---|---|---|---|
| Data | [`metrics-summary`](agents/data/metrics-summary.yaml) | Says what changed this week | `metric_lookup` (Data owns it) | gets the totals right; spots the odd day |
| Product | [`experiment-readout`](agents/product/experiment-readout.yaml) | Says whether an A/B test won, lost, or it is too early to tell | `metric_lookup` (borrowed from Data) | calls a clear winner; says "too early" when there is too little data |

[`metric_lookup`](tools/data/metric_lookup.yaml) returns what a metric means, whether higher or lower is better, and who owns it. That matters: a higher signup rate is good, a higher cancellation rate is bad. Both agents also use the ordinary built-in tools (`bash`, `read`, `write`).

New to this? Open the learning guide, [docs/guide/index.html](docs/guide/index.html), in a browser. It explains each part with diagrams and links to the code.

## How it fits together

```mermaid
flowchart LR
    subgraph Teams
        Y[agents/team/name.yaml]
        T[tools/data/metric_lookup]
    end
    subgraph Platform["Agent Registry (this repo)"]
        POL[Policy check]
        BUD[Budget check]
        TOOL[Runs shared tools]
        LOG[(Run log)]
        EV[Evals]
    end
    subgraph Anthropic["Claude Managed Agents"]
        AG[Agent, versioned]
        S[Session with a budget cap]
    end
    Y --> POL -->|create or update| AG
    BUD -->|start| S
    AG -.-> S
    S -->|calls metric_lookup| TOOL -->|answer| S
    T --> TOOL
    S -->|events| LOG --> EV
```

1. **Register.** The agent's file is checked against [`config/policy.yaml`](config/policy.yaml): allowed models, tools, budgets, and whether the shared tool is really shared with that team. A bad file is rejected with every problem listed, and nothing reaches Managed Agents.
2. **Run.** The session's cap is the smallest of the agent's own cap, the platform maximum, and what the team has left this month. Managed Agents stops the session at the cap.
3. **Shared tool.** When the agent calls `metric_lookup`, the session waits while our platform checks sharing again, runs the code, and sends the answer back. More in [docs/custom-tools.md](docs/custom-tools.md).
4. **Log.** Every event is saved, so you can see what the agent did step by step.
5. **Evals.** Fixed inputs with known right answers, graded by code.
6. **Outcome (optional).** An agent's file can include a rubric. Managed Agents' built-in grader checks the finished work against it and sends the agent back to revise until it passes. See below.

## Evals and Outcomes

They answer different questions, so `metrics-summary` has both.

| | Evals | Outcome |
|---|---|---|
| Question | Is this agent good enough to ship? | Is this one summary good enough to send? |
| When | When someone runs `registry eval` | On every normal run |
| Checked by | Our code, against known right answers | Managed Agents' grader, a separate model with a rubric |
| Good for | Exact things: totals, dates, tool calls | Judgment: is it clear to someone who isn't an analyst? |
| If it fails | The case is marked failed | The agent gets the feedback and revises, up to 3 checks |

The outcome is switched off during evals. Otherwise the agent could fix its mistakes before being scored, and the score would no longer show how good its first try is.

The grader looks at files, not chat replies. That is why the agent saves its summary to `/mnt/session/outputs/summary.md`. Each check costs tokens, and it counts toward the run's budget cap.

## Try it offline (free, no key)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
export REGISTRY_BACKEND=fake

python -m registry apply          # register both agents
python -m registry run data/metrics-summary --prompt-file examples/weekly-metrics.csv
python -m registry run product/experiment-readout --prompt-file examples/experiment-results.txt

python -m registry eval data/metrics-summary
python -m registry eval product/experiment-readout

python -m registry serve          # dashboard at http://127.0.0.1:8000
```

Offline, the agents' answers come from a few simple rules, not from Claude. The outcome grader is a stand-in too, and always passes. Everything else is real: policy, budgets, the shared tool, the log and the eval graders.

## Run it on Managed Agents

```bash
unset REGISTRY_BACKEND
ant auth login                    # or: export ANTHROPIC_API_KEY=...
python -m registry apply
python -m registry run product/experiment-readout --prompt-file examples/experiment-results.txt
python -m registry run data/metrics-summary --prompt-file examples/weekly-metrics.csv   # with the grader
```

Then use the same commands as above. Each run is capped at $0.50, and evals draw on their own monthly pool (`eval_monthly_budget_usd`), not a team's budget. Offline and live runs go to separate databases (`registry-<backend>.db`), and the dashboard shows them together.

## Show the sharing rules at work

```bash
python -m registry tools          # the shared tool, who owns it, who uses it
python -m registry tools call data/metric_lookup --as product --input '{"metric": "cancellation_rate"}'
```

Now remove `product` from `shared_with` in `tools/data/metric_lookup.yaml` and check Product's agent again. It is rejected, because Data no longer shares the tool:

```bash
python -m registry validate agents/product/experiment-readout.yaml
```

`examples/rejected-agent.yaml` is a spec that breaks several rules at once.

## The dashboard

| Page | What it shows |
|---|---|
| Overview | Runs, time, tokens and cost, plus team budgets |
| Runs | Every run, with its tool calls and a step-by-step timeline |
| Evals | Scores per case, and why a case failed |
| Refusals | Specs, runs and tool calls the platform said no to |

![Evals page, with offline results](docs/screenshots/evals.png)

![One run: what the agent did, step by step](docs/screenshots/run-detail.png)

## Tracking costs by team

The Claude Console has no "team" setting. The closest thing is a [workspace](https://platform.claude.com/docs/en/manage-claude/workspaces): give each team its own, and you can see spend for each one. This registry runs every team's agents through one sign-in, so all their spend lands in one workspace. The dashboard is what splits it by team.

| Question | Claude Console | This dashboard |
|---|---|---|
| What did each team spend? | Only if each team has its own workspace. Pick a workspace on the [Cost page](https://support.claude.com/en/articles/9534590-cost-and-usage-reporting-in-the-claude-console). | Yes, on Overview, for the current month |
| What did one agent cost? | Yes, but not as one ready-made number. See [below](#what-does-one-agent-cost). | Yes: filter Runs by agent and read "Total cost" |
| What did one run cost? | Yes, on the [Sessions page](https://platform.claude.com/docs/en/managed-agents/session-observability) | Yes, and it is the same number: we read it from Managed Agents |
| Can a team's spend be capped? | A monthly limit per workspace. In the default workspace it might not count Managed Agents sessions. | A monthly budget per team, in [`config/policy.yaml`](config/policy.yaml). A run is refused when nothing is left. |
| Does it cover all our Claude API spend? | Yes, everything in that Console account | No, only runs started through this registry |

### Do API keys work as team labels?

Not reliably for Managed Agents. Keys have names, and the Usage page can filter tokens by key. But some Managed Agents usage, such as sessions started with a workspace key, is [recorded with no API key](https://platform.claude.com/docs/en/managed-agents/session-observability).

### What does one agent cost?

You can get this in dollars, whether or not each team has its own workspace. There are three ways:

1. **Add up its runs in the Console.** The [Sessions page](https://platform.claude.com/docs/en/managed-agents/session-observability) lists each run with its agent and its cost. This is fine for a handful of runs.
2. **Ask Anthropic's cost API for the total.** The [Usage and Cost Analytics API](https://platform.claude.com/docs/en/manage-claude/usage-cost-analytics-api) (beta) can group cost by agent, and it includes runs started in the Console. It needs an admin credential, and data can be up to 24 hours late. This repo doesn't use it yet.
3. **Use this dashboard.** It gives the total at list prices, only for runs started through this registry.

The Console's Usage page can also group by agent, but it counts tokens, not dollars.

Each agent here belongs to one team, so adding up a team's agents gives that team's total.

### Which number is right?

For the bill, use the Console. The dashboard adds up list prices, before any discount your company has. Eval runs are left out of team budgets because they have their own pool.

## Where things are

```
agents/<team>/       one file per agent
tools/data/          the shared tool: its definition (.yaml) and its code (.py)
evals/<team>/        the eval cases: an input, and what a good answer must do
config/policy.yaml   platform rules and team budgets
examples/            inputs to try, and a spec that breaks the rules
registry/
  service.py         start here: register agents, check budgets, run them
  backends.py        the only file that talks to Managed Agents (plus the offline fake)
  policy.py          the rules, and turning a spec into a Managed Agents agent
  tools.py           shared tools: who may use them, and running them
  evals.py           load cases, grade answers
  runlog.py, store.py, dashboard.py    the log, the database, the web pages
  api.py, cli.py     HTTP API and command line
tests/               run offline with `pytest`
```

## Not covered here

This is a sample. A production version would need real sign-in (today a team is just an `X-Team` header), a shared database instead of SQLite, a job queue, budget alerts, and a way for a person to approve risky tool calls (today they are denied).
