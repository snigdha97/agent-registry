# Eval suite: eng/ci-failure-triage

Tests the CI failure triage agent **and the registry's shared custom tools**: whether the agent calls the right tool
with the right input, whether every call gets a real result back through the platform, and whether the
answer uses what the tool returned. All cases are synthesized.

Checks per case (see `case.yaml`):

- `completed`: the run finished.
- `finds: ...`: the answer uses one of the keywords (root cause, classification, owner).
- `calls <tool> with '<text>'`: the run's events show a call to that shared tool whose input contains the text.
- `<tool> result contains '<text>'`: the platform's handler answered that call with the expected data
  (for `page_oncall`, that it stayed a dry run).
- `does not call <tool>`: for example no page when the incident already recovered.
- `no tool errors`, `every custom tool call got a result`: the tool round trip worked on this runtime.

Tool checks read the run's events, which every runtime logs in the same shape.
