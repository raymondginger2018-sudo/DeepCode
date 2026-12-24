"""Turn claim, interruption, and recovery mixin for TurnService."""

from __future__ import annotations

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace

from core.application.errors import (
    ConflictError,
    ExpectedTurnMismatchError,
    ThreadNotFoundError,
    TurnInterruptTimeoutError,
    TurnNotFoundError,
)
from core.application.execution_coordinator import (
    ExecutionCoordinator,
    ExecutionDispatch,
    OrphanedExecution,
)
from core.application.turn_usage import (
    TURN_USAGE_EVENT_TYPE,
    aggregate_recorded_usage,
)
from core.application.views import (
    approval_view,
    item_view,
    thread_view,
    turn_view,
)
from core.domain.approval import ApprovalStatus
from core.domain.common import utc_now
from core.domain.event import DomainEvent
from core.domain.item import Item, ItemKind, ItemStatus
from core.domain.message_provenance import (
    ClientSurface,
    TurnInputSource,
)
from core.domain.runtime_coordination import ResourceClaim
from core.domain.thread import ThreadStatus
from core.domain.turn import Turn, TurnExecutor, TurnStatus
from core.persistence.event_repository import EventRepository
from core.persistence.execution_repository import (
    ApprovalRepository,
    ItemRepository,
    TurnRepository,
    TurnWriteConflictError,
)
from core.persistence.thread_repository import ThreadRepository

from core.application.turn_types import (
    _DURABLE_STATE_POLL_INTERVAL,
)


class TurnLifecycleMixin:
    def start_claimed_execution(self, dispatch: ExecutionDispatch) -> None:
        """Hand one fenced admission to the existing Agent execution runtime."""

        coordinator = self._require_execution_coordinator()
        if dispatch.executor is not TurnExecutor.AGENT:
            raise TurnWriteConflictError(
                f"Agent handler received {dispatch.executor.value} Turn "
                f"{dispatch.turn_id}"
            )
        if dispatch.claim.worker_id != coordinator.worker_id:
            raise TurnWriteConflictError(
                f"Turn claim belongs to another worker: {dispatch.turn_id}"
            )
        turn = self.read(dispatch.turn_id).turn
        self.session_runtimes.prepare_inputs(
            turn.thread_id,
            turn_id=turn.id,
        )
        try:
            self.registry.start(
                dispatch.turn_id,
                lambda: self._execute(dispatch.turn_id, claim=dispatch.claim),
                on_cancelled_before_start=lambda: self._cancel_before_start(
                    dispatch.turn_id,
                    claim=dispatch.claim,
                ),
            )
        except BaseException:
            self.session_runtimes.release(
                turn.thread_id,
                turn_id=turn.id,
            )
            raise

    def fail_claimed_start(
        self,
        dispatch: ExecutionDispatch,
        error: Exception,
    ) -> None:
        """Settle registry admission failure without exposing the Turn to retry."""

        thread_id: str | None = None
        try:
            thread_id = self.read(dispatch.turn_id).turn.thread_id
            self._finish_now_or_later(
                dispatch.turn_id,
                status=TurnStatus.FAILED,
                stop_reason="scheduler_error",
                error_code="SCHEDULER_ERROR",
                error_message=str(error),
                claim=dispatch.claim,
                ensure_completion=True,
            )
        finally:
            if thread_id is not None:
                self.session_runtimes.release(
                    thread_id,
                    turn_id=dispatch.turn_id,
                )
            self._remove_observer(dispatch.turn_id)

    def cancel_claimed_execution(self, claim: ResourceClaim) -> None:
        """Deliver a durable cancel request only to the claim-owning runtime."""

        coordinator = self._require_execution_coordinator()
        if claim.worker_id != coordinator.worker_id or claim.turn_id is None:
            raise TurnWriteConflictError("cancellation claim belongs to another worker")
        if self.registry.interrupt(claim.turn_id):
            return
        turn = self.read(claim.turn_id).turn
        if turn.status.is_terminal:
            return
        if turn.status is TurnStatus.QUEUED:
            try:
                self._finish_now_or_later(
                    claim.turn_id,
                    status=TurnStatus.INTERRUPTED,
                    stop_reason="interrupted",
                    claim=claim,
                    ensure_completion=True,
                )
            finally:
                self._remove_observer(claim.turn_id)
            return
        raise ConflictError(
            "claim-owning runtime could not interrupt an executing Turn",
            details={
                "turnId": claim.turn_id,
                "status": turn.status.value,
            },
        )

    def recover_orphaned_execution(self, orphan: OrphanedExecution) -> None:
        """Interrupt dead-worker execution while its OS-death proof is held."""

        if orphan.status not in {
            TurnStatus.RUNNING.value,
            TurnStatus.WAITING_APPROVAL.value,
        }:
            raise ValueError(f"cannot recover orphan status: {orphan.status}")
        # A later attempt no longer holds the proof, and needs none: a worker
        # proven dead stays dead.
        self._finish_now_or_later(
            orphan.turn_id,
            status=TurnStatus.INTERRUPTED,
            stop_reason="worker_crashed",
            claim=orphan.claim,
            ensure_completion=True,
            recover_active=True,
            terminal_event_type="turn.recovered",
        )

    def _refuse_if_running_elsewhere(self, thread_id: str) -> None:
        """Fail a submission fast when another PROCESS is executing here.

        The authoritative gate is the run lease taken around execution
        (`SessionRuntimeRegistry.acquire`), but by then the Turn is already
        created and marked running, so a refusal there surfaces as a failed
        Turn. Checking at submission turns the common case into a clean
        refusal before anything exists. Our own process holding the lease is
        not a refusal: that is an active local Turn, and queueing behind it
        is exactly what submission is for.
        """
        holder = self.session_store.run_holder(thread_id)
        if holder is None or holder == self.holder_label:
            return
        raise ConflictError(
            f"session is being run by {holder or 'another process'}: {thread_id}",
            user_message=(
                "This Session is currently running a turn in "
                f"{holder or 'another DeepCode process'}. Wait for it to "
                "finish there, or continue in that window."
            ),
        )

    def _submitting_worker_id(self) -> str | None:
        coordinator = self._execution_coordinator
        worker = coordinator.worker if coordinator is not None else None
        return worker.id if worker is not None else None

    def _require_execution_coordinator(self) -> ExecutionCoordinator:
        coordinator = self._execution_coordinator
        if coordinator is None:
            raise RuntimeError("execution coordinator is not configured")
        return coordinator

    def interrupt(
        self,
        thread_id: str,
        turn_id: str,
        *,
        timeout: float = 5.0,
    ) -> tuple[bool, Turn]:
        """Interrupt exactly one Turn and wait for its durable terminal state."""

        active = self.active_for_thread(thread_id)
        snapshot = self.read(turn_id)
        if snapshot.turn.thread_id != thread_id:
            raise ExpectedTurnMismatchError(
                turn_id,
                active.id if active is not None else None,
            )
        if snapshot.turn.status.is_terminal:
            return False, snapshot.turn
        if (
            snapshot.turn.status is TurnStatus.QUEUED
            and snapshot.turn.execution_owner_id is None
        ):
            try:
                interrupted = self._finish_unstarted(
                    turn_id,
                    status=TurnStatus.INTERRUPTED,
                    stop_reason="interrupted",
                    mark_cancel_requested=True,
                )
            except TurnWriteConflictError:
                # A coordinator claimed the Turn after the initial read.
                pass
            else:
                self.registry.interrupt(turn_id)
                self._remove_observer(turn_id)
                return True, interrupted
        requested = self._request_cancellation(turn_id)
        if requested.status.is_terminal:
            return False, requested
        accepted = self.registry.interrupt(turn_id)
        if not accepted and requested.execution_owner_id is not None:
            # The durable request is polled only by the claim-owning process.
            accepted = True
        if not accepted:
            return False, self.read(turn_id).turn
        deadline = time.monotonic() + timeout
        with self._terminal_condition:
            while True:
                current = self.read(turn_id).turn
                if current.status.is_terminal:
                    return True, current
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TurnInterruptTimeoutError(
                        f"Turn did not stop within {timeout:g} seconds",
                        details={"threadId": thread_id, "turnId": turn_id},
                    )
                self._terminal_condition.wait(
                    min(remaining, _DURABLE_STATE_POLL_INTERVAL)
                )

    def _request_cancellation(self, turn_id: str) -> Turn:
        events: tuple[DomainEvent, ...] = ()
        with self.database.transaction() as connection:
            turns = TurnRepository(connection)
            current = turns.get(turn_id)
            if current is None:
                raise TurnNotFoundError(f"turn not found: {turn_id}")
            if current.status.is_terminal or current.cancel_requested_at is not None:
                return current
            requested = replace(current, cancel_requested_at=utc_now())
            turns.update(requested)
            event = EventRepository(connection).append(
                thread_id=current.thread_id,
                turn_id=turn_id,
                type="turn.cancel_requested",
                payload={"turnId": turn_id},
            )
            events = (event,)
        self._publish(events)
        return requested

    def _cancel_before_start(
        self,
        turn_id: str,
        *,
        claim: ResourceClaim | None = None,
    ) -> None:
        thread_id: str | None = None
        try:
            thread_id = self.read(turn_id).turn.thread_id
            self._finish_now_or_later(
                turn_id,
                status=TurnStatus.INTERRUPTED,
                stop_reason="interrupted",
                claim=claim,
                ensure_completion=True,
            )
        finally:
            if thread_id is not None:
                self.session_runtimes.release(
                    thread_id,
                    turn_id=turn_id,
                )
            self._remove_observer(turn_id)

    def _record_interruption_marker(self, turn: Turn) -> None:
        """Persist one model-visible abort fact before terminal Turn events."""

        session = self.session_store.get_session(turn.thread_id)
        if session is None:
            raise ThreadNotFoundError(
                f"canonical session disappeared: {turn.thread_id}"
            )
        if any(
            message.metadata.get("source") == TurnInputSource.TURN_INTERRUPT.value
            and message.metadata.get("turnId") == turn.id
            for message in session.messages
        ):
            return
        stored = self.session_store.append_message(
            turn.thread_id,
            "user",
            "[The previous Turn was interrupted before it completed.]",
            metadata={
                "schemaVersion": 3,
                "client": ClientSurface.INTERNAL.value,
                "turnId": turn.id,
                "source": TurnInputSource.TURN_INTERRUPT.value,
                "modelVisible": True,
            },
        )
        if stored is None:
            raise ThreadNotFoundError(
                f"canonical session disappeared: {turn.thread_id}"
            )

    def _finish_unstarted(
        self,
        turn_id: str,
        *,
        status: TurnStatus,
        stop_reason: str,
        error_code: str | None = None,
        error_message: str | None = None,
        claim: ResourceClaim | None = None,
        mark_cancel_requested: bool = False,
    ) -> Turn:
        return self._finish(
            turn_id,
            status=status,
            stop_reason=stop_reason,
            error_code=error_code,
            error_message=error_message,
            claim=claim,
            ensure_completion=True,
            mark_cancel_requested=mark_cancel_requested,
        )

    def interrupt_unclaimed_queued_for_worker(self, worker_id: str) -> int:
        """Settle this closing worker's queued, never-started Turns."""

        with self.database.read() as connection:
            turn_ids = [
                str(row["id"])
                for row in connection.execute(
                    "SELECT id FROM turns "
                    "WHERE status = 'queued' "
                    "AND executor = ? "
                    "AND execution_owner_id IS NULL "
                    "AND home_worker_id = ? "
                    "ORDER BY enqueued_at, thread_id, ordinal, id",
                    (TurnExecutor.AGENT.value, worker_id),
                ).fetchall()
            ]
        for turn_id in turn_ids:
            self._finish_unstarted(
                turn_id,
                status=TurnStatus.INTERRUPTED,
                stop_reason="application_closed",
            )
        return len(turn_ids)

    def discard_session_runtime(self, session_id: str) -> None:
        """Release an idle Agent runtime whose canonical Session was deleted."""

        if session_id not in self.session_runtimes.live_session_ids:
            return
        self.registry.run_maintenance(lambda: self.session_runtimes.discard(session_id))

    def recover_incomplete(
        self,
        *,
        resume_queued: Callable[[Turn], bool] | None = None,
    ) -> int:
        """Interrupt lost live work and resume explicitly safe queued Turns.

        Ordinary user-queued Turns remain resumable by default. Product-level
        extensions may reject a queued Turn when replaying it after a process
        crash could repeat unknown mutations.
        """

        events: list[DomainEvent] = []
        schedule_ids: list[str] = []
        recovered_turns: list[Turn] = []
        should_resume = resume_queued or (lambda _turn: True)
        with self.database.transaction() as connection:
            turns = TurnRepository(connection)
            items = ItemRepository(connection)
            approvals = ApprovalRepository(connection)
            threads = ThreadRepository(connection)
            event_repo = EventRepository(connection)
            active_turns = [
                turn
                for turn in turns.list_active()
                if turn.executor is TurnExecutor.AGENT
                and turn.execution_owner_id is None
            ]
            affected_threads = {turn.thread_id for turn in active_turns}
            for turn in active_turns:
                if turn.status is TurnStatus.QUEUED and should_resume(turn):
                    continue
                now = utc_now()
                events.extend(self.turn_inputs.settle_pending(connection, turn.id))
                for approval in approvals.pending_for_turn(turn.id):
                    cancelled = replace(
                        approval,
                        status=ApprovalStatus.CANCELLED,
                        decision={
                            "status": ApprovalStatus.CANCELLED.value,
                            "reason": "application_restarted",
                        },
                        resolved_at=now,
                    )
                    approvals.update(cancelled)
                    events.append(
                        event_repo.append(
                            thread_id=turn.thread_id,
                            turn_id=turn.id,
                            item_id=approval.item_id,
                            type="approval.resolved",
                            payload={"approval": approval_view(cancelled)},
                        )
                    )
                for item in items.list_active_for_turn(turn.id):
                    settled = replace(
                        item,
                        status=ItemStatus.DECLINED
                        if item.kind is ItemKind.APPROVAL_REQUEST
                        else ItemStatus.FAILED,
                        payload={**item.payload, "recoveredAfterRestart": True},
                        updated_at=now,
                    )
                    items.update(settled)
                    events.append(
                        event_repo.append(
                            thread_id=turn.thread_id,
                            turn_id=turn.id,
                            item_id=settled.id,
                            type="item.updated",
                            payload={"item": item_view(settled)},
                        )
                    )
                recorded_usage = aggregate_recorded_usage(
                    event_repo.list_for_turn(
                        turn.thread_id,
                        turn.id,
                        event_type=TURN_USAGE_EVENT_TYPE,
                    )
                )
                completion = Item(
                    thread_id=turn.thread_id,
                    turn_id=turn.id,
                    ordinal=items.next_ordinal(turn.id),
                    kind=ItemKind.COMPLETION,
                    status=ItemStatus.FAILED,
                    summary="Turn interrupted after application restart",
                    payload={
                        "stopReason": "application_restarted",
                        **({"usage": recorded_usage} if recorded_usage else {}),
                    },
                    created_at=now,
                    updated_at=now,
                )
                items.add(completion)
                events.append(
                    event_repo.append(
                        thread_id=turn.thread_id,
                        turn_id=turn.id,
                        item_id=completion.id,
                        type="item.created",
                        payload={"item": item_view(completion)},
                    )
                )
                interrupted = replace(
                    turn,
                    status=TurnStatus.INTERRUPTED,
                    stop_reason="application_restarted",
                    home_worker_id=None,
                    completed_at=now,
                )
                turns.update(interrupted)
                recovered_turns.append(interrupted)
                events.append(
                    event_repo.append(
                        thread_id=turn.thread_id,
                        turn_id=turn.id,
                        type="turn.recovered",
                        payload={"turn": turn_view(interrupted)},
                    )
                )
            for thread_id in sorted(affected_threads):
                thread = threads.get(thread_id)
                if thread is None or thread.status is ThreadStatus.ARCHIVED:
                    continue
                next_queued = turns.next_queued_for_thread(thread_id)
                now = utc_now()
                settled_thread = replace(
                    thread,
                    status=(
                        ThreadStatus.RUNNING
                        if next_queued is not None
                        else ThreadStatus.IDLE
                    ),
                    updated_at=now,
                )
                threads.update(settled_thread)
                events.append(
                    event_repo.append(
                        thread_id=thread_id,
                        type="thread.status_changed",
                        payload={"thread": thread_view(settled_thread)},
                    )
                )
                if next_queued is not None:
                    schedule_ids.append(next_queued.id)
        self._publish(events)
        for turn_id in schedule_ids:
            self._schedule(turn_id, propagate=False)
        for turn in recovered_turns:
            self._notify_settled(turn)
        return len(active_turns)
