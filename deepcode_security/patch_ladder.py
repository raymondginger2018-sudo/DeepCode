"""Patch validation ladder with typed outcomes and counterexample memory.

Borrowed from BugBuster ``patchagent/task.py`` and Lacrosse ``dspy/crash.py``:
ordered deterministic gates (format -> apply -> build -> replay PoV -> tests)
returning a typed ``ValidationResult``; failed attempts are remembered and fed
back as prohibited examples; per-stage partial score tracks progress.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ValidationResult(str, Enum):
    INVALID_PATCH_FORMAT = "InvalidPatchFormat"
    APPLY_FAILED = "ApplyFailed"
    BUILD_FAILED = "BuildFailed"
    BUILD_TIMEOUT = "BuildTimeout"
    REPLAY_FAILED = "ReplayFailed"
    REPLAY_TIMEOUT = "ReplayTimeout"
    FUNCTION_TEST_FAILED = "FunctionTestFailed"
    FUNCTION_TEST_TIMEOUT = "FunctionTestTimeout"
    BUG_DETECTED = "BugDetected"
    BUG_FREE = "BugFree"


FAILURE_ADVICE: dict[str, str] = {
    ValidationResult.INVALID_PATCH_FORMAT.value: "The patch is malformed; regenerate a unified diff.",
    ValidationResult.APPLY_FAILED.value: "The patch did not apply; re-read the target lines and regenerate.",
    ValidationResult.BUILD_FAILED.value: "The patched tree failed to build; fix the compile error.",
    ValidationResult.BUILD_TIMEOUT.value: "The build timed out; narrow the change.",
    ValidationResult.REPLAY_FAILED.value: "The original PoV still reproduces the bug; address the root cause.",
    ValidationResult.REPLAY_TIMEOUT.value: "PoV replay timed out; check for hangs/loops.",
    ValidationResult.FUNCTION_TEST_FAILED.value: "The patch eliminated the vulnerability but did not pass functionality tests.",
    ValidationResult.FUNCTION_TEST_TIMEOUT.value: "Function tests timed out.",
    ValidationResult.BUG_DETECTED.value: "The original bug was detected after the patch.",
    ValidationResult.BUG_FREE.value: "The patched build no longer exhibits the bug and tests pass.",
}

STAGE_WEIGHTS: dict[str, int] = {
    "apply": 1,
    "build": 2,
    "replay_pov": 3,
    "function_tests": 4,
}


@dataclass
class PatchLadder:
    apply: Callable[[str], Any] | None = None
    build: Callable[[str], Any] | None = None
    replay_pov: Callable[[str], Any] | None = None
    function_tests: Callable[[str], Any] | None = None
    counterexamples: list[str] = field(default_factory=list)
    max_counterexamples: int = 5

    def _check(
        self, gate: str, patch: str, default_failure: ValidationResult
    ) -> ValidationResult | None:
        fn = getattr(self, gate)
        if fn is None:
            return None
        try:
            res = fn(patch)
        except Exception as exc:  # noqa: BLE001 - gate failure is typed
            res = (False, str(exc))
        if res is True or res == "ok" or (isinstance(res, dict) and res.get("ok")):
            return None
        if isinstance(res, ValidationResult):
            return res
        if isinstance(res, tuple) and res and isinstance(res[0], ValidationResult):
            return res[0]
        if (
            isinstance(res, tuple)
            and res
            and isinstance(res[0], bool)
            and res[0] is False
        ):
            return default_failure
        if isinstance(res, str) and res in FAILURE_ADVICE:
            return ValidationResult(res)
        if res is False:
            return default_failure
        return None

    def validate(self, patch: str) -> dict[str, Any]:
        """Run the ladder in order; stop at first typed failure."""

        if not patch or "diff --git" not in patch and "--- " not in patch:
            return {
                "result": ValidationResult.INVALID_PATCH_FORMAT.value,
                "score": 0,
                "feedback": FAILURE_ADVICE[ValidationResult.INVALID_PATCH_FORMAT.value],
            }
        score = 0
        gates: tuple[tuple[str, ValidationResult, ValidationResult], ...] = (
            (
                "apply",
                ValidationResult.APPLY_FAILED,
                ValidationResult.INVALID_PATCH_FORMAT,
            ),
            ("build", ValidationResult.BUILD_FAILED, ValidationResult.BUILD_TIMEOUT),
            (
                "replay_pov",
                ValidationResult.REPLAY_FAILED,
                ValidationResult.REPLAY_TIMEOUT,
            ),
            (
                "function_tests",
                ValidationResult.FUNCTION_TEST_FAILED,
                ValidationResult.FUNCTION_TEST_TIMEOUT,
            ),
        )
        for gate, failed, timed_out in gates:
            outcome = self._check(gate, patch, failed)
            if outcome is not None:
                result = outcome
                self.remember_counterexample(patch)
                return {
                    "result": result.value,
                    "score": score,
                    "feedback": FAILURE_ADVICE.get(result.value, ""),
                }
            score = STAGE_WEIGHTS[gate]
        return {
            "result": ValidationResult.BUG_FREE.value,
            "score": score,
            "feedback": FAILURE_ADVICE[ValidationResult.BUG_FREE.value],
        }

    def remember_counterexample(self, patch: str) -> None:
        if patch and patch not in self.counterexamples:
            self.counterexamples.append(patch)
            if len(self.counterexamples) > self.max_counterexamples:
                self.counterexamples.pop(0)

    def counterexample_message(self, *, sample: int = 2) -> str:
        if not self.counterexamples:
            return ""
        chosen = random.sample(
            self.counterexamples, min(sample, len(self.counterexamples))
        )
        parts = [
            "Here are some wrong patches you generated previously, you CAN NOT use them again:"
        ]
        for idx, patch in enumerate(chosen, 1):
            parts.append(f"--- wrong patch {idx} ---\n{patch[:1200]}")
        return "\n".join(parts)


def pre_build_symbol_check(source: str, target_symbol: str | None) -> dict[str, Any]:
    """Cheap pre-build check: generated code still references the target."""

    if not target_symbol:
        return {"ok": True, "reason": "no target symbol declared"}
    ok = target_symbol in source
    return {
        "ok": ok,
        "reason": "ok"
        if ok
        else f"target function {target_symbol!r} not found in generated code",
    }


def typed_failure(result: str) -> ValidationResult | None:
    try:
        return ValidationResult(result)
    except ValueError:
        return None
