"""Static input/output contracts for workflow steps.

Borrowed from Patchwork ``step.py`` / ``step_typing.py``: steps declare their
required and optional input keys; ``and_or`` conditions describe alternative
required keys; ``validate_steps_with_inputs`` unions outputs along the step
list and reports all errors grouped by step, including missing/excess keys.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

COMPLETED = "completed"
SKIPPED = "skipped"
WARNING = "warning"
FAILED = "failed"

STATUS_PRIORITY = {COMPLETED: 1, SKIPPED: 2, WARNING: 3, FAILED: 4}


def worst_status(statuses: list[str]) -> str:
    if not statuses:
        return COMPLETED
    return max(statuses, key=lambda s: STATUS_PRIORITY.get(s, 0))


@dataclass
class StepTypeConfig:
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    and_or: tuple[tuple[str, ...], ...] = ()

    def check(self, inputs: Mapping[str, Any], *, allow_extra: bool = False) -> list[str]:
        errors: list[str] = []
        for key in self.required:
            if key not in inputs:
                errors.append(f"Missing required input data: {key}")
        if self.and_or:
            satisfied = [group for group in self.and_or if any(k in inputs for k in group)]
            if not satisfied:
                flat = ", ".join(k for group in self.and_or for k in group)
                errors.append(f"At least one of {flat} has to be set")
            else:
                chosen = satisfied[0]
                present = {k for k in chosen if k in inputs}
                for group in self.and_or:
                    if group is chosen:
                        continue
                    for key in group:
                        if key in inputs and key not in present:
                            errors.append(f"Excess input data: {key} cannot be set at the same time")
        allowed = set(self.required) | set(self.optional)
        for group in self.and_or:
            allowed |= set(group)
        if allow_extra:
            return errors
        for key in inputs:
            if key not in allowed:
                errors.append(f"Excess input data: {key} is not accepted by this step")
        return errors


@dataclass
class StepContract:
    name: str
    input_config: StepTypeConfig = field(default_factory=StepTypeConfig)
    outputs: tuple[str, ...] = ()
    run: Any = None

    def validate_inputs(self, inputs: Mapping[str, Any], *, allow_extra: bool = False) -> list[str]:
        return self.input_config.check(inputs, allow_extra=allow_extra)


def validate_steps_with_inputs(
    steps: list[StepContract], initial_inputs: Mapping[str, Any]
) -> dict[str, Any]:
    """Walk the step list, union outputs, and report errors grouped by step."""

    available: set[str] = set(initial_inputs)
    errors: dict[str, list[str]] = {}
    for step in steps:
        step_inputs = {k: v for k, v in ((k, True) for k in available)}
        step_errors = step.validate_inputs(step_inputs, allow_extra=True)
        if step_errors:
            errors[step.name] = step_errors
        else:
            available.update(step.outputs)
    return {
        "ok": not errors,
        "errors": errors,
        "available_outputs": sorted(available),
    }


def masked_debug(data: Mapping[str, Any], *, max_chars: int = 1000) -> str:
    """Debug dump that masks secret-looking keys and caps length."""

    masked: dict[str, Any] = {}
    for key, value in data.items():
        lowered = key.lower()
        if any(tok in lowered for tok in ("api_key", "token", "secret", "password")):
            masked[key] = "***"
        else:
            masked[key] = value
    text = repr(masked)
    if len(text) > max_chars:
        text = text[:max_chars] + "...[truncated]"
    return text


@dataclass
class StepResult:
    status: str = COMPLETED
    output: Any = None
    error: str = ""

    def __post_init__(self) -> None:
        if self.status not in STATUS_PRIORITY:
            self.status = FAILED


def run_step_safely(step: StepContract, inputs: Mapping[str, Any]) -> StepResult:
    """Run a step, converting exceptions and output statuses into StepResult."""

    if step.run is None:
        return StepResult(status=SKIPPED, error="no run function")
    try:
        result = step.run(inputs)
    except Exception as exc:  # noqa: BLE001 - step failures are data
        return StepResult(status=FAILED, error=str(exc))
    if isinstance(result, StepResult):
        return result
    if isinstance(result, dict) and "status" in result:
        return StepResult(
            status=str(result.get("status", COMPLETED)),
            output=result,
            error=str(result.get("error", "")),
        )
    return StepResult(status=COMPLETED, output=result)
