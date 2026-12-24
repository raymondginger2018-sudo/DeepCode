# -*- coding: utf-8 -*-
"""Advisory nudges when the agent's ``update_plan`` checklist goes stale.

``update_plan`` is the only place the model records progress, and the client
renders that checklist live. Models (DeepSeek included) tend to call it once
at the start and once at the end, so the user sees "Plan 0/5" until the turn
is already over. This tracker watches how many tool calls have run since the
last plan update and, when the plan still names an ``in_progress`` step,
injects one short reminder to advance it.

It is advisory only: it never edits the plan, never blocks a tool, and fires
at most twice per distinct plan revision so a model that ignores it does not
get a reminder on every batch. It also nudges once when a run has not written
a plan of its own yet — even if the tool still holds a checklist from an
earlier turn — once when a checklist has no step marked in_progress while work
continues, and once when a fully completed plan is followed by more tool calls
(a scope-leak / wrap-up reminder). A rejected ``update_plan`` call (invalid
arguments) is not counted as a successful plan update, so it neither arms the
tracker nor resets the stale clock.
"""

from __future__ import annotations

from typing import Any, Iterable

DEFAULT_STALE_TOOL_CALLS = 4
DEFAULT_UNPLANNED_TOOL_CALLS = 4
DEFAULT_COMPLETED_TOOL_CALLS = 10
_MAX_NUDGES_PER_PLAN = 2
# One closing reminder per distinct plan revision, bounded per run so a model
# that keeps ignoring it still ends the turn.
_MAX_CLOSING_NUDGES = 2
# Mirrors core.events.protocol.PLAN_TOOL_NAMES without importing it (that
# import would cycle through core.config -> core.agent_runtime).
_PLAN_TOOLS = frozenset({"update_plan", "plan"})


def _plan_steps(plan: Iterable[dict[str, str]] | None) -> tuple[tuple[str, str], ...]:
    steps: list[tuple[str, str]] = []
    for step in plan or ():
        if not isinstance(step, dict):
            continue
        steps.append((str(step.get("step", "")), str(step.get("status", ""))))
    return tuple(steps)


def _tool_name(call: Any) -> str:
    return str(getattr(call, "name", "") or "").lower()


def _call_id(call: Any) -> str:
    return str(getattr(call, "id", "") or "")


class PlanProgressNudge:
    """Remind the model to advance a checklist that has stopped moving."""

    def __init__(
        self,
        threshold: int = DEFAULT_STALE_TOOL_CALLS,
        unplanned_threshold: int = DEFAULT_UNPLANNED_TOOL_CALLS,
        completed_threshold: int = DEFAULT_COMPLETED_TOOL_CALLS,
    ) -> None:
        self.threshold = max(1, int(threshold))
        self.unplanned_threshold = max(1, int(unplanned_threshold))
        self.completed_threshold = max(1, int(completed_threshold))
        self._calls_since_plan = 0
        self._nudged_plan: tuple[tuple[str, str], ...] | None = None
        self._nudges_for_plan = 0
        self._completion_nudged_plan: tuple[tuple[str, str], ...] | None = None
        self._unplanned_calls = 0
        self._unplanned_nudged = False
        self._closing_nudges = 0
        self._closing_nudged_plan: tuple[tuple[str, str], ...] | None = None
        # A plan left in the tool from an earlier turn is not this run's work:
        # stay quiet about its *steps* until the model writes a plan this run,
        # but never let it suppress the no-plan reminder below.
        self._armed = False

    def observe(
        self,
        tool_calls: Iterable[Any],
        plan: Iterable[dict[str, str]] | None,
        *,
        failed_call_ids: Iterable[str] = (),
    ) -> str | None:
        """Observe one executed batch; return a reminder or ``None``.

        ``failed_call_ids`` names tool calls whose result was an error. A
        failed plan call is treated as an ordinary tool call: it neither arms
        the tracker nor counts as progress.
        """
        calls = list(tool_calls)
        steps = _plan_steps(plan)
        failed_ids = {str(cid) for cid in failed_call_ids or () if str(cid)}
        plan_called = any(
            _tool_name(call) in _PLAN_TOOLS
            and not (_call_id(call) and _call_id(call) in failed_ids)
            for call in calls
        )

        # An explicit plan call is the model doing the right thing: restart
        # the clock and let the next revision earn its own nudges.
        if plan_called:
            self._armed = True
            self._unplanned_nudged = True
            self._unplanned_calls = 0
            self._calls_since_plan = 0
            self._nudged_plan = None
            self._nudges_for_plan = 0
            self._completion_nudged_plan = None
            return None

        if not self._armed:
            # No update_plan call in THIS run yet. A checklist still sitting in
            # the tool from a prior turn must not silence the reminder: the
            # model has not planned this turn's work.
            self._unplanned_calls += len(calls)
            if (
                not self._unplanned_nudged
                and self._unplanned_calls >= self.unplanned_threshold
            ):
                self._unplanned_nudged = True
                return (
                    f"No plan yet after {self._unplanned_calls} tool calls this "
                    "turn. If this is more than a single quick step, call "
                    "update_plan as your next tool call with concrete, checkable "
                    "steps and acceptance criteria, keeping one step in_progress. "
                    "Batch independent read/grep/glob calls in the same message, "
                    "and use one run_steps call — not several bash calls — for a "
                    "known shell sequence."
                )
            return None

        if not steps:
            return None

        self._calls_since_plan += len(calls)
        if self._calls_since_plan < self.threshold:
            return None

        # A finished checklist that the model keeps working past is a scope
        # leak: remind it to wrap up once the acceptance criteria are verified.
        if all(status == "completed" for _, status in steps):
            if self._calls_since_plan < self.completed_threshold:
                return None
            if self._completion_nudged_plan == steps:
                return None
            self._calls_since_plan = 0
            self._completion_nudged_plan = steps
            return (
                "Plan complete: every step is marked completed. If the acceptance "
                "criteria have evidence, stop calling tools and give the final "
                "message now; only continue if a criterion still needs verification "
                "or a step is missing."
            )

        in_progress = [step for step, status in steps if status == "in_progress"]
        if steps == self._nudged_plan and self._nudges_for_plan >= _MAX_NUDGES_PER_PLAN:
            return None
        if not in_progress:
            self._calls_since_plan = 0
            self._nudged_plan = steps
            self._nudges_for_plan += 1
            return (
                f"Plan checkpoint: the checklist has no step marked in_progress "
                f"after {self.threshold}+ tool calls. Make update_plan your next "
                "tool call: mark the step you are working on in_progress (or mark "
                "the remaining steps completed and give the final answer if the "
                "work is finished) so the user can see which step is active."
            )

        self._calls_since_plan = 0
        self._nudged_plan = steps
        self._nudges_for_plan += 1
        step = in_progress[0] or "the current step"
        return (
            f"Plan checkpoint: the checklist still marks “{step}” as in_progress "
            f"after {self.threshold}+ tool calls. Make update_plan your next tool "
            "call, in the same message as any next independent read/grep/glob if "
            "you still need one. If that step is finished, mark it completed and "
            "mark the next step in_progress; if all remaining steps are already "
            "finished too, mark them completed in this same update_plan call and "
            "give the final answer; do not spend extra turns on plan bookkeeping "
            "after the plan is complete."
        )

    def closing_reminder(self, plan: Iterable[dict[str, str]] | None) -> str | None:
        """Remind the model when it tries to end a turn with an unfinished plan.

        Called only when the model produced a final answer without tool calls.
        It never edits the plan: the model must mark the leftover steps
        completed itself (or admit they are unfinished). A plan left over from
        an earlier turn is ignored until this run writes a plan of its own.
        The same plan revision is nudged at most once, and the total per run is
        bounded so an ignoring model still reaches its final answer.
        """
        if not self._armed:
            return None
        steps = _plan_steps(plan)
        if not steps:
            return None
        unfinished = [(step, status) for step, status in steps if status != "completed"]
        if not unfinished:
            return None
        if steps == self._closing_nudged_plan:
            return None
        if self._closing_nudges >= _MAX_CLOSING_NUDGES:
            return None
        self._closing_nudges += 1
        self._closing_nudged_plan = steps
        listed = "; ".join(
            f"{step} ({status or 'pending'})" for step, status in unfinished[:5]
        )
        if len(unfinished) > 5:
            listed += f"; … and {len(unfinished) - 5} more"
        return (
            f"Plan not closed: {len(unfinished)} of {len(steps)} step(s) are "
            f"still unfinished: {listed}. You are about to end the turn. If "
            "those steps are already done — including a step that is just this "
            "final reply — make update_plan your next tool call to mark them "
            "completed, then give the final answer. If they are not done, either "
            "continue working on them or state plainly in the final answer what "
            "is unfinished and why you are stopping."
        )
