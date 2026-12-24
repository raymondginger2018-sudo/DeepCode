"""Failure classification, reflection routing, and stage handoff helpers.

Borrowed from Buttercup's reflection engine, Patchwork's structured completion
predicates / Analyze-Implement stage reset, and the AIxCC failure taxonomies:

* map a failed attempt to a typed category and a next-step route;
* detect repeated failures (loop detection) before retrying blindly;
* keep attempt counters with caps;
* structured step-completion predicates instead of prose "done";
* reset context at the analyze -> implement boundary.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

FAILURE_CATEGORIES: tuple[str, ...] = (
    "creation_failed",
    "duplicated",
    "apply_failed",
    "build_failed",
    "pov_failed",
    "tests_failed",
    "validation_failed",
    "incomplete_fix",
    "wrong_approach",
    "regression_issue",
)

FAILURE_GUIDANCE: dict[str, str] = {
    "creation_failed": "The generated artifact could not be created. Re-read the target and simplify.",
    "duplicated": "The attempt duplicates a previous one. Change the strategy rather than repeat.",
    "apply_failed": "The patch did not apply. Re-read the surrounding lines and regenerate the hunk.",
    "build_failed": "The build failed. Fix syntax/type errors before running verification.",
    "pov_failed": "The original proof of vulnerability no longer reproduces. Verify the root cause was actually addressed.",
    "tests_failed": "The tests did not pass. Fix the regression before declaring success.",
    "validation_failed": "Validation failed. Re-check assumptions against the source.",
    "incomplete_fix": "The fix is incomplete. Identify another trigger path for the same root cause.",
    "wrong_approach": "The approach cannot succeed. Reconsider the strategy from root-cause analysis.",
    "regression_issue": "The change introduced a regression. Narrow the change.",
}

ROUTES: tuple[str, ...] = (
    "re_read_context",
    "new_strategy",
    "reanalyze_root_cause",
    "retry_same",
    "stop",
)

FAILURE_ROUTES: dict[str, str] = {
    "creation_failed": "new_strategy",
    "duplicated": "new_strategy",
    "apply_failed": "re_read_context",
    "build_failed": "retry_same",
    "pov_failed": "reanalyze_root_cause",
    "tests_failed": "retry_same",
    "validation_failed": "reanalyze_root_cause",
    "incomplete_fix": "reanalyze_root_cause",
    "wrong_approach": "reanalyze_root_cause",
    "regression_issue": "re_read_context",
}

DEFAULT_MAX_ATTEMPTS = 5


def classify_failure(message: str, *, stage: str = "") -> str:
    """Map free-text failure output to a known failure category."""

    text = (message or "").lower()
    hay = f"{stage} {text}".lower()
    patterns: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("duplicated", ("duplicate", "same patch", "already tried", "identical")),
        ("apply_failed", ("apply", "patch does not apply", "hunk")),
        ("build_failed", ("build", "compile", "syntax error", "linker")),
        ("pov_failed", ("pov", "reproduc", "crash did not", "no longer crash")),
        ("tests_failed", ("test", "regression failed", "assertion")),
        ("validation_failed", ("validat", "schema")),
        ("incomplete_fix", ("incomplete", "still reachable", "bypass")),
        ("wrong_approach", ("wrong approach", "impossible", "cannot succeed")),
        ("regression_issue", ("regression", "broke")),
        ("creation_failed", ("create", "write failed", "could not generate")),
    )
    for category, needles in patterns:
        if any(n in hay for n in needles):
            return category
    return "validation_failed"


@dataclass
class AttemptState:
    attempts: list[dict[str, Any]] = field(default_factory=list)
    guidance: str = ""
    route: str = "retry_same"
    max_attempts: int = DEFAULT_MAX_ATTEMPTS

    def record(self, category: str, message: str = "") -> None:
        self.attempts.append({"category": category, "message": message[:500]})

    def count(self) -> int:
        return len(self.attempts)

    def counts_by_category(self) -> dict[str, int]:
        return dict(Counter(a["category"] for a in self.attempts))

    def exhausted(self) -> bool:
        return self.count() >= self.max_attempts

    def repeated(self, threshold: int = 2) -> bool:
        if len(self.attempts) < threshold:
            return False
        last = self.attempts[-1]["category"]
        return sum(1 for a in self.attempts if a["category"] == last) >= threshold


def detect_loop(attempt_state: AttemptState) -> bool:
    """Loop detection: the latest failure category repeats or total is capped."""

    if len(attempt_state.attempts) < 2:
        return False
    last = attempt_state.attempts[-1]["category"]
    last_prev = attempt_state.attempts[-2]["category"]
    if last == last_prev:
        return True
    return attempt_state.exhausted()


def route_failure(
    failure_message: str,
    *,
    stage: str = "",
    attempt_state: AttemptState | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> dict[str, Any]:
    """Classify a failure, update attempt state, and choose a next-step route."""

    state = attempt_state or AttemptState(max_attempts=max_attempts)
    if attempt_state is None:
        state.max_attempts = max_attempts
    category = classify_failure(failure_message, stage=stage)
    state.record(category, failure_message)
    if state.exhausted() or (detect_loop(state) and state.count() >= 3):
        route = "stop"
        guidance = "Retries exhausted or the same failure keeps repeating; stop and report."
    elif detect_loop(state):
        route = "reanalyze_root_cause" if category in {"pov_failed", "wrong_approach"} else "new_strategy"
        guidance = FAILURE_GUIDANCE.get(category, "")
    else:
        route = FAILURE_ROUTES.get(category, "retry_same")
        guidance = FAILURE_GUIDANCE.get(category, "")
    state.route = route
    state.guidance = guidance
    return {
        "category": category,
        "route": route,
        "guidance": guidance,
        "loop": detect_loop(state),
        "attempts": state.count(),
        "exhausted": state.exhausted(),
        "counts": state.counts_by_category(),
    }


def step_completed(result: Any) -> bool:
    """Structured completion predicate: only an explicit truthy flag advances."""

    if isinstance(result, bool):
        return result
    if isinstance(result, dict):
        return result.get("is_step_completed") is True or result.get("completed") is True
    return getattr(result, "is_step_completed", False) is True


def advance_plan(plan: list[Any], result: Any) -> tuple[list[Any], bool]:
    """Advance a plan only on a structured completion signal."""

    if not step_completed(result) or not plan:
        return plan, False
    return list(plan[1:]), True


STAGE_ANALYSIS = "analysis"
STAGE_IMPLEMENT = "implement"


@dataclass
class StageHandoff:
    stage: str = STAGE_ANALYSIS
    analysis_results: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)

    def add_message(self, role: str, content: str) -> None:
        self.messages.append({"role": role, "content": content})

    def finish_analysis(self, analysis_results: str, implementation_prompt: str) -> None:
        """Drop raw analysis history and re-render implementation from a summary."""

        self.analysis_results = analysis_results
        self.stage = STAGE_IMPLEMENT
        self.messages = [
            {
                "role": "user",
                "content": implementation_prompt.replace(
                    "{analysis_results}", analysis_results
                ),
            }
        ]

    def next_turn_prompt(self) -> str:
        if self.stage == STAGE_IMPLEMENT:
            return "Continue with the implement stage."
        return "Continue with the analysis stage."


def analyze_implement_prompt(template: str, analysis_results: str) -> str:
    return template.replace("{analysis_results}", analysis_results)


def bounded_decomposition(
    boundaries: list[str],
    *,
    limit: int = 5,
) -> dict[str, Any]:
    """Cap a decomposition at ``limit`` boundaries; report unresolved remainder."""

    if not boundaries:
        return {"boundaries": [], "unresolved": [], "at_limit": False}
    kept = list(boundaries[:limit])
    unresolved = list(boundaries[limit:])
    return {
        "boundaries": kept,
        "unresolved": unresolved,
        "at_limit": bool(unresolved),
    }


class PrefixFailureTracker:
    """Track failed path prefixes; descendants of a failed prefix are pruned."""

    def __init__(self) -> None:
        self.failures: list[tuple[str, ...]] = []

    def add_failure(self, path: list[str] | tuple[str, ...]) -> None:
        prefix = tuple(path)
        if prefix and prefix not in self.failures:
            self.failures.append(prefix)

    def is_failed(self, path: list[str] | tuple[str, ...]) -> bool:
        tup = tuple(path)
        return any(tup[: len(prefix)] == prefix for prefix in self.failures)

    def partition(
        self, paths: list[list[str]] | list[tuple[str, ...]]
    ) -> dict[str, list[list[str]]]:
        alive: list[list[str]] = []
        failed: list[list[str]] = []
        for p in paths:
            (failed if self.is_failed(p) else alive).append(list(p))
        return {"alive": alive, "failed": failed}
