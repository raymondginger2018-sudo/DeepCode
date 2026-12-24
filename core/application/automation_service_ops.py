"""Durable scheduling over canonical Goal and Turn lifecycles.

Automation is an application extension, not a second agent runtime. A
definition owns immutable instructions, each trigger owns one idempotent
occurrence, and each accepted run owns one real Thread Goal. Turns remain the
only execution unit; a Run settles from its Goal rather than from its first
Turn.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from core.application.automation_scheduler import AutomationSchedulerPort
from core.application.automation_permission_policy import (
    AutomationPermissionPolicy,
    WorkspaceAutomationPermissionPolicy,
)
from core.application.automation_schedule_policy import (
    AutomationOverlapDecision,
    AutomationSchedulePolicy,
    DefaultAutomationSchedulePolicy,
)
from core.application.automation_helpers import (
    _clean_name,
    _clean_prompt,
    _manual_occurrence_key,
    _not_before,
    _run_from_turn,
    _scheduled_occurrence_key,
    _validated_activation_status,
    _validated_interval,
    _validate_page,
)
from core.application.errors import (
    AutomationBootstrapPendingError,
    AutomationNotFoundError,
    ConflictError,
    InvalidArgumentError,
    ProjectNotFoundError,
    ProjectNotTrustedError,
    ThreadNotFoundError,
    TurnAlreadyRunningError,
    TurnNotFoundError,
)
from core.application.event_service import EventBroker
from core.application.goal_extension import (
    GoalContinuationRejected,
    GoalExtension,
    GoalIdentityRetiredError,
)
from core.application.project_service import ProjectService
from core.application.thread_service import ThreadService
from core.application.turn_service import (
    TurnAdmissionContext,
    TurnService,
    TurnTransactionContext,
    TurnTransactionContribution,
)
from core.application.views import automation_run_view, automation_view, thread_view
from core.domain.automation import (
    Automation,
    AutomationActivationStatus,
    AutomationOccurrence,
    AutomationRevision,
    AutomationRun,
    AutomationRunStatus,
    AutomationScheduleKind,
    AutomationStatus,
    AutomationTrigger,
)
from core.domain.common import new_id, utc_now
from core.domain.message_provenance import ClientSurface, TurnInputSource
from core.domain.project import TrustState
from core.domain.runtime_coordination import ExecutionClass
from core.domain.thread import Thread, ThreadMode
from core.domain.thread_goal import ThreadGoal, ThreadGoalStatus
from core.domain.turn import Turn, TurnStatus
from core.events import Event
from core.persistence.automation_repository import (
    AutomationOccurrenceRepository,
    AutomationRepository,
    AutomationRevisionRepository,
    AutomationRunRepository,
)
from core.persistence.database import Database
from core.persistence.event_repository import EventRepository
from core.persistence.execution_repository import TurnRepository
from core.persistence.project_repository import ProjectRepository
from core.persistence.thread_repository import ThreadRepository
import sys as _sys


class AutomationServiceOps:
    def _reconcile_run(self, run: AutomationRun) -> AutomationRun:
        with self.database.read() as connection:
            latest = AutomationRunRepository(connection).get(run.id)
        if latest is None:
            raise AutomationNotFoundError(f"automation run not found: {run.id}")
        if latest.status.is_terminal:
            return latest
        # Between two Goal Turns, a Run must not read as blocked by an idle Goal.
        with self.goals.settlement_scope(latest.thread_id):
            desired = self._desired_run_state(latest)
        # Reconciliation may inspect a stable non-terminal state repeatedly.
        # ``updated_at`` is an observation timestamp, not a state transition;
        # do not turn it into a write/event heartbeat when every durable
        # lifecycle field is unchanged.
        if replace(desired, updated_at=latest.updated_at) == latest:
            return latest
        return self._persist_run_state(latest, desired)


    def _desired_run_state(self, run: AutomationRun) -> AutomationRun:
        if run.goal_id is None:
            now = _not_before(run.updated_at)
            if run.turn_id is None:
                return replace(
                    run,
                    status=AutomationRunStatus.FAILED,
                    detail="Legacy Automation submission was interrupted",
                    updated_at=now,
                    completed_at=now,
                )
            try:
                turn = self.turns.read(run.turn_id).turn
            except TurnNotFoundError:
                return replace(
                    run,
                    status=AutomationRunStatus.FAILED,
                    detail="Automation Turn record is missing",
                    updated_at=now,
                    completed_at=now,
                )
            return _run_from_turn(run, turn)

        self.goals.reconcile_turn_settlements(
            run.thread_id,
            expected_goal_id=run.goal_id,
            continue_from_latest_completion=True,
        )
        active = self.turns.active_for_thread(run.thread_id)
        # Read the clock only after looking for the active Turn: it may settle
        # while this runs, and a Run closed without it must not end before it.
        now = _not_before(run.updated_at)
        if active is not None and active.goal_id == run.goal_id:
            if run.turn_id is None:
                return replace(
                    run,
                    status=AutomationRunStatus.BLOCKED,
                    detail=(
                        f"Unowned Turn {active.id} is active before the "
                        "Automation initial Turn was committed"
                    ),
                    updated_at=now,
                    completed_at=None,
                )
            # Clearing or replacing a Goal must not release the Run's
            # one-open-run guard while its attributed Turn is still executing.
            return _run_from_turn(run, active, terminal_from_turn=False)

        # The outcome is read with the Goal, not later: the Goal may change
        # while the Run is judged, and its reason must be the judged state's.
        goal, outcome = self.goals.read_with_outcome(run.thread_id)
        if goal is None:
            if run.turn_id is None:
                return run
            return replace(
                run,
                status=AutomationRunStatus.INTERRUPTED,
                detail="Automation Goal was cleared",
                updated_at=now,
                completed_at=now,
            )
        if goal.id != run.goal_id:
            return replace(
                run,
                status=AutomationRunStatus.INTERRUPTED,
                detail=f"Automation Goal was replaced by {goal.id}",
                updated_at=now,
                completed_at=now,
            )

        if active is not None:
            return replace(
                run,
                status=AutomationRunStatus.BLOCKED,
                detail=f"Unrelated Turn {active.id} is active in the Goal Session",
                updated_at=now,
                completed_at=None,
            )

        goal_turns = self.turns.list_for_goal(run.thread_id, run.goal_id)
        terminal_turn_ids = tuple(
            turn.id for turn in goal_turns if turn.status.is_terminal
        )
        if terminal_turn_ids and not self.goals.are_turns_accounted(
            run.thread_id,
            goal_id=run.goal_id,
            turn_ids=terminal_turn_ids,
        ):
            return replace(
                run,
                status=AutomationRunStatus.WAITING,
                detail="Awaiting durable Goal settlement",
                updated_at=now,
                completed_at=None,
            )

        if run.turn_id is None:
            if goal_turns:
                return replace(
                    run,
                    status=AutomationRunStatus.INTERRUPTED,
                    detail=(
                        "Automation initial Turn was never committed; "
                        f"Goal contains unowned Turn {goal_turns[-1].id}"
                    ),
                    updated_at=now,
                    completed_at=now,
                )
            if goal.status is not ThreadGoalStatus.ACTIVE:
                return replace(
                    run,
                    status=AutomationRunStatus.BLOCKED,
                    detail=(
                        "Automation initial Turn was never committed; "
                        f"Goal is {goal.status.value.replace('_', ' ')}"
                    ),
                    updated_at=now,
                    completed_at=None,
                )
            return replace(
                run,
                status=AutomationRunStatus.QUEUED,
                detail="",
                updated_at=now,
                completed_at=None,
            )

        latest_goal_turn: Turn
        try:
            initial = self.turns.read(run.turn_id).turn
        except TurnNotFoundError:
            return replace(
                run,
                status=AutomationRunStatus.BLOCKED,
                detail="Automation initial Turn is missing",
                updated_at=now,
                completed_at=None,
            )
        else:
            latest_goal_turn = goal_turns[-1] if goal_turns else initial

        if goal.status is ThreadGoalStatus.COMPLETE:
            return replace(
                run,
                status=AutomationRunStatus.COMPLETED,
                detail=(outcome.reason if outcome is not None else "Goal completed")[
                    :2_000
                ],
                updated_at=now,
                completed_at=now,
            )
        if goal.status in {
            ThreadGoalStatus.BLOCKED,
            ThreadGoalStatus.BUDGET_LIMITED,
            ThreadGoalStatus.PAUSED,
        }:
            detail = (
                outcome.reason
                if outcome is not None
                else f"Goal is {goal.status.value.replace('_', ' ')}"
            )
            return replace(
                run,
                status=AutomationRunStatus.BLOCKED,
                detail=detail[:2_000],
                updated_at=now,
                completed_at=None,
            )

        if latest_goal_turn.status is TurnStatus.INTERRUPTED:
            return replace(
                run,
                status=AutomationRunStatus.BLOCKED,
                detail=(
                    latest_goal_turn.stop_reason
                    or "Automation Turn was interrupted; continue its Goal explicitly"
                ),
                updated_at=now,
                completed_at=None,
            )
        if latest_goal_turn.status is TurnStatus.FAILED:
            return replace(
                run,
                status=AutomationRunStatus.BLOCKED,
                detail=(
                    latest_goal_turn.error_message
                    or latest_goal_turn.stop_reason
                    or "Automation Turn failed; continue its Goal explicitly"
                )[:2_000],
                updated_at=now,
                completed_at=None,
            )
        return replace(
            run,
            status=AutomationRunStatus.BLOCKED,
            detail="Goal is active but idle; continue it from the Goal Session",
            updated_at=now,
            completed_at=None,
        )


    def _persist_run_state(
        self,
        previous: AutomationRun,
        desired: AutomationRun,
    ) -> AutomationRun:
        with self.database.transaction() as connection:
            runs = AutomationRunRepository(connection)
            current = runs.get(previous.id)
            if current is None:
                raise AutomationNotFoundError(
                    f"automation run not found: {previous.id}"
                )
            if current.status.is_terminal:
                return current
            if current.version != previous.version:
                return current
            if replace(desired, updated_at=current.updated_at) == current:
                return current
            if not runs.update(
                desired,
                expected_status=current.status,
                expected_updated_at=current.updated_at,
            ):
                return runs.get(previous.id) or current
            desired = replace(desired, version=current.version + 1)
            definition = AutomationRepository(connection).get(
                desired.automation_id,
                include_retired=True,
            )
            event = EventRepository(connection).append(
                thread_id=desired.thread_id,
                turn_id=desired.turn_id,
                type="automation.updated",
                payload={
                    **(
                        {"automation": automation_view(definition)}
                        if definition is not None
                        else {}
                    ),
                    "run": automation_run_view(desired),
                },
            )
        self.broker.publish(event)
        return desired


    def _transition_run(
        self,
        run: AutomationRun,
        *,
        status: AutomationRunStatus,
        detail: str,
        terminal: bool = False,
    ) -> AutomationRun:
        if terminal != status.is_terminal:
            raise ValueError("terminal flag must match Automation Run status")
        now = _not_before(run.updated_at)
        desired = replace(
            run,
            status=status,
            detail=detail[:2_000],
            updated_at=now,
            completed_at=now if terminal else None,
        )
        return self._persist_run_state(run, desired)


    def _observe_run(self, run_id: str, event: Event) -> None:
        if event.msg.type == "turn_started":
            self._mark_run_running(run_id)


    def _mark_run_running(self, run_id: str) -> None:
        with self.database.read() as connection:
            current = AutomationRunRepository(connection).get(run_id)
        if current is None or current.status.is_terminal:
            return
        now = _not_before(current.updated_at)
        desired = replace(
            current,
            status=AutomationRunStatus.RUNNING,
            detail="",
            started_at=current.started_at or max(current.created_at, now),
            updated_at=now,
            completed_at=None,
        )
        self._persist_run_state(current, desired)


    def _wake_scheduler(self) -> None:
        if self._scheduler is not None:
            self._scheduler.wake()


    def _read_definition(
        self,
        automation_id: str,
        *,
        include_retired: bool,
    ) -> Automation:
        with self.database.read() as connection:
            definition = AutomationRepository(connection).get(
                automation_id,
                include_retired=include_retired,
            )
        if definition is None:
            raise AutomationNotFoundError(f"automation not found: {automation_id}")
        return definition
