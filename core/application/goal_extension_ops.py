"""Thin Thread Goal extension over the ordinary Turn lifecycle."""

from __future__ import annotations

from .goal_extension_common import (
    GOAL_STALLED_TURN_LIMIT,
    GOAL_UNATTENDED_CONTINUATION_LIMIT,
    GoalContinuationRejected,
    GoalContinueDisposition,
    GoalContinueResult,
    _checklist_section,
    _goal_work,
    logger,
)

import logging
import threading
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator
from core.agent_runtime.goal_runtime import (
    GOAL_TOOL_NAMES,
    GoalRuntimeContext,
    GoalRuntimeHandler,
)
from core.application.errors import (
    ConflictError,
    GoalNotFoundError,
    InvalidArgumentError,
    TurnAlreadyRunningError,
    TurnNotFoundError,
)
from core.application.goal_handoff import (
    handoff_prompt_section,
    stop_requested,
    write_handoff_snapshot,
)
from core.application.goal_turn_port import GoalTurnAssociation, GoalTurnPort
from core.application.views import thread_goal_view
from core.domain.item import Item, ItemKind, ItemStatus
from core.domain.message_provenance import (
    ClientSurface,
    GoalPrompt,
    TurnInputSource,
    goal_prompt,
)
from core.domain.thread_goal import (
    GOAL_OBJECTIVE_INPUT_MAX_CHARS,
    GOAL_OUTCOME_EVIDENCE_MAX_ITEMS,
    GOAL_OUTCOME_EVIDENCE_SUMMARY_MAX_CHARS,
    GOAL_OUTCOME_REASON_MAX_CHARS,
    KEEP_TIME_BUDGET,
    GoalCheck,
    GoalEvidenceRef,
    GoalOutcome,
    ThreadGoal,
    ThreadGoalStatus,
    validate_goal_checks,
)
from core.domain.turn import Turn, TurnStatus
from core.sessions.thread_goal_store import (
    ThreadGoalConflictError,
    ThreadGoalIdentityRetiredError,
    ThreadGoalRecord,
    ThreadGoalStore,
)
from core.skills.models import MAX_SELECTED_SKILLS, SkillSelection


class GoalExtensionOps:
    def _pause_after_restart_locked(self, goal: ThreadGoal) -> None:
        reason = "Paused because DeepCode restarted; resume the Goal to continue."
        try:
            updated = self.store.update(
                goal.thread_id,
                expected_goal_id=goal.id,
                transform=lambda current: current.user_transition(
                    ThreadGoalStatus.PAUSED
                ),
                reason=reason,
                source="runtime",
            )
        except (ThreadGoalConflictError, ValueError):
            logger.info("Goal %s changed before it could be paused", goal.id)
            return
        self._notify(goal.thread_id, updated)
        self._emit(
            goal.thread_id,
            "goal.paused",
            {"goalId": updated.id, "status": updated.status.value, "reason": reason},
        )


    def on_turn_settled(self, turn: Turn) -> None:
        """Account a durable Turn and continue only from normal completion."""

        if turn.goal_id is None:
            if turn.status is TurnStatus.COMPLETED:
                self.continue_if_idle(turn.thread_id)
            return
        with self._lock(turn.thread_id):
            updated, _ = self._account_goal_turn_locked(turn)
            goal_turns = (
                self.turns.list_for_goal(turn.thread_id, turn.goal_id)
                if updated is not None
                else ()
            )
            if (
                updated is not None
                and turn.status is TurnStatus.COMPLETED
                and goal_turns
                and goal_turns[-1].id == turn.id
            ):
                self._continue_if_idle_locked(updated)


    def _account_goal_turn_locked(
        self,
        turn: Turn,
    ) -> tuple[ThreadGoal | None, bool]:
        goal = self.read(turn.thread_id)
        if goal is None or goal.id != turn.goal_id:
            return None, False
        tokens = self._turn_tokens(turn.id)
        elapsed = self._turn_elapsed_seconds(turn)
        reason = {
            TurnStatus.COMPLETED: "turn completed",
            TurnStatus.INTERRUPTED: "turn interrupted",
            TurnStatus.FAILED: self._runtime_failure_reason(turn),
        }.get(turn.status, "turn settled")
        try:
            updated, applied = self.store.settle_turn(
                turn.thread_id,
                expected_goal_id=goal.id,
                turn_id=turn.id,
                transform=lambda current: self._settled_goal(
                    current,
                    turn=turn,
                    tokens=tokens,
                    elapsed_seconds=elapsed,
                ),
                reason=reason,
            )
        except ThreadGoalConflictError:
            logger.info(
                "Goal changed while Turn %s was being accounted",
                turn.id,
            )
            return None, False
        if not applied:
            return updated, False
        self._notify(turn.thread_id, updated)
        if (
            turn.status is TurnStatus.FAILED
            and updated.status is ThreadGoalStatus.BLOCKED
        ):
            self._emit(
                turn.thread_id,
                "goal.blocked",
                {
                    "goalId": updated.id,
                    "turnId": turn.id,
                    "reason": reason,
                },
            )
        return updated, True


    def _user_transition(
        self,
        thread_id: str,
        *,
        expected_goal_id: str,
        status: ThreadGoalStatus,
        reason: str,
    ) -> ThreadGoal:
        with self._lock(thread_id):
            return self._user_transition_locked(
                thread_id,
                expected_goal_id=expected_goal_id,
                status=status,
                reason=reason,
            )


    def _user_transition_locked(
        self,
        thread_id: str,
        *,
        expected_goal_id: str,
        status: ThreadGoalStatus,
        reason: str,
    ) -> ThreadGoal:
        try:
            updated = self.store.update(
                thread_id,
                expected_goal_id=expected_goal_id,
                transform=lambda current: current.user_transition(status),
                reason=reason,
                source="user",
                guard=(
                    self._ensure_continuation_allowed_record
                    if status is ThreadGoalStatus.ACTIVE
                    else None
                ),
            )
        except ThreadGoalConflictError as exc:
            raise ConflictError(str(exc)) from exc
        except ValueError as exc:
            raise ConflictError(str(exc)) from exc
        self._notify(thread_id, updated)
        self._emit(
            thread_id,
            f"goal.{status.value}",
            {"goalId": updated.id, "status": updated.status.value},
        )
        return updated


    def _continue_if_idle_locked(
        self,
        goal: ThreadGoal,
        *,
        client_surface: ClientSurface = ClientSurface.INTERNAL,
        connection_id: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        latest = self.read(goal.thread_id)
        if (
            latest is None
            or latest.id != goal.id
            or latest.status is not ThreadGoalStatus.ACTIVE
        ):
            return
        if latest.id in self._pause_after_queued:
            self._pause_after_queued.discard(latest.id)
            if client_surface is ClientSurface.INTERNAL:
                self._pause_after_restart_locked(latest)
                return
        if client_surface is ClientSurface.INTERNAL:
            stop = stop_requested(self._workspace(latest.thread_id))
            if stop is not None:
                self._block_unattended_locked(
                    latest,
                    f"Stopped by .deepcode/goal/AGENT_STOP: {stop}",
                )
                return
            automatic = self._automatic_turn_work(
                latest,
                limit=(
                    GOAL_STALLED_TURN_LIMIT
                    if latest.has_budget
                    else GOAL_UNATTENDED_CONTINUATION_LIMIT
                ),
            )
            stalled = self._stalled_reason(automatic)
            if stalled is None and (
                not latest.has_budget
                and len(automatic) >= GOAL_UNATTENDED_CONTINUATION_LIMIT
            ):
                stalled = (
                    f"Stopped after {GOAL_UNATTENDED_CONTINUATION_LIMIT} automatic "
                    "continuations without a Goal decision; resume the Goal to "
                    "keep working."
                )
            if stalled is not None:
                self._block_unattended_locked(latest, stalled)
                return
        try:
            self._start_continuation_locked(
                latest,
                client_surface=client_surface,
                connection_id=connection_id,
                model=model,
                reasoning_effort=reasoning_effort,
            )
        except GoalContinuationRejected as exc:
            logger.info("Goal %s remains idle: %s", latest.id, exc)


    def _start_continuation_locked(
        self,
        goal: ThreadGoal,
        *,
        client_surface: ClientSurface,
        connection_id: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> GoalContinueResult:
        self._ensure_continuation_allowed(goal)
        active = self.turns.active_for_thread(goal.thread_id)
        if active is not None:
            return GoalContinueResult(
                goal=goal,
                disposition=GoalContinueDisposition.ALREADY_RUNNING,
                turn_id=active.id,
            )
        try:
            snapshot = self.turns.start(
                goal.thread_id,
                prompt=self._continuation_prompt(goal, consume_steer=True),
                connection_id=connection_id,
                model=model,
                reasoning_effort=reasoning_effort,
                client_surface=client_surface,
                input_source=TurnInputSource.GOAL_CONTINUATION,
                expected_goal_id=goal.id,
            )
        except TurnAlreadyRunningError as exc:
            actual_turn_id = exc.details.get("actualTurnId")
            if not isinstance(actual_turn_id, str) or not actual_turn_id:
                active = self.turns.active_for_thread(goal.thread_id)
                if active is None:
                    raise
                actual_turn_id = active.id
            return GoalContinueResult(
                goal=goal,
                disposition=GoalContinueDisposition.ALREADY_RUNNING,
                turn_id=actual_turn_id,
            )
        return GoalContinueResult(
            goal=goal,
            disposition=GoalContinueDisposition.STARTED,
            turn_id=snapshot.turn.id,
        )


    def _automatic_turn_work(self, goal: ThreadGoal, *, limit: int) -> list[list[Item]]:
        """The work of up to ``limit`` latest completed Turns the runtime
        started on its own, newest first.

        A Turn the user started, including a continuation they requested by
        creating, editing, resuming, or continuing the Goal, ends the run.
        """

        found: list[list[Item]] = []
        recent = self.turns.list_for_goal(goal.thread_id, goal.id)
        for turn in reversed(recent[-limit:]):
            if turn.status is not TurnStatus.COMPLETED:
                break
            items = self.turns.read(turn.id).items
            prompt = next(
                (item for item in items if item.kind is ItemKind.USER_MESSAGE),
                None,
            )
            if (
                prompt is None
                or goal_prompt(prompt.payload) is not GoalPrompt.AUTOMATIC
            ):
                break
            found.append(_goal_work(items))
        return found


    @staticmethod
    def _stalled_reason(automatic: list[list[Item]]) -> str | None:
        """Why the latest automatic Turns show the Goal is stuck, if they do."""

        latest = automatic[:GOAL_STALLED_TURN_LIMIT]
        if len(latest) < GOAL_STALLED_TURN_LIMIT:
            return None

        # Any step that succeeded may be progress: an edit through bash, a
        # search, a check. Only a Turn where nothing worked is stuck.
        def nothing_worked(work: list[Item]) -> bool:
            return all(
                item.status in {ItemStatus.FAILED, ItemStatus.DECLINED} for item in work
            )

        if not all(nothing_worked(work) for work in latest):
            return None
        if all(not work for work in latest):
            what = "did no work"
        else:
            what = "had no step that succeeded"
        return (
            f"Stopped: the last {GOAL_STALLED_TURN_LIMIT} automatic Turns {what}. "
            "Resume the Goal to keep working."
        )


    def _block_unattended_locked(self, goal: ThreadGoal, reason: str) -> None:
        try:
            updated = self.store.update(
                goal.thread_id,
                expected_goal_id=goal.id,
                # The same runtime stop as after a failed Turn.
                transform=lambda current: current.block_after_error(),
                reason=reason,
                source="runtime",
            )
        except ThreadGoalConflictError:
            logger.info("Goal %s changed before it could be stopped", goal.id)
            return
        self._notify(goal.thread_id, updated)
        write_handoff_snapshot(
            self._workspace(goal.thread_id),
            goal_id=updated.id,
            objective=updated.objective,
            status="blocked",
            reason=reason,
        )
        self._emit(
            goal.thread_id,
            "goal.blocked",
            {"goalId": updated.id, "reason": reason},
        )


    def _workspace(self, thread_id: str) -> Path | None:
        if self._workspace_resolver is None:
            return None
        try:
            raw = self._workspace_resolver(thread_id)
        except Exception:  # noqa: BLE001 - handoff is best effort
            logger.warning(
                "Could not resolve workspace for Goal thread %s", thread_id, exc_info=True
            )
            return None
        if not raw:
            return None
        return Path(raw)


    def _ensure_continuation_allowed(self, goal: ThreadGoal) -> None:
        terminal_turn_ids = tuple(
            turn.id
            for turn in self.turns.list_for_goal(goal.thread_id, goal.id)
            if turn.status.is_terminal
        )
        if terminal_turn_ids and not self.store.has_turn_settlements(
            goal.thread_id,
            goal_id=goal.id,
            turn_ids=terminal_turn_ids,
        ):
            raise GoalContinuationRejected(
                "Goal Turn settlement is incomplete; recover it before continuing"
            )
        for guard in tuple(self._continuation_guards):
            guard(goal)


    def _ensure_continuation_allowed_record(
        self,
        record: ThreadGoalRecord,
    ) -> None:
        """Revalidate a resume inside the canonical Goal mutation lock."""

        goal = record.goal
        if goal is None:
            raise GoalContinuationRejected("Goal no longer exists")
        terminal_turn_ids = tuple(
            turn.id
            for turn in self.turns.list_for_goal(goal.thread_id, goal.id)
            if turn.status.is_terminal
        )
        if any(
            turn_id not in record.turn_settlement_ids for turn_id in terminal_turn_ids
        ):
            raise GoalContinuationRejected(
                "Goal Turn settlement is incomplete; recover it before continuing"
            )
        for guard in tuple(self._continuation_guards):
            guard(goal)


    def _continuation_prompt(
        self,
        goal: ThreadGoal,
        *,
        consume_steer: bool = False,
    ) -> str:
        prompt = self._continuation_template.replace(
            "{{OBJECTIVE}}",
            goal.objective,
        )
        base = f"{prompt}\n\n{_checklist_section(goal)}\n\n{self._quality_bar}"
        workspace = self._workspace(goal.thread_id)
        section = handoff_prompt_section(
            workspace,
            consume_steer_note=consume_steer,
        )
        return f"{base}\n\n{section}" if section else base


    def _turn_tokens(self, turn_id: str) -> int:
        for item in reversed(self.turns.read(turn_id).items):
            if item.kind is not ItemKind.COMPLETION:
                continue
            usage = item.payload.get("usage")
            if not isinstance(usage, dict):
                return 0
            total = usage.get("total_tokens")
            # A total of 0 means the provider left it out, not a free Turn.
            if isinstance(total, int) and not isinstance(total, bool) and total > 0:
                return total
            return sum(
                value
                for key, value in usage.items()
                if key in {"prompt_tokens", "completion_tokens"}
                and isinstance(value, int)
                and not isinstance(value, bool)
                and value > 0
            )
        return 0


    @staticmethod
    def _turn_elapsed_seconds(turn: Turn) -> int:
        if turn.started_at is None or turn.completed_at is None:
            return 0
        return max(0, int((turn.completed_at - turn.started_at).total_seconds()))


    @staticmethod
    def _settled_goal(
        goal: ThreadGoal,
        *,
        turn: Turn,
        tokens: int,
        elapsed_seconds: int,
    ) -> ThreadGoal:
        updated = goal.add_usage(tokens=tokens, elapsed_seconds=elapsed_seconds)
        if turn.status is TurnStatus.FAILED:
            updated = updated.block_after_error()
        return updated


    def _notify(self, thread_id: str, goal: ThreadGoal | None) -> None:
        if self._update_sink is None:
            return
        try:
            self._update_sink(thread_id, goal)
        except Exception:  # noqa: BLE001 - canonical ledger already committed
            logger.exception("failed to publish Goal update for %s", thread_id)


    def _emit(
        self,
        thread_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        if self._lifecycle_sink is None:
            return
        try:
            self._lifecycle_sink(thread_id, event_type, payload)
        except Exception:  # noqa: BLE001 - canonical ledger already committed
            logger.exception(
                "failed to publish Goal lifecycle event %s for %s",
                event_type,
                thread_id,
            )


    def _lock(self, thread_id: str) -> threading.RLock:
        with self._locks_guard:
            return self._locks.setdefault(thread_id, threading.RLock())


    def _caller_owned_goal(
        self,
        thread_id: str,
        *,
        goal_id: str,
        objective: str,
        token_budget: int | None,
        skill_ids: tuple[str, ...],
    ) -> ThreadGoal:
        try:
            return ThreadGoal(
                id=goal_id,
                thread_id=thread_id,
                objective=self._objective(objective),
                token_budget=token_budget,
                skill_ids=self._skills(skill_ids),
            )
        except ValueError as exc:
            raise InvalidArgumentError(str(exc)) from exc


    @staticmethod
    def _objective(value: str) -> str:
        clean = value.strip()
        if not clean:
            raise InvalidArgumentError("Goal objective must not be empty")
        if len(clean) > GOAL_OBJECTIVE_INPUT_MAX_CHARS:
            raise InvalidArgumentError(
                "Goal objective may contain at most "
                f"{GOAL_OBJECTIVE_INPUT_MAX_CHARS} characters"
            )
        return clean


    @staticmethod
    def _skills(values: tuple[str, ...]) -> tuple[str, ...]:
        try:
            clean = tuple(SkillSelection(skill_id=value).skill_id for value in values)
        except (TypeError, ValueError) as exc:
            raise InvalidArgumentError(str(exc)) from exc
        if len(clean) > MAX_SELECTED_SKILLS:
            raise InvalidArgumentError(
                f"a Goal may select at most {MAX_SELECTED_SKILLS} Skills"
            )
        if len(set(clean)) != len(clean):
            raise InvalidArgumentError("Goal Skill IDs must be unique")
        return clean


    @staticmethod
    def _reason(value: str | None, *, fallback: str) -> str:
        clean = value.strip() if value is not None else ""
        clean = clean or fallback
        if len(clean) > GOAL_OUTCOME_REASON_MAX_CHARS:
            raise InvalidArgumentError(
                "Goal update reason may contain at most "
                f"{GOAL_OUTCOME_REASON_MAX_CHARS} characters"
            )
        return clean


    @staticmethod
    def _runtime_failure_reason(turn: Turn) -> str:
        clean = (turn.error_message or "").strip()
        return (clean or "Goal Turn failed.")[:GOAL_OUTCOME_REASON_MAX_CHARS]


    @staticmethod
    def _goal_update_message_id(goal: ThreadGoal) -> str:
        stamp = int(goal.updated_at.timestamp() * 1_000_000)
        return f"goal-update:{goal.id}:{stamp}"
