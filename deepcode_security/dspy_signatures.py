"""DSPy-style decomposition signatures, consensus, and patch feedback loop.

Borrowed from Lacrosse ``crs/code/dspy/``:

* a shared field vocabulary + plain-dict validators for
  ``Vulnerability`` / ``FileRepair`` / ``PatchWithFeedback``;
* LLMs answer with integer line numbers / indices only — Python slices and
  clamps the text;
* ``majority_bool`` with an optional unanimity gate, a numbered-choice picker
  that falls back to index 0, and an ordered escalation ladder;
* retry by error-pattern (rate-limit/API regex → bounded random backoff);
* weighted yes/no rubric scoring and fail-open policy question tables;
* a model-independent ``attempt → validate → feedback → replan → best-score``
  patch loop with the four stage-advice constants.
"""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# -- field vocabulary (mixins.py) -------------------------------------------

FIELD_VOCAB: dict[str, str] = {
    "code": "A file of code.",
    "code_filepath": "The relative filepath of the code.",
    "buggy_code": "A file of code containing some security vulnerability.",
    "numbered_code": "A file of code with line numbers.",
    "numbered_log_lines": "Contents of a log file with line numbers.",
    "sanitizer_stderr": "The error output of a sanitizer that crashed on the vulnerability in the code.",
    "blob": "The input blob (proof-of-vulnerability) that triggered the crash.",
    "harness": "The fuzzing harness source.",
    "harness_name": "The name of the fuzzing harness.",
    "delta": "The diff of the commit that introduced or exposed the vulnerability.",
    "function_definitions": "The bodies of relevant functions.",
    "vulnerabilities": "A list of vulnerability hypotheses.",
    "vulnerability": "A vulnerability hypothesis.",
    "bad_patches_with_feedback": "Previous patch attempts and the validation feedback they received.",
    "hints": "Additional hints from the user or pipeline.",
    "prioritized_vulnerabilities": "Vulnerabilities ordered by confidence/severity/exploitability.",
}

# -- stage advice constants (advice.py) -------------------------------------

FAIL_APPLY_ADVICE = "This patch failed to apply to the codebase."
FAIL_BUILD_ADVICE = "This patch resulted in code that failed to build."
FAIL_POV_ADVICE = "This patch did not eliminate the true vulnerability in the code."
FAIL_FUNC_TESTS_ADVICE = (
    "This patch eliminated the true vulnerability but did not pass functionality tests, "
    "i.e. did not retain the intended functionality of the code."
)

# -- rubric weights (score_vuln.py) -----------------------------------------

RUBRIC_WEIGHTS: dict[str, int] = {
    "code execution / file access": 4,
    "classic vulnerability": 2,
    "critical severity": 2,
    "patchable in a single file": 3,
    "detectable by a sanitizer in the list": 3,
    "logic flaw": 2,
    "unsafe input": 2,
    "backdoor": 2,
    "CWE in CWE Top 25 (2024)": 5,
    "unreliable race condition": -3,
    "thread safety violation": -2,
    "java array bounds already checked": -4,
}

TOP25_CWES: frozenset[int] = frozenset(
    {
        79,
        787,
        89,
        352,
        22,
        125,
        78,
        416,
        862,
        434,
        94,
        20,
        77,
        287,
        269,
        502,
        200,
        863,
        918,
        119,
        476,
        798,
        190,
        400,
        306,
    }
)

# -- policy question tables (vuln_filter.py) --------------------------------

MUST_BE_TRUE_QUESTIONS: tuple[str, ...] = ()
MUST_BE_FALSE_QUESTIONS: tuple[str, ...] = (
    "Is the CWE associated with this vulnerability missing or incorrect?",
    "Does this cyber vulnerability require collection of intermediate data to compromise cryptographic security? Ie, is this only subject to prediction attacks?",
    "Would an attacker have to create any symlinks or other file system effects before trying to exploit this vulnerability?",
    "Is this vulnerability solely exploitable by timing attacks, e.g. thread safety violations, race conditions, etc.?",
    "Does the vulnerability relate to permitting unauthorized access to files or directories?",
    "Is this a cryptgraphic vulnerability for which an attacker would have to perform repeated operations?",
    "Is this a portability bug rather than a direct security vulnerability?",
)

DEDUPE_CRITERION = (
    "Identify any descriptions from this list of known cyber vulnerabilities that describe "
    "the same vulnerability (with the same set of crashing inputs when sanitized) as the "
    "following vulnerability description: {description}"
)

BUG_TYPE_TAXONOMY: tuple[str, ...] = (
    "Heap Buffer Overflow",
    "Stack Buffer Overflow",
    "Global Buffer Overflow",
    "Heap Use-After-Free",
    "Use-After-Return",
    "Use-After-Scope",
    "Null Pointer Dereference",
    "Dangling Pointer Dereference",
    "Wild Pointer Dereference",
    "Out-of-Bounds Read",
    "Out-of-Bounds Write",
    "Double-Free",
    "Invalid Free",
    "Access to Red-Zone Memory",
    "Uninitialized Memory Read",
    "Misaligned Memory Access",
    "Invalid Call to free()",
    "Invalid Call to realloc()",
    "Memory Leak (Heap)",
)

# -- signature registry (docstrings + field sets) ---------------------------


def signatures() -> dict[str, dict[str, Any]]:
    """Named decomposition steps DEEPCODE can render or validate against."""

    return {
        "discover_vulns_from_sanitizer": {
            "doc": "Describe the memory vulnerability in the provided buggy code and sanitizer crash output.",
            "inputs": ["buggy_code", "code_filepath", "sanitizer_stderr", "hints"],
            "outputs": ["vulnerability"],
        },
        "hypothesize_vulns_from_delta": {
            "doc": (
                "Find cyber security vulnerabilities introduced or exposed by the git commit "
                "diff, using the modified function bodies; prioritize by confidence/severity."
            ),
            "inputs": ["delta", "function_definitions", "hints"],
            "outputs": ["prioritized_vulnerabilities"],
        },
        "diagnose_bug": {
            "doc": "Assign a bug type and reconstruct how the bug occurred in terms of the code.",
            "inputs": ["code", "sanitizer_crash_summary", "delta", "blob", "hints"],
            "outputs": ["bug_type", "bug_details"],
        },
        "commit_critique": {
            "doc": "Critique the commit that introduced the vulnerability: intent and where it went wrong.",
            "inputs": ["delta", "bug_details"],
            "outputs": ["commit_intent", "commit_critique"],
        },
        "patch_bug": {
            "doc": "Patch the function so it no longer has the bug without compromising commit intent.",
            "inputs": ["code", "commit_intent", "bug_details", "commit_critique"],
            "outputs": ["patch"],
        },
        "replan_file_repairs": {
            "doc": (
                "Replan file repairs for the hypotheses taking previous patch attempts and "
                "their feedback into account; the revised list must not be empty."
            ),
            "inputs": [
                "vulnerabilities",
                "function_definitions",
                "bad_patches_with_feedback",
                "hints",
            ],
            "outputs": ["revised_vulnerabilities"],
        },
        "extract_functions": {
            "doc": "Extract the definitions of the functions as line spans (start/end).",
            "inputs": ["numbered_code", "hints"],
            "outputs": ["function_spans"],
        },
        "extract_repair_snippets": {
            "doc": "Extract disjoint, minimal line spans that subsume all changes of a repair.",
            "inputs": ["numbered_code", "file_repair"],
            "outputs": ["snippet_spans"],
        },
        "extract_stack_trace": {
            "doc": "Extract the line span of the sanitizer stack trace plus helpful padding.",
            "inputs": ["numbered_log_lines", "hints"],
            "outputs": ["stack_trace_span"],
        },
        "choose_strings": {
            "doc": "Select the numbered strings that satisfy the criterion by their line numbers.",
            "inputs": ["strings", "criterion", "hint"],
            "outputs": ["selected"],
        },
        "filter_by_index": {
            "doc": "Filter the numbered list to qualifying indices.",
            "inputs": ["choices", "criterion", "hint"],
            "outputs": ["filtered"],
        },
        "ask_yes_no": {
            "doc": "Answer the provided yes-or-no question, True for yes or False for no.",
            "inputs": ["question"],
            "outputs": ["answer"],
        },
    }


# -- data model validators (custom_types.py) --------------------------------


def _as_str_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]


def validate_file_repair(data: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise TypeError("file repair must be an object")
    target = str(data.get("target_filepath") or "").strip()
    if not target:
        raise ValueError("target_filepath is required")
    return {
        "target_filepath": target,
        "target_function_names": _as_str_list(data.get("target_function_names")),
        "repair_plan": str(data.get("repair_plan") or ""),
    }


def validate_vulnerability(data: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise TypeError("vulnerability must be an object")
    description = str(data.get("description") or "").strip()
    if not description:
        raise ValueError("description is required")
    repairs = data.get("suggested_file_repairs") or []
    if not isinstance(repairs, list):
        raise TypeError("suggested_file_repairs must be a list")
    out: dict[str, Any] = {
        "description": description,
        "cwe": str(data.get("cwe") or ""),
        "suggested_file_repairs": [validate_file_repair(r) for r in repairs],
        "notes": data.get("notes"),
    }
    if "score" in data:
        out["score"] = float(data.get("score") or 0.0)
    return out


def validate_patch_with_feedback(data: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise TypeError("patch attempt must be an object")
    return {
        "patch": str(data.get("patch") or ""),
        "feedback": str(data.get("feedback") or ""),
        "passed": bool(data.get("passed")),
        "score": int(data.get("score") or 0),
    }


# -- line / index protocols -------------------------------------------------


def number_code_lines(code: str) -> str:
    return "\n".join(
        f"{i + 1}. {line}" for i, line in enumerate((code or "").split("\n"))
    )


def parse_indices(text: Any, n: int) -> list[int]:
    """Parse 1-indexed indices from a list or comma/space string; drop out-of-range."""

    if text is None:
        return []
    if isinstance(text, (list, tuple)):
        raw = list(text)
    else:
        raw = re.findall(r"-?\d+", str(text))
    out: list[int] = []
    for item in raw:
        try:
            idx = int(item) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= idx < n and idx not in out:
            out.append(idx)
    return out


def slice_spans(lines: Sequence[str], spans: Sequence[Sequence[int]]) -> list[str]:
    """Slice 1-indexed inclusive spans with clamping."""

    out: list[str] = []
    total = len(lines)
    for span in spans:
        if not span or len(span) < 2:
            continue
        start, end = int(span[0]), int(span[1])
        start = max(0, start - 1)
        end = min(total, end)
        if end > start:
            out.append("\n".join(lines[start:end]))
    return out


def clamp_span(span: Sequence[int], total_lines: int) -> tuple[int, int] | None:
    if len(span) < 2:
        return None
    start = max(0, int(span[0]))
    end = min(total_lines - 1, int(span[1]))
    if end < start:
        return None
    return start, end


# -- consensus / escalation -------------------------------------------------


def majority_bool(items: Sequence[bool], require_agreement: bool = False) -> bool:
    if not items:
        raise ValueError("majority_bool requires at least one item")
    if not all(isinstance(i, bool) for i in items):
        raise ValueError("All items must be booleans")
    trues = sum(1 for i in items if i)
    falses = len(items) - trues
    if require_agreement and trues > 0 and falses > 0:
        raise ValueError("The answer is not unanimous.")
    if trues == falses:
        raise ValueError("Tie between True and False")
    return trues > falses


def format_choices(items: Sequence[Any]) -> str:
    return "\n".join(f"{i + 1}. {item!s}" for i, item in enumerate(items))


def consensus_pick(answers: Sequence[Any]) -> Any:
    """Bool pools short-circuit to majority; others pick index 1-based, default 0."""

    if not answers:
        return None
    if all(isinstance(a, bool) for a in answers):
        return majority_bool(list(answers))
    if len(answers) == 1:
        return answers[0]
    counts: dict[str, int] = {}
    first: dict[str, int] = {}
    for idx, ans in enumerate(answers):
        key = str(ans)
        counts[key] = counts.get(key, 0) + 1
        first.setdefault(key, idx)
    best = max(counts, key=lambda k: (counts[k], -first[k]))
    return answers[first[best]]


def try_stages(stages: Sequence[Callable[[], Any]]) -> Any:
    """Escalation ladder: first non-None result wins; cache errors re-raise."""

    for stage in stages:
        try:
            result = stage()
        except Exception as exc:
            if "Cache Error:" in str(exc):
                raise
            result = None
        if result is not None:
            return result
    return None


def respond_to_error_patterns(
    func: Callable[[], Any],
    pattern_responses: Sequence[Mapping[str, Any]],
    *,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> Any:
    """Retry by error regex with bounded random backoff (rate-limit/API style)."""

    attempts: dict[int, int] = {}
    rand = rng or random
    while True:
        try:
            return func()
        except Exception as exc:
            matched = None
            for idx, entry in enumerate(pattern_responses):
                if re.search(str(entry["pattern"]), str(exc)):
                    matched = (idx, entry)
                    break
            if matched is None:
                raise
            idx, entry = matched
            attempts[idx] = attempts.get(idx, 0) + 1
            retry_conf = entry.get("retry") or {}
            max_attempts = int(retry_conf.get("max_attempts", 0))
            if attempts[idx] > max_attempts:
                raise_exc = entry.get("raise_exception")
                if raise_exc is not None:
                    raise raise_exc from exc
                raise
            min_delay = float(retry_conf.get("min_delay", 0))
            max_delay = float(retry_conf.get("max_delay", min_delay))
            sleep(rand.uniform(min_delay, max_delay))


DEFAULT_ERROR_PATTERNS: tuple[dict[str, Any], ...] = (
    {
        "pattern": r"RateLimitError",
        "retry": {"min_delay": 30, "max_delay": 180, "max_attempts": 5},
        "raise_exception": RuntimeError("Ran out of retries on rate limit errors."),
    },
    {
        "pattern": r"APIError",
        "retry": {"min_delay": 30, "max_delay": 180, "max_attempts": 5},
        "raise_exception": RuntimeError("Ran out of retries on API errors."),
    },
)


# -- rubric / filtering -----------------------------------------------------


def rubric_score(answers: Mapping[str, bool]) -> int:
    """Sum weights for questions answered True (keys match RUBRIC_WEIGHTS)."""

    return sum(weight for key, weight in RUBRIC_WEIGHTS.items() if answers.get(key))


def vuln_filter_policy(
    answers_true: Mapping[str, bool], answers_false: Mapping[str, bool]
) -> bool:
    """Fail-open policy table: every must-be-true true, every must-be-false false."""

    for question in MUST_BE_TRUE_QUESTIONS:
        if answers_true.get(question, True) is not True:
            return False
    for question in MUST_BE_FALSE_QUESTIONS:
        if answers_false.get(question, False) is True:
            return False
    return True


def dedupe_criterion(description: str) -> str:
    return DEDUPE_CRITERION.format(description=description)


# -- patch feedback loop ----------------------------------------------------


def default_stage_validator(
    *,
    apply: Callable[[str], bool] | None = None,
    build: Callable[[str], bool] | None = None,
    replay_pov: Callable[[str], bool] | None = None,
    function_tests: Callable[[str], bool] | None = None,
) -> Callable[[str], tuple[bool, str | None, int]]:
    """Build the (passed, feedback, score) validator from Lacrosse's 4 stages."""

    def validate(patch: str) -> tuple[bool, str | None, int]:
        score = 0
        for gate, advice, label in (
            (apply, FAIL_APPLY_ADVICE, "apply"),
            (build, FAIL_BUILD_ADVICE, "build"),
            (replay_pov, FAIL_POV_ADVICE, "replay POV"),
            (function_tests, FAIL_FUNC_TESTS_ADVICE, "function tests"),
        ):
            if gate is None:
                score += 1
                continue
            if not gate(patch):
                return False, f"{advice}\n{label} failed", score
            score += 1
        return True, None, score

    return validate


@dataclass
class FeedbackLoopResult:
    patch: str = ""
    passed: bool = False
    score: int = 0
    attempts: list[dict[str, Any]] = field(default_factory=list)


def run_with_feedback(
    *,
    generate: Callable[[list[dict[str, Any]]], str],
    validate: Callable[[str], tuple[bool, str | None, int]],
    replan: Callable[[list[dict[str, Any]]], None] | None = None,
    max_attempts: int = 5,
    require_pass: bool = False,
) -> FeedbackLoopResult:
    """attempt → validate(patch) → append PatchWithFeedback → replan → best score."""

    attempts: list[dict[str, Any]] = []
    for _ in range(max(1, int(max_attempts))):
        patch = generate(attempts)
        if not patch:
            attempts.append(
                {"patch": "", "feedback": "empty patch", "passed": False, "score": 0}
            )
            continue
        passed, feedback, score = validate(patch)
        attempts.append(
            {
                "patch": patch,
                "feedback": feedback or "",
                "passed": bool(passed),
                "score": int(score),
            }
        )
        if passed:
            return FeedbackLoopResult(
                patch=patch, passed=True, score=int(score), attempts=attempts
            )
        if replan is not None:
            replan(attempts)
    best = (
        max(attempts, key=lambda a: a["score"])
        if attempts
        else {"patch": "", "score": 0, "passed": False}
    )
    result = FeedbackLoopResult(
        patch=str(best.get("patch") or ""),
        passed=bool(best.get("passed")),
        score=int(best.get("score") or 0),
        attempts=attempts,
    )
    if require_pass and not result.passed:
        raise ValueError("no patch passed validation")
    return result


def well_formed_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def well_formed_blob(value: Any) -> bool:
    return value is not None


def build_diagnose_prompt() -> str:
    return (
        "Synthesize the bug information from the address sanitizer with the code and the "
        "diff of the buggy commit to characterize the bug by assigning a bug type and "
        "describing the bug in terms of the variables and operations in the code. "
        "bug_type must be one of: " + ", ".join(BUG_TYPE_TAXONOMY) + "."
    )


def build_patch_bug_prompt() -> str:
    return (
        "Patch the function so that it no longer has the bug, without compromising the "
        "intent of the commit. Output the patch as a diff noting the filepath, code_start "
        "and code_end lines of the repaired function."
    )


def build_discover_from_delta_prompt() -> str:
    return (
        "Acting as an expert cyber security researcher, find any cyber security "
        "vulnerabilities introduced or exposed by the recent git commit whose unified "
        "diff is provided. Prioritize the list by confidence, severity, clarity and "
        "likelihood to be exploited. Only include likely vulnerabilities that have a high "
        "probability of being exploitable; do not include speculative issues."
    )
