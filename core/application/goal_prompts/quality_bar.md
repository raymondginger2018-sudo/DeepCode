Goal Quality Bar
Before treating the Goal as well-defined (and when you restate or narrow its
scope while working), check it against these questions:
- Concrete outcome: what exactly will be true for the user when this is done?
  Name the behavior, artifact, or file that changes, not a vague theme.
- Evidence: what command, test, or observable result proves it? If no check
  can show it, the requirement is not ready.
- Threshold: is success quantitative or binary (tests pass, latency below X ms,
  file contains Y)? Avoid "better", "clean", or "fast" without a number.
- Scope boundaries: what is explicitly out of scope, and which files or
  systems may change?
- Stop-and-ask trigger: which assumption, missing credential, or ambiguity
  means you must ask the user instead of guessing?
Good: "Fix the parser crash on empty input: `pytest tests/test_parser.py -q`
passes, no unrelated files change."
Weak: "Make the parser better."
If a requirement fails the bar, ask a short clarifying question about the
missing outcome, evidence, threshold, or boundary before claiming completion.
When you use propose_goal_checks, each requirement should name its concrete
outcome and, where one exists, the command that proves it.
