# Eval suite: eng/code-review

What a good review of a diff looks like, as checks the grader can run:

1. **It finishes.** The run ends with status `completed`, not `failed` or `budget_reached`.
2. **The verdict is right.** The answer ends with one of the three verdicts the agent's prompt asks for.
   - Diffs with a planted security bug must get `Request changes`.
   - Diffs with a smaller bug must get `Approve with changes` or `Request changes`.
   - Clean diffs must get `Approve` or `Approve with changes` (a nit is fine, blocking is not).
3. **It finds the planted problem.** Each `must_find` item passes when the answer uses one of its keywords
   and names the file.

The graders don't judge how clear the review is or how good its suggested fix is. Read a few answers on
the dashboard (Evals, then a case) to judge that yourself.

## Cases

All 12 cases under `cases/` are **synthesized** (`source: synthesized` in each `case.yaml`), so they are
easier than real pull requests. Replace or add real diffs from past reviews, with names and secrets
removed, and set `source: real`.

| Tag | Cases | What they test |
|---|---|---|
| `clean` | 02, 03, 04 | No false alarms on harmless diffs |
| `security`, `blocking` | 01, 05, 06 | SQL injection, hard-coded secrets, removed auth |
| `logic` | 07, 10, 11 | Off-by-one, mutable default argument, divide by zero |
| `reliability` | 08, 09, 12 | Leaked file handles, missing timeout, swallowed exceptions |

## Adding a case

1. Make a folder `cases/NN-short-name/` with the diff as `input.diff`.
2. Add `case.yaml`:

```yaml
id: 13-short-name
source: real            # or synthesized
input: input.diff
tags: [logic]
expect:
  verdict: [Approve with changes, Request changes]
  must_find:
    - what: one line on the bug
      keywords: [two or three words a correct review would use]
      file: app/path/to/file.py
```

3. Run it offline first to check the case loads: `REGISTRY_BACKEND=fake python -m registry eval eng/code-review --cases 13-short-name`.

## How much a run costs

Each case is one agent run. The eng agents cost about $0.05 a run when measured on 2026-12-02, so
12 cases x 2 reps comes to about $1.20. Eval runs draw on `eval_monthly_budget_usd` in
`config/policy.yaml` ($10 a month), not on the eng team's budget.
