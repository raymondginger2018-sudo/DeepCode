"""update_plan — the agent's self-maintained TODO / checklist (C1).

A general agent should decide *how* to work, not follow a code-prescribed
pipeline. This tool lets the model lay out and track its own steps for a
multi-step task: it supplies the full list of steps, each ``pending`` /
``in_progress`` / ``completed``, and calls the tool again to advance progress.
At most one step may be ``in_progress`` at a time. Passing an empty list
clears the plan.

Pure session state: it records the plan and echoes a rendered checklist back to
the model (and the UI, via the tool card). It never touches the workspace or the
security posture, so it is side-effect-free and auto-allowed.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from core.agent_runtime.tools.base import Tool, tool_parameters
from core.events.protocol import (
    MAX_PLAN_STEP_CHARS,
    MAX_PLAN_STEPS,
    PlanStep,
    PlanStepStatus,
    parse_plan_update,
)

_STATUSES = tuple(status.value for status in PlanStepStatus)
_GLYPH = {
    PlanStepStatus.PENDING.value: "☐",
    PlanStepStatus.IN_PROGRESS.value: "▶",
    PlanStepStatus.COMPLETED.value: "☑",
}


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "explanation": {
                "type": "string",
                "description": "Optional one-line note about this plan update.",
            },
            "plan": {
                "type": "array",
                "description": (
                    "The full list of steps (replaces the previous plan; pass [] "
                    "to clear it)."
                ),
                "maxItems": MAX_PLAN_STEPS,
                "items": {
                    "type": "object",
                    "properties": {
                        "step": {
                            "type": "string",
                            "maxLength": MAX_PLAN_STEP_CHARS,
                            "description": "Task step text.",
                        },
                        "status": {
                            "type": "string",
                            "enum": list(_STATUSES),
                            "description": "Step status.",
                        },
                    },
                    "required": ["step", "status"],
                },
            },
        },
        "required": ["plan"],
    }
)
class UpdatePlanTool(Tool):
    """The agent's own TODO plan. At most one step may be in_progress."""

    def __init__(self) -> None:
        self._plan: list[dict[str, str]] = []

    @property
    def name(self) -> str:
        return "update_plan"

    @property
    def description(self) -> str:
        return (
            "Maintain a short TODO plan for a multi-step task. Provide the full "
            "list of steps (each with status pending | in_progress | completed; "
            "common aliases such as todo/done/in-progress are accepted) and an "
            "optional one-line explanation. At most one step may be in_progress "
            "at a time, with at most "
            f"{MAX_PLAN_STEPS} steps of {MAX_PLAN_STEP_CHARS} characters. Pass "
            "an empty list to clear the plan. Call it again immediately after "
            "each step finishes — mark that step completed and the next one "
            "in_progress, before starting the next step — so the user sees "
            "progress as it happens; never wait until the end to mark "
            "everything completed. Use it to plan and track your own work on "
            "non-trivial tasks."
        )

    @property
    def read_only(self) -> bool:
        # No workspace / security side effects — benign, must not be gated.
        return True

    @property
    def plan(self) -> list[dict[str, str]]:
        """The current plan (for a UI to render)."""
        return list(self._plan)

    def restore_plan(self, plan: Iterable[PlanStep]) -> None:
        """Seed plan state from persisted history without emitting a result."""
        self._plan = [
            {"step": item.step, "status": item.status.value} for item in plan
        ]

    async def execute(self, **kwargs: Any) -> Any:
        try:
            update = parse_plan_update(kwargs)
        except ValueError as exc:
            return f"Error: {exc}"

        self._plan = [
            {"step": item.step, "status": item.status.value} for item in update.plan
        ]
        return self._render(update.explanation or "")

    def _render(self, explanation: str) -> str:
        if not self._plan:
            head = "Plan cleared"
            if explanation:
                head += f" — {explanation}"
            return head
        done = sum(1 for s in self._plan if s["status"] == "completed")
        head = f"Plan updated ({done}/{len(self._plan)} done)"
        if explanation:
            head += f" — {explanation}"
        body = "\n".join(f"{_GLYPH[s['status']]} {s['step']}" for s in self._plan)
        return f"{head}\n{body}"
