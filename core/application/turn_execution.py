"""Turn execution, interruption, and settlement mixin for TurnService."""

from __future__ import annotations

from __future__ import annotations

import asyncio
import sqlite3
import sys
from dataclasses import replace
from typing import Any

from core.agent_runtime.goal_runtime import (
    GoalRuntimeContext,
)
from core.application.agent_adapter import (
    AgentSessionPort,
)
from core.application.errors import (
    ConflictError,
    TurnNotFoundError,
)
from core.application.execution_registry import (
    ExecutionRegistryClosed,
)
from core.application.turn_projection import TurnEventProjector
from core.application.turn_usage import (
    TURN_USAGE_EVENT_TYPE,
    aggregate_recorded_usage,
    normalize_usage,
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
from core.domain.execution_profile import ExecutionProfile, ExecutionSelection
from core.domain.item import Item, ItemKind, ItemStatus
from core.domain.message_provenance import (
    TurnInputSource,
    goal_prompt,
)
from core.domain.runtime_coordination import ResourceClaim
from core.domain.thread import ThreadStatus
from core.domain.turn import Turn, TurnExecutor, TurnStatus
from core.events import Event, SkillLoaded, TurnStarted, UserInput
from core.persistence.coordination_repository import RuntimeCoordinationRepository
from core.persistence.event_repository import EventRepository
from core.persistence.execution_repository import (
    ApprovalRepository,
    ItemRepository,
    TurnRepository,
    TurnWriteConflictError,
)
from core.persistence.thread_repository import ThreadRepository
from core.sessions.continuation import assistant_continuation_metadata
from core.skills.models import SkillInvocation, SkillSelection

from core.application.turn_types import (
    _FINISH_RETRY_DELAYS_S,
    _AGENT_STOP_MESSAGES,
    _user_error_text,
    _client_surface_value,
    logger,
)


def _finish_retry_delays() -> tuple[float, ...]:
    """The live retry schedule, honoring callers that patch the public module."""
    module = sys.modules.get("core.application.turn_service")
    value = getattr(module, "_FINISH_RETRY_DELAYS_S", None)
    return value if isinstance(value, tuple) else _FINISH_RETRY_DELAYS_S


class TurnExecutionMixin:
    async def _execute(
        self,
        turn_id: str,
        *,
        claim: ResourceClaim | None = None,
    ) -> None:
        projection: TurnEventProjector | None = None
        session_thread_id: str | None = None
        status = TurnStatus.FAILED
        stop_reason = "protocol_incomplete"
        error_code: str | None = "PROTOCOL_INCOMPLETE"
        error_message: str | None = "agent stream ended without task_complete"
        turn_usage: dict[str, int] = {}
        session: AgentSessionPort | None = None
        history_saved = False
        try:
            turn, workspace, execution_profile = self._mark_running(
                turn_id,
                claim=claim,
            )
            session_thread_id = turn.thread_id
            projection = TurnEventProjector(
                self.database,
                self.broker,
                live_items=self.live_items,
                thread_id=turn.thread_id,
                turn_id=turn.id,
            )

            async def approve(
                tool_name: str,
                arguments: dict,
                reason: str | None,
            ) -> bool:
                async def notify_waiting(
                    pending_tool: str, pending_reason: str | None
                ) -> None:
                    notify = getattr(session, "run_notification_hook", None)
                    if notify is not None:
                        await notify(
                            f"Approval needed for {pending_tool}"
                            + (f": {pending_reason}" if pending_reason else ""),
                            title="DeepCode needs permission",
                            notification_type="permission_prompt",
                        )

                return await self.approvals.request(
                    thread_id=turn.thread_id,
                    turn_id=turn.id,
                    tool_name=tool_name,
                    arguments=arguments,
                    reason=reason,
                    on_waiting=notify_waiting,
                )

            skill_invocations: dict[str, SkillInvocation] = {}
            stored_user = False
            inputs_active = False
            turn_identity_metadata = {
                "executionClass": turn.execution_class.value,
                **({"goalId": turn.goal_id} if turn.goal_id is not None else {}),
            }
            initial_item = next(
                (
                    item
                    for item in self.read(turn.id).items
                    if item.kind is ItemKind.USER_MESSAGE and item.ordinal == 1
                ),
                None,
            )
            initial_input_metadata = (
                {
                    key: initial_item.payload[key]
                    for key in (
                        "messageId",
                        "requestFingerprint",
                        "client",
                        "delivery",
                        "source",
                        "retryOf",
                    )
                    if key in initial_item.payload
                }
                if initial_item is not None
                else {}
            )
            turn_client = _client_surface_value(initial_input_metadata.get("client"))

            def save_history(history: object) -> None:
                self.session_runtimes.persist_kernel_history(
                    turn.thread_id,
                    history,
                    extra_metadata={
                        "schemaVersion": 3,
                        "client": turn_client,
                        "turnId": turn.id,
                        "executionProfile": execution_profile.to_dict(),
                        "executionSecurityProfile": (
                            turn.execution_security_profile.to_dict()
                            if turn.execution_security_profile is not None
                            else None
                        ),
                        **turn_identity_metadata,
                        # Turn-level facts belong on every record this Turn
                        # persists. Leaving them only on the fallback append
                        # lost them entirely once the history path started
                        # writing the assistant record itself.
                        "skillInvocations": [
                            invocation.to_metadata()
                            for invocation in skill_invocations.values()
                        ],
                    },
                )

            def record_history(history: list[dict[str, Any]]) -> None:
                # The Turn is written as the model's history grows, in its
                # order; nothing of it ahead of its prompt, which TurnStarted
                # writes (whatever comes before that is written right after).
                if stored_user:
                    save_history(history)

            session = await self.session_runtimes.acquire(
                turn.thread_id,
                project_hook_approval=self._project_hook_approval(turn.thread_id),
                workspace=workspace,
                model=execution_profile.model_id,
                execution_profile=execution_profile,
                execution_security_profile=turn.execution_security_profile,
                permission_mode_override=turn.execution_permission_mode,
                approval_callback=approve,
                history_recorder=record_history,
            )
            self.session_runtimes.prepare_inputs(
                turn.thread_id,
                turn_id=turn.id,
            )
            initial_image_urls = (
                tuple(str(url) for url in initial_item.payload.get("imageUrls", ()))
                if initial_item is not None
                else ()
            )
            async for event in session.run_stream(
                UserInput(
                    text=turn.prompt,
                    images=initial_image_urls,
                    skills=tuple(
                        SkillSelection(skill_id=skill_id) for skill_id in turn.skill_ids
                    ),
                    # The Goal runtime wrote this prompt; clients already
                    # decline to show it as the user's words (goal_prompt).
                    context_note=(
                        TurnInputSource.GOAL_CONTINUATION.value
                        if goal_prompt(initial_input_metadata) is not None
                        else None
                    ),
                )
            ):
                if isinstance(event.msg, TurnStarted):
                    for invocation in event.msg.skill_invocations:
                        skill_invocations[invocation.skill_id] = invocation
                    if not stored_user:
                        stored = self.session_store.append_message(
                            turn.thread_id,
                            "user",
                            turn.prompt,
                            metadata={
                                "schemaVersion": 3,
                                "client": turn_client,
                                "turnId": turn.id,
                                **initial_input_metadata,
                                "executionProfile": execution_profile.to_dict(),
                                "executionSecurityProfile": (
                                    turn.execution_security_profile.to_dict()
                                    if turn.execution_security_profile is not None
                                    else None
                                ),
                                **turn_identity_metadata,
                                "skillInvocations": [
                                    invocation.to_metadata()
                                    for invocation in skill_invocations.values()
                                ],
                            },
                        )
                        if stored is None:
                            raise RuntimeError(
                                f"canonical session disappeared: {turn.thread_id}"
                            )
                        stored_user = True
                        self.session_runtimes.mark_persisted(turn.thread_id)
                    if not inputs_active:
                        if turn.goal_id is not None:
                            self.session_runtimes.activate_goal(
                                turn.thread_id,
                                context=GoalRuntimeContext(
                                    thread_id=turn.thread_id,
                                    goal_id=turn.goal_id,
                                    turn_id=turn.id,
                                ),
                            )
                        self.session_runtimes.activate_inputs(
                            turn.thread_id,
                            turn_id=turn.id,
                        )
                        inputs_active = True
                elif isinstance(event.msg, SkillLoaded):
                    invocation = event.msg.invocation
                    skill_invocations[invocation.skill_id] = invocation
                self._notify_observer(turn_id, turn.thread_id, event)
                projection.project(event)
            raw_usage = getattr(session, "last_usage", {})
            if not projection.usage:
                turn_usage = normalize_usage(raw_usage)
            # Normally all written already, as it happened.
            save_history(getattr(session, "history", ()))
            if projection.saw_terminal:
                if projection.final_text:
                    canonical = self.session_store.get_session(turn.thread_id)
                    already_stored = canonical is not None and any(
                        message.role == "assistant"
                        and message.content == projection.final_text
                        and (message.metadata or {}).get("turnId") == turn.id
                        for message in canonical.messages
                    )
                    continuation_metadata = assistant_continuation_metadata(
                        getattr(session, "history", ())
                    )
                    stored_assistant = True
                    if already_stored:
                        self.session_runtimes.mark_persisted(turn.thread_id)
                    else:
                        stored_assistant = self.session_store.append_message(
                            turn.thread_id,
                            "assistant",
                            projection.final_text,
                            metadata={
                                "schemaVersion": 3,
                                "client": turn_client,
                                "turnId": turn.id,
                                "executionProfile": execution_profile.to_dict(),
                                "executionSecurityProfile": (
                                    turn.execution_security_profile.to_dict()
                                    if turn.execution_security_profile is not None
                                    else None
                                ),
                                **continuation_metadata,
                                **turn_identity_metadata,
                                "skillInvocations": [
                                    invocation.to_metadata()
                                    for invocation in skill_invocations.values()
                                ],
                            },
                        )
                    if stored_assistant is None:
                        raise RuntimeError(
                            f"canonical session disappeared: {turn.thread_id}"
                        )
                if stored_user or projection.final_text:
                    self.session_runtimes.mark_persisted(turn.thread_id)
                stop_reason = projection.stop_reason or "completed"
                if stop_reason == "interrupted":
                    status = TurnStatus.INTERRUPTED
                    error_code = error_message = None
                elif stop_reason in {
                    "error",
                    "empty_final_response",
                    "busy",
                    "invalid_skill",
                    "no_progress",
                    "budget_usd",
                }:
                    # A no-progress stop fails the Turn, so a Goal blocks
                    # with that reason instead of starting another Turn.
                    status = TurnStatus.FAILED
                    error_code = "AGENT_TURN_FAILED"
                    error_message = _AGENT_STOP_MESSAGES.get(
                        stop_reason, f"agent stopped with reason: {stop_reason}"
                    )
                else:
                    status = TurnStatus.COMPLETED
                    error_code = error_message = None
            history_saved = True
        except asyncio.CancelledError:
            status = TurnStatus.INTERRUPTED
            stop_reason = "interrupted"
            error_code = error_message = None
        except Exception as exc:  # noqa: BLE001 - persisted as stable turn failure
            status = TurnStatus.FAILED
            stop_reason = "error"
            error_code = "AGENT_EXECUTION_ERROR"
            # Clients show this to the user: the exception class stays in
            # the log, the message says what went wrong.
            logger.warning(
                "turn %s failed: %s: %s",
                turn_id,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            error_message = _user_error_text(exc)
            if projection is not None:
                projection.add_error(code=error_code, message=error_message)
        finally:
            if session is not None and not history_saved:
                # The Turn stopped before it had saved what the model saw of
                # it. Save that now, under this Turn, and have the next Turn
                # start from the session file: anything the agent still holds
                # from this one would otherwise be saved as the next one's.
                try:
                    save_history(getattr(session, "history", ()))
                except Exception:  # noqa: BLE001 - the Turn must still finish
                    logger.exception("could not save what turn %s did", turn_id)
                self.session_runtimes.mark_stale(turn.thread_id)
            if session_thread_id is not None:
                self.session_runtimes.release(
                    session_thread_id,
                    turn_id=turn_id,
                )

        # From here on nothing may keep the Turn from finishing: an unfinished
        # Turn stays running, and every later prompt on its Session waits.
        if status is TurnStatus.INTERRUPTED:
            try:
                self._record_interruption_marker(self.read(turn_id).turn)
            except Exception:  # noqa: BLE001 - the Turn must still finish
                logger.exception(
                    "could not record that turn %s was interrupted", turn_id
                )

        completion_saved = False
        if projection is not None:
            turn_usage = projection.usage or turn_usage
            projection.close_open_items(interrupted=status is TurnStatus.INTERRUPTED)
            projection.add_incomplete_notice()
            completion_saved = (
                projection.add_completion(
                    status=ItemStatus.COMPLETED
                    if status is TurnStatus.COMPLETED
                    else ItemStatus.FAILED,
                    stop_reason=stop_reason,
                    usage=turn_usage,
                )
                is not None
            )
        try:
            await self._finish_ran(
                turn_id,
                status=status,
                stop_reason=stop_reason,
                error_code=error_code,
                error_message=error_message,
                claim=claim,
                # The finish writes the completion the projection could not.
                ensure_completion=projection is not None and not completion_saved,
            )
        finally:
            self._remove_observer(turn_id)
            self.live_items.finish_turn(turn_id)

    async def _finish_ran(self, turn_id: str, **finish: Any) -> None:
        """Finish a Turn, trying again until it is finished.

        The finish is one transaction, so a refused attempt leaves nothing
        behind, and a Turn that is already finished returns at once. It does
        not give up: nothing else finishes a Turn whose process is alive, so
        one left unfinished would hold its Session, and the execution claim
        the heartbeat keeps renewing, until the service restarted. A refused
        write is tried again as it was; any other error would come back on
        every attempt, so after one the Turn is finished as failed instead.
        """
        delays = iter(_finish_retry_delays())
        delay = 0.0
        while True:
            try:
                self._finish(turn_id, **finish)
                return
            except (TurnNotFoundError, TurnWriteConflictError):
                # Gone, or no longer this process's Turn to finish.
                logger.warning("gave up finishing turn %s", turn_id, exc_info=True)
                return
            except sqlite3.OperationalError:
                delay = next(delays, delay)
                logger.warning(
                    "could not finish turn %s; trying again in %ss",
                    turn_id,
                    delay,
                    exc_info=True,
                )
            except Exception as exc:  # noqa: BLE001 - the Turn must still finish
                delay = next(delays, delay)
                logger.exception(
                    "could not finish turn %s; finishing it as failed in %ss",
                    turn_id,
                    delay,
                )
                finish = {
                    **finish,
                    "status": TurnStatus.FAILED,
                    "stop_reason": "error",
                    "error_code": "TURN_FINISH_FAILED",
                    "error_message": _user_error_text(exc),
                    "ensure_completion": True,
                }
            await asyncio.sleep(delay)

    def _finish_now_or_later(self, turn_id: str, **finish: Any) -> None:
        """Finish a Turn now, or keep trying in the background until it is.

        For the paths that end a Turn outside its own execution: cancelled
        before it started, refused at start, recovered from a dead worker.
        """
        try:
            self._finish(turn_id, **finish)
        except Exception:  # noqa: BLE001 - retried below
            logger.warning(
                "could not finish turn %s; trying again in the background",
                turn_id,
                exc_info=True,
            )
            try:
                self.registry.start(
                    f"finish:{turn_id}",
                    lambda: self._finish_ran(turn_id, **finish),
                    bounded=False,
                )
            except ValueError:
                pass  # already being finished in the background
            except ExecutionRegistryClosed:
                # Shutting down; recovery finishes it on the next start.
                logger.warning("turn %s is left for recovery", turn_id)

    def _notify_observer(
        self,
        turn_id: str,
        thread_id: str,
        event: Event,
    ) -> None:
        with self._observer_lock:
            observers = [
                self._event_observers.get(turn_id),
                *(
                    observer
                    for observed_thread_id, observer in self._thread_event_observers.values()
                    if observed_thread_id == thread_id
                ),
            ]
        seen: set[int] = set()
        for observer in observers:
            if observer is None or id(observer) in seen:
                continue
            seen.add(id(observer))
            try:
                observer(event)
            except Exception:
                logger.exception(
                    "turn event observer failed for %s",
                    turn_id,
                )

    def _remove_observer(self, turn_id: str) -> None:
        with self._observer_lock:
            self._event_observers.pop(turn_id, None)

    async def close_live_sessions(self) -> None:
        """Release AgentControl, tools, and hooks for every loaded Thread."""

        await self.session_runtimes.close_all()

    def _mark_running(
        self,
        turn_id: str,
        *,
        claim: ResourceClaim | None = None,
    ) -> tuple[Turn, str, ExecutionProfile]:
        with self.database.transaction() as connection:
            turns = TurnRepository(connection)
            turn = turns.get(turn_id)
            if turn is None:
                raise TurnNotFoundError(f"turn not found: {turn_id}")
            if turn.executor is not TurnExecutor.AGENT:
                raise TurnWriteConflictError(
                    f"Agent runtime cannot execute {turn.executor.value} Turn {turn_id}"
                )
            if turn.status is not TurnStatus.QUEUED:
                raise ConflictError(
                    "only a queued Turn can begin execution",
                    details={
                        "turnId": turn_id,
                        "status": turn.status.value,
                    },
                )
            if claim is not None:
                if claim.turn_id != turn_id:
                    raise TurnWriteConflictError(
                        f"claim does not belong to Turn: {turn_id}"
                    )
                if not RuntimeCoordinationRepository(connection).claim_is_current(
                    claim
                ):
                    raise TurnWriteConflictError(
                        f"Turn execution fence is stale: {turn_id}"
                    )
            elif turn.execution_owner_id is not None:
                raise TurnWriteConflictError(
                    f"owned Turn requires its execution claim: {turn_id}"
                )
            now = utc_now()
            running = replace(
                turn,
                status=TurnStatus.RUNNING,
                started_at=turn.started_at or now,
            )
            turns.update(running)
            thread = ThreadRepository(connection).get(turn.thread_id)
            if thread is None:
                raise ConflictError("turn thread is missing")
            profile = running.execution_profile
            if profile is None:
                profile = self.llm_configuration.resolve(
                    thread.workspace_path,
                    ExecutionSelection(
                        connection_id=thread.connection_id,
                        model_id=thread.model,
                        reasoning_effort=thread.reasoning_effort,
                        context_window=thread.context_window,
                    ),
                )
                running = replace(running, execution_profile=profile)
                turns.update(running)
            event = EventRepository(connection).append(
                thread_id=turn.thread_id,
                turn_id=turn.id,
                type="turn.updated",
                payload={"turn": turn_view(running)},
            )
        self.broker.publish(event)
        return running, thread.workspace_path, profile

    def _finish(
        self,
        turn_id: str,
        *,
        status: TurnStatus,
        stop_reason: str,
        error_code: str | None = None,
        error_message: str | None = None,
        claim: ResourceClaim | None = None,
        ensure_completion: bool = False,
        recover_active: bool = False,
        terminal_event_type: str = "turn.completed",
        mark_cancel_requested: bool = False,
    ) -> Turn:
        if not status.is_terminal:
            raise ValueError("finish requires a terminal status")
        events: list[DomainEvent] = []
        schedule_next_id: str | None = None
        released_claim = False
        coordinator = self._execution_coordinator
        with self.database.transaction() as connection:
            turns = TurnRepository(connection)
            current = turns.get(turn_id)
            if current is None:
                raise TurnNotFoundError(f"turn not found: {turn_id}")
            if current.status.is_terminal:
                if claim is not None:
                    if coordinator is None:
                        raise RuntimeError(
                            "cannot confirm a claim without an execution coordinator"
                        )
                    if RuntimeCoordinationRepository(connection).claim_is_current(
                        claim
                    ):
                        raise TurnWriteConflictError(
                            f"terminal Turn still holds its execution fence: {turn_id}"
                        )
                    # This covers a process surviving after the database commit
                    # but before the in-memory receipt was forgotten.
                    coordinator.confirm_released(claim)
                return current
            now = utc_now()
            if claim is not None:
                if claim.turn_id != turn_id:
                    raise TurnWriteConflictError(
                        f"claim does not belong to Turn: {turn_id}"
                    )
                if coordinator is None:
                    raise RuntimeError(
                        "cannot release a claim without an execution coordinator"
                    )
                release_at = max(
                    now,
                    *(lease.heartbeat_at for lease in claim.leases),
                )
                if not coordinator.release_in_transaction(
                    connection,
                    claim,
                    reason=stop_reason,
                    released_at=release_at,
                ):
                    raise TurnWriteConflictError(
                        f"Turn execution fence is stale: {turn_id}"
                    )
                released_claim = True
                now = max(now, release_at)
                current = turns.get(turn_id)
                if current is None:  # pragma: no cover - FK prevents deletion
                    raise TurnNotFoundError(f"turn not found: {turn_id}")
            elif current.execution_owner_id is not None:
                raise TurnWriteConflictError(
                    f"owned Turn requires its execution claim: {turn_id}"
                )

            event_repo = EventRepository(connection)
            items = ItemRepository(connection)
            if mark_cancel_requested and current.cancel_requested_at is None:
                current = replace(current, cancel_requested_at=now)
                events.append(
                    event_repo.append(
                        thread_id=current.thread_id,
                        turn_id=turn_id,
                        type="turn.cancel_requested",
                        payload={"turnId": turn_id},
                    )
                )
            events.extend(self.turn_inputs.settle_pending(connection, turn_id))
            if recover_active:
                approvals = ApprovalRepository(connection)
                for approval in approvals.pending_for_turn(turn_id):
                    cancelled = replace(
                        approval,
                        status=ApprovalStatus.CANCELLED,
                        decision={
                            "status": ApprovalStatus.CANCELLED.value,
                            "reason": stop_reason,
                        },
                        resolved_at=now,
                    )
                    approvals.update(cancelled)
                    events.append(
                        event_repo.append(
                            thread_id=current.thread_id,
                            turn_id=turn_id,
                            item_id=approval.item_id,
                            type="approval.resolved",
                            payload={"approval": approval_view(cancelled)},
                        )
                    )
                for item in items.list_active_for_turn(turn_id):
                    settled = replace(
                        item,
                        status=(
                            ItemStatus.DECLINED
                            if item.kind is ItemKind.APPROVAL_REQUEST
                            else ItemStatus.FAILED
                        ),
                        payload={
                            **item.payload,
                            "recoveredAfterWorkerCrash": True,
                        },
                        updated_at=now,
                    )
                    items.update(settled)
                    events.append(
                        event_repo.append(
                            thread_id=current.thread_id,
                            turn_id=turn_id,
                            item_id=settled.id,
                            type="item.updated",
                            payload={"item": item_view(settled)},
                        )
                    )

            if ensure_completion and not any(
                item.kind is ItemKind.COMPLETION
                for item in items.list_for_turn(turn_id)
            ):
                recorded_usage = aggregate_recorded_usage(
                    event_repo.list_for_turn(
                        current.thread_id,
                        turn_id,
                        event_type=TURN_USAGE_EVENT_TYPE,
                    )
                )
                completion = Item(
                    thread_id=current.thread_id,
                    turn_id=turn_id,
                    ordinal=items.next_ordinal(turn_id),
                    kind=ItemKind.COMPLETION,
                    status=(
                        ItemStatus.COMPLETED
                        if status is TurnStatus.COMPLETED
                        else ItemStatus.FAILED
                    ),
                    summary=f"Turn {status.value}: {stop_reason}",
                    payload={
                        "stopReason": stop_reason,
                        **({"usage": recorded_usage} if recorded_usage else {}),
                    },
                    created_at=now,
                    updated_at=now,
                )
                items.add(completion)
                events.append(
                    event_repo.append(
                        thread_id=current.thread_id,
                        turn_id=turn_id,
                        item_id=completion.id,
                        type="item.created",
                        payload={"item": item_view(completion)},
                    )
                )

            terminal = replace(
                current,
                status=status,
                stop_reason=stop_reason,
                error_code=error_code if status is TurnStatus.FAILED else None,
                error_message=error_message if status is TurnStatus.FAILED else None,
                home_worker_id=None,
                completed_at=now,
            )
            turns.update(terminal)
            threads = ThreadRepository(connection)
            thread = threads.get(current.thread_id)
            if thread is None:
                raise ConflictError("turn thread is missing")
            executing = turns.executing_for_thread(current.thread_id)
            next_queued = turns.next_queued_for_thread(current.thread_id)
            if executing is not None:
                thread_status = (
                    ThreadStatus.WAITING
                    if executing.status is TurnStatus.WAITING_APPROVAL
                    else ThreadStatus.RUNNING
                )
            elif next_queued is not None:
                thread_status = ThreadStatus.RUNNING
                schedule_next_id = next_queued.id
            else:
                thread_status = (
                    ThreadStatus.FAILED
                    if status is TurnStatus.FAILED
                    else ThreadStatus.IDLE
                )
            settled_thread = replace(
                thread,
                status=thread_status,
                updated_at=now,
            )
            threads.update(settled_thread)
            events.extend(
                (
                    event_repo.append(
                        thread_id=current.thread_id,
                        turn_id=turn_id,
                        type=terminal_event_type,
                        payload={"turn": turn_view(terminal)},
                    ),
                    event_repo.append(
                        thread_id=current.thread_id,
                        type="thread.status_changed",
                        payload={"thread": thread_view(settled_thread)},
                    ),
                )
            )
        if released_claim:
            assert coordinator is not None
            assert claim is not None
            coordinator.confirm_released(claim)
        self._publish(events)
        with self._terminal_condition:
            self._terminal_condition.notify_all()
        if schedule_next_id is not None:
            self._schedule(schedule_next_id, propagate=False)
        self._notify_settled(terminal)
        return terminal

    def _notify_settled(self, turn: Turn) -> None:
        with self._settled_listener_lock:
            listeners = tuple(self._settled_listeners)
        for listener in listeners:
            try:
                listener(turn)
            except Exception:
                logger.exception(
                    "turn settled listener failed for %s",
                    turn.id,
                )
