"""Durable turn orchestration over the shared AgentSession kernel."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from core.agent_runtime.goal_runtime import (
    GoalRuntimeHandler,
)
from core.application.agent_adapter import (
    AgentSessionFactory,
    DefaultAgentSessionFactory,
)
from core.application.approval_service import ApprovalService
from core.application.errors import (
    ConflictError,
    InvalidArgumentError,
    ThreadNotFoundError,
    WorkspaceOutOfScopeError,
)
from core.application.event_service import EventBroker
from core.application.execution_coordinator import (
    ExecutionCoordinator,
)
from core.application.execution_registry import (
    ExecutionRegistry,
)
from core.application.execution_security_policy import ExecutionSecurityPolicy
from core.application.goal_turn_port import (
    GoalContextProvider,
    GoalSubmissionScope,
)
from core.application.llm_configuration_service import LLMConfigurationService
from core.application.project_service import ProjectService
from core.application.session_runtime import SessionRuntimeRegistry
from core.application.turn_input_service import (
    TurnInputService,
)
from core.application.live_items import LiveItems
from core.application.turn_context import TurnContextMixin
from core.application.turn_queries import TurnQueryMixin
from core.application.turn_queries import TurnSnapshot  # noqa: F401 - re-exported for callers
from core.application.turn_execution import TurnExecutionMixin
from core.application.turn_lifecycle import TurnLifecycleMixin
from core.application.turn_submission import TurnSubmissionMixin
from core.domain.event import DomainEvent
from core.domain.thread import Thread
from core.domain.turn import TurnStatus
from core.events import Event
from core.harness.hooks.trust import ProjectHookApproval
from core.persistence.database import Database
from core.persistence.thread_repository import ThreadRepository
from core.sessions import SessionStore
from core.skills.host import SkillWorkspaceRegistry

from core.application.turn_types import (
    TurnSettledListener,
    TurnAdmissionGuard,
)

from core.application.turn_types import (  # noqa: F401 - re-exported for callers
    MAX_TURN_IMAGES,
    ParticipantResultT,
    TurnAdmissionContext,
    TurnTransactionContext,
    TurnTransactionContribution,
    TurnTransactionParticipant,
    TurnSubmissionResult,
    _TurnSubmission,
    _checkpoints_enabled,
    _execution_class_for,
    _retry_origin,
)


class TurnService(
    TurnSubmissionMixin,
    TurnContextMixin,
    TurnExecutionMixin,
    TurnLifecycleMixin,
    TurnQueryMixin,
):
    """One active turn per thread, executed on a bounded shared runtime."""

    def __init__(
        self,
        database: Database,
        broker: EventBroker,
        approvals: ApprovalService,
        registry: ExecutionRegistry,
        *,
        session_factory: AgentSessionFactory | None = None,
        session_store: SessionStore,
        holder_label: str | None = None,
        llm_configuration: LLMConfigurationService | None = None,
        execution_security_policy: ExecutionSecurityPolicy | None = None,
        skill_hosts: SkillWorkspaceRegistry | None = None,
    ) -> None:
        self.database = database
        self.broker = broker
        # Text of items still streaming in this process's Turns.
        self.live_items = LiveItems()
        self.approvals = approvals
        self.registry = registry
        self.session_factory = session_factory or DefaultAgentSessionFactory()
        self.session_store = session_store
        self.llm_configuration = llm_configuration or LLMConfigurationService()
        self.execution_security_policy = (
            execution_security_policy or ExecutionSecurityPolicy()
        )
        # One string shared with the registry, so "is that holder me?" is
        # exact equality rather than pid parsing.
        self.holder_label = holder_label or (
            f"another DeepCode process (pid {os.getpid()})"
        )
        self.session_runtimes = SessionRuntimeRegistry(
            session_store,
            self.session_factory,
            skill_hosts=skill_hosts,
            holder_label=self.holder_label,
        )
        self.turn_inputs = TurnInputService(
            database,
            self.session_runtimes,
            self._publish,
        )
        self._observer_lock = threading.Lock()
        self._event_observers: dict[str, Callable[[Event], None]] = {}
        self._thread_event_observers: dict[
            str,
            tuple[str, Callable[[Event], None]],
        ] = {}
        self._settled_listener_lock = threading.Lock()
        self._settled_listeners: list[TurnSettledListener] = []
        self._admission_guard_lock = threading.Lock()
        self._admission_guards: list[TurnAdmissionGuard] = []
        self._terminal_condition = threading.Condition()
        self._goal_context_provider: GoalContextProvider | None = None
        self._goal_submission_scope: GoalSubmissionScope | None = None
        self._execution_coordinator: ExecutionCoordinator | None = None

    def configure_execution_coordinator(
        self,
        coordinator: ExecutionCoordinator,
    ) -> None:
        """Route future product Turns through one durable admission worker."""

        if self._execution_coordinator is not None:
            raise RuntimeError("execution coordinator is already configured")
        if coordinator.database.path != self.database.path:
            raise ValueError("execution coordinator must share the Turn database")
        self._execution_coordinator = coordinator

    def configure_goal_runtime(
        self,
        handler: GoalRuntimeHandler,
        *,
        context_provider: GoalContextProvider | None = None,
        submission_scope: GoalSubmissionScope | None = None,
    ) -> None:
        self.session_runtimes.configure_goal_handler(handler)
        self._goal_context_provider = context_provider
        self._goal_submission_scope = submission_scope

    def add_settled_listener(self, listener: TurnSettledListener) -> None:
        """Observe fully persisted terminal Turns.

        Listeners run after queued user work has been scheduled and must return
        quickly. Extensions use this seam only after the Turn transaction has
        committed.
        """

        with self._settled_listener_lock:
            if listener not in self._settled_listeners:
                self._settled_listeners.append(listener)

    def add_admission_guard(self, guard: TurnAdmissionGuard) -> None:
        """Register an owner-neutral guard for future Turn submissions."""

        with self._admission_guard_lock:
            if guard not in self._admission_guards:
                self._admission_guards.append(guard)

    def remove_admission_guard(self, guard: TurnAdmissionGuard) -> None:
        with self._admission_guard_lock:
            if guard in self._admission_guards:
                self._admission_guards.remove(guard)

    def subscribe_thread_events(
        self,
        thread_id: str,
        observer: Callable[[Event], None],
    ) -> str:
        """Observe every live SQ/EQ event for future Turns in one Thread.

        Frontends use this Session-scoped subscription for ordinary, queued,
        Goal, retry, and automatic continuation Turns alike. Persistence and
        execution remain independent of the best-effort observer.
        """

        with self.database.read() as connection:
            if ThreadRepository(connection).get(thread_id) is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
        token = uuid4().hex
        with self._observer_lock:
            self._thread_event_observers[token] = (thread_id, observer)
        return token

    def unsubscribe_thread_events(self, token: str) -> None:
        with self._observer_lock:
            self._thread_event_observers.pop(token, None)

    def remove_settled_listener(self, listener: TurnSettledListener) -> None:
        with self._settled_listener_lock:
            if listener in self._settled_listeners:
                self._settled_listeners.remove(listener)

    def _schedule(self, turn_id: str, *, propagate: bool = True) -> None:
        coordinator = self._execution_coordinator
        if coordinator is not None and coordinator.worker is not None:
            coordinator.offer()
            return
        try:
            self.registry.start(
                turn_id,
                lambda: self._execute(turn_id),
                on_cancelled_before_start=lambda: self._cancel_before_start(turn_id),
            )
        except Exception as exc:
            try:
                self._finish_unstarted(
                    turn_id,
                    status=TurnStatus.FAILED,
                    stop_reason="scheduler_error",
                    error_code="SCHEDULER_ERROR",
                    error_message=str(exc),
                )
            finally:
                self._remove_observer(turn_id)
            if propagate:
                raise

        # The live Agent has not seen this marker. Deliberately leave its
        # canonical count stale so the next acquire reloads authoritative
        # Session history before another Turn starts.

    def _project_hook_approval(self, thread_id: str) -> ProjectHookApproval:
        """Which project hooks this Turn's agent may run (read per Turn)."""
        with self.database.read() as connection:
            thread = ThreadRepository(connection).get(thread_id)
        if thread is None:
            raise ConflictError("turn thread is missing")
        return ProjectService(self.database).hook_approval(thread.project_id)

    @staticmethod
    def _validate_workspace(thread: Thread, project_path: str) -> None:
        try:
            workspace = Path(thread.workspace_path).resolve(strict=True)
            project = Path(project_path).resolve(strict=True)
        except OSError as exc:
            raise InvalidArgumentError("workspace no longer exists") from exc
        if not workspace.is_dir():
            raise InvalidArgumentError("workspace path must be a directory")
        if thread.worktree_path is None:
            if not workspace.is_relative_to(project):
                raise WorkspaceOutOfScopeError(
                    f"workspace is outside project boundary: {workspace}"
                )
            return
        try:
            worktree = Path(thread.worktree_path).resolve(strict=True)
        except OSError as exc:
            raise InvalidArgumentError("worktree no longer exists") from exc
        if workspace != worktree or not (worktree / ".git").exists():
            raise WorkspaceOutOfScopeError("thread worktree ownership is invalid")

    def _publish(self, events: list[DomainEvent]) -> None:
        for event in events:
            self.broker.publish(event)

    def rewind_to_checkpoint(self, thread_id: str, snapshot_id: str) -> dict[str, Any]:
        """Restore code *and* conversation to the state before one Turn.

        The checkpoint id is the Turn id. A safety copy of the files the Turn
        captured is taken first, so a rewind is itself undoable. If the
        transcript half fails after the code half succeeded, the result says
        ``partial: true`` instead of pretending both landed.
        """
        if self.active_for_thread(thread_id) is not None:
            raise ConflictError("cannot rewind while a Turn is active")
        with self.database.read() as connection:
            thread = ThreadRepository(connection).get(thread_id)
            if thread is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            row = connection.execute(
                "SELECT id FROM items WHERE thread_id = ? AND turn_id = ? "
                "AND kind = 'user_message' ORDER BY ordinal LIMIT 1",
                (thread_id, snapshot_id),
            ).fetchone()
        if not snapshot_id.startswith("turn_"):
            # Legacy whole-tree git revisions have no transcript cursor.
            self.restore_checkpoint(thread_id, snapshot_id)
            return {
                "restored": -1,
                "removedTurns": 0,
                "keptMessages": 0,
                "partial": False,
            }

        from core.harness import checkpoints

        safety_id = f"rewind_safety_{int(time.time())}_{uuid4().hex[:8]}"
        capture = checkpoints.capture_for(thread_id, safety_id)
        for path in checkpoints.manifest_paths(thread_id, snapshot_id):
            capture(path)
        restored = checkpoints.restore(thread_id, snapshot_id)
        if row is None:
            return {
                "restored": restored,
                "removedTurns": 0,
                "keptMessages": 0,
                "partial": True,
                "error": "the Turn has no user message to rewind the transcript to",
                "safetySnapshot": safety_id,
            }
        try:
            truncated = self.truncate_context(thread_id, str(row[0]))
        except Exception as exc:  # noqa: BLE001 - report a partial rewind
            return {
                "restored": restored,
                "removedTurns": 0,
                "keptMessages": 0,
                "partial": True,
                "error": f"{type(exc).__name__}: {exc}",
                "safetySnapshot": safety_id,
            }
        return {
            "restored": restored,
            **truncated,
            "partial": False,
            "safetySnapshot": safety_id,
        }
