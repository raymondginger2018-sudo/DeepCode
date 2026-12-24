"""Durable Paper2Code orchestration shared by every product frontend."""

from __future__ import annotations

from .workflow_service_common import (
    MAX_SUMMARY_LENGTH,
    _InteractionWaiter,
)

import asyncio
import logging
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from core.application.errors import (
    ArtifactNotFoundError,
    ConflictError,
    InvalidArgumentError,
    ProjectNotTrustedError,
    ThreadNotFoundError,
    TurnAlreadyRunningError,
    WorkflowInteractionError,
    WorkflowNotFoundError,
)
from core.application.event_service import EventBroker
from core.application.execution_coordinator import (
    ExecutionCoordinator,
    ExecutionDispatch,
    OrphanedExecution,
)
from core.application.execution_registry import ExecutionRegistry
from core.application.llm_configuration_service import LLMConfigurationService
from core.application.views import (
    artifact_view,
    item_view,
    thread_view,
    turn_view,
    workflow_view,
)
from core.application.workflow_adapter import (
    DefaultWorkflowRunner,
    WorkflowCallbacks,
    WorkflowExecutionRequest,
    WorkflowOutcome,
    WorkflowRunner,
)
from core.application.workspace_service import WorkspaceService
from core.compat.runtime import DeepCodeRuntime, use_runtime
from core.config import load_config_for_workspace
from core.domain.artifact import Artifact
from core.domain.common import JsonObject, new_id, utc_now, validate_json_object
from core.domain.event import DomainEvent
from core.domain.execution_profile import ExecutionProfile, ExecutionSelection
from core.domain.item import Item, ItemKind, ItemStatus
from core.domain.project import TrustState
from core.domain.runtime_coordination import ResourceClaim
from core.domain.thread import ThreadStatus
from core.domain.turn import Turn, TurnExecutor, TurnStatus
from core.domain.workflow import WorkflowRun, WorkflowStatus
from core.persistence.coordination_repository import RuntimeCoordinationRepository
from core.persistence.database import Database
from core.persistence.event_repository import EventRepository
from core.persistence.execution_repository import (
    ItemRepository,
    TurnRepository,
    TurnWriteConflictError,
)
from core.persistence.project_repository import ProjectRepository
from core.persistence.thread_repository import ThreadRepository
from core.persistence.workflow_repository import ArtifactRepository, WorkflowRepository
from core.sessions import SessionStore


class WorkflowServiceOps:
    async def _progress(
        self,
        run_id: str,
        *,
        stage: str,
        current: int,
        total: int,
        message: str,
        metadata: JsonObject,
    ) -> None:
        clean_stage = stage.strip()[:80] or "working"
        clean_message = message.strip()[:500] or clean_stage
        clean_metadata = _bounded_json(metadata, "metadata")
        safe_total = max(1, min(int(total), 1_000_000))
        safe_current = max(0, min(int(current), safe_total))
        events: list[DomainEvent] = []
        with self.database.transaction() as connection:
            runs = WorkflowRepository(connection)
            run = runs.get(run_id)
            if (
                run is None
                or run.status.is_terminal
                or run.status is WorkflowStatus.WAITING
            ):
                return
            now = utc_now()
            items = ItemRepository(connection)
            checkpoint = dict(run.checkpoint)
            previous_item = items.get(str(checkpoint.get("stageItemId", "")))
            event_repo = EventRepository(connection)
            if (
                previous_item is not None
                and previous_item.status is ItemStatus.IN_PROGRESS
                and run.current_stage == clean_stage
            ):
                stage_item = replace(
                    previous_item,
                    summary=clean_message,
                    payload={
                        "stage": clean_stage,
                        "current": safe_current,
                        "total": safe_total,
                        "metadata": clean_metadata,
                    },
                    updated_at=now,
                )
                items.update(stage_item)
                item_event_type = "item.updated"
            else:
                if previous_item is not None and previous_item.status in {
                    ItemStatus.PENDING,
                    ItemStatus.IN_PROGRESS,
                }:
                    settled = replace(
                        previous_item, status=ItemStatus.COMPLETED, updated_at=now
                    )
                    items.update(settled)
                    events.append(
                        event_repo.append(
                            thread_id=run.thread_id,
                            turn_id=run.turn_id,
                            item_id=settled.id,
                            type="item.updated",
                            payload={"item": item_view(settled)},
                        )
                    )
                stage_item = Item(
                    thread_id=run.thread_id,
                    turn_id=run.turn_id,
                    ordinal=items.next_ordinal(run.turn_id),
                    kind=ItemKind.WORKFLOW_STAGE,
                    status=ItemStatus.IN_PROGRESS,
                    summary=clean_message,
                    payload={
                        "stage": clean_stage,
                        "current": safe_current,
                        "total": safe_total,
                        "metadata": clean_metadata,
                    },
                    created_at=now,
                    updated_at=now,
                )
                items.add(stage_item)
                item_event_type = "item.created"
            checkpoint["stageItemId"] = stage_item.id
            checkpoint.update(
                {
                    key: value
                    for key, value in clean_metadata.items()
                    if key in {"taskId", "workflowRoot"}
                }
            )
            updated = replace(
                run,
                status=WorkflowStatus.RUNNING,
                current_stage=clean_stage,
                progress_current=safe_current,
                progress_total=safe_total,
                checkpoint=checkpoint,
                updated_at=now,
            )
            runs.update(updated)
            events.extend(
                (
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        item_id=stage_item.id,
                        type=item_event_type,
                        payload={"item": item_view(stage_item)},
                    ),
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        type="workflow.updated",
                        payload={"workflow": workflow_view(updated)},
                    ),
                )
            )
        self._publish(events)
        task_id = str(updated.checkpoint.get("taskId") or updated.id)
        self.session_store.update_task_status(
            updated.thread_id,
            task_id,
            "running",
            metadata={
                "workflowRunId": updated.id,
                "stage": clean_stage,
                "progressCurrent": safe_current,
                "progressTotal": safe_total,
                **{
                    key: value
                    for key, value in clean_metadata.items()
                    if key in {"taskId", "workflowRoot"}
                },
            },
        )


    async def _interact(
        self,
        run_id: str,
        request: JsonObject,
        *,
        claim: ResourceClaim,
    ) -> JsonObject:
        clean_request = _bounded_json(request, "interaction")
        interaction_id = new_id("wfi")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        events: list[DomainEvent] = []
        with self._interaction_lock:
            if run_id in self._interactions:
                raise WorkflowInteractionError("workflow already has an interaction")
        with self.database.transaction() as connection:
            runs = WorkflowRepository(connection)
            run = runs.get(run_id)
            if run is None or run.status.is_terminal:
                raise WorkflowInteractionError("workflow is no longer active")
            if run.status is not WorkflowStatus.RUNNING:
                raise WorkflowInteractionError(
                    "workflow is not ready for an interaction"
                )
            if isinstance(run.checkpoint.get("interaction"), dict):
                raise WorkflowInteractionError(
                    "workflow already has a durable interaction"
                )
            turns = TurnRepository(connection)
            turn = turns.get(run.turn_id)
            if turn is None:
                raise ConflictError("workflow turn is missing")
            if (
                turn.executor is not TurnExecutor.WORKFLOW
                or turn.status is not TurnStatus.RUNNING
                or turn.cancel_requested_at is not None
            ):
                raise WorkflowInteractionError(
                    "workflow is no longer eligible for interaction"
                )
            if claim.turn_id != turn.id or not RuntimeCoordinationRepository(
                connection
            ).claim_is_current(claim):
                raise TurnWriteConflictError(
                    f"Workflow interaction fence is stale: {turn.id}"
                )
            now = utc_now()
            items = ItemRepository(connection)
            item = Item(
                thread_id=run.thread_id,
                turn_id=run.turn_id,
                ordinal=items.next_ordinal(run.turn_id),
                kind=ItemKind.PLAN,
                status=ItemStatus.PENDING,
                summary=str(clean_request.get("message") or "Review workflow plan")[
                    :500
                ],
                payload={
                    "workflowRunId": run.id,
                    "interactionId": interaction_id,
                    "request": clean_request,
                },
                created_at=now,
                updated_at=now,
            )
            items.add(item)
            checkpoint = dict(run.checkpoint)
            checkpoint["interaction"] = {
                "id": interaction_id,
                "itemId": item.id,
                "request": clean_request,
                "workerId": claim.worker_id,
                "turnEpoch": claim.turn_epoch,
            }
            waiting = replace(
                run,
                status=WorkflowStatus.WAITING,
                checkpoint=checkpoint,
                updated_at=now,
            )
            if not runs.update_if_current(waiting, expected=run):
                raise WorkflowInteractionError(
                    "workflow changed before interaction could be persisted"
                )
            waiting_turn = replace(turn, status=TurnStatus.WAITING_APPROVAL)
            turns.update(waiting_turn)
            threads = ThreadRepository(connection)
            thread = threads.get(run.thread_id)
            if thread is None:
                raise ThreadNotFoundError(f"thread not found: {run.thread_id}")
            waiting_thread = replace(
                thread, status=ThreadStatus.WAITING, updated_at=now
            )
            threads.update(waiting_thread)
            event_repo = EventRepository(connection)
            events.extend(
                (
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        item_id=item.id,
                        type="item.created",
                        payload={"item": item_view(item)},
                    ),
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        type="workflow.interaction_requested",
                        payload={"workflow": workflow_view(waiting)},
                    ),
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        type="turn.updated",
                        payload={"turn": turn_view(waiting_turn)},
                    ),
                    event_repo.append(
                        thread_id=run.thread_id,
                        type="thread.status_changed",
                        payload={"thread": thread_view(waiting_thread)},
                    ),
                )
            )
        with self._interaction_lock:
            self._interactions[run_id] = _InteractionWaiter(
                interaction_id,
                loop,
                future,
            )
        self._publish(events)
        try:
            return await self._await_durable_interaction_response(
                run_id,
                interaction_id,
                claim,
                future,
            )
        finally:
            with self._interaction_lock:
                current = self._interactions.get(run_id)
                if current is not None and current.future is future:
                    self._interactions.pop(run_id, None)


    async def _await_durable_interaction_response(
        self,
        run_id: str,
        interaction_id: str,
        claim: ResourceClaim,
        local_wake: asyncio.Future[None],
    ) -> JsonObject:
        """Wait indefinitely while reconciling the response from shared SQLite."""

        while True:
            with self.database.read() as connection:
                run = WorkflowRepository(connection).get(run_id)
                if run is None:
                    raise WorkflowNotFoundError(f"workflow not found: {run_id}")
                turn = TurnRepository(connection).get(run.turn_id)
                if turn is None:
                    raise ConflictError("workflow turn is missing")
                last_interaction = run.checkpoint.get("lastInteraction")
                if (
                    isinstance(last_interaction, dict)
                    and last_interaction.get("id") == interaction_id
                ):
                    if not _interaction_matches_claim(last_interaction, claim):
                        raise TurnWriteConflictError(
                            f"Workflow interaction response fence is stale: {turn.id}"
                        )
                    response = last_interaction.get("response")
                    if not isinstance(response, dict):
                        raise WorkflowInteractionError(
                            "workflow interaction response is invalid"
                        )
                    return _bounded_json(response, "response")

                if (
                    turn.cancel_requested_at is not None
                    or run.status is WorkflowStatus.CANCELLED
                ):
                    raise asyncio.CancelledError
                if run.status.is_terminal or turn.status.is_terminal:
                    raise WorkflowInteractionError(
                        "workflow interaction ended without a response",
                        details={
                            "reason": "terminal",
                            "interactionId": interaction_id,
                        },
                    )
                interaction = run.checkpoint.get("interaction")
                if (
                    not isinstance(interaction, dict)
                    or interaction.get("id") != interaction_id
                ):
                    raise WorkflowInteractionError(
                        "workflow interaction was superseded",
                        details={
                            "reason": "stale",
                            "interactionId": interaction_id,
                        },
                    )
                if (
                    run.status is not WorkflowStatus.WAITING
                    or turn.status is not TurnStatus.WAITING_APPROVAL
                    or not _interaction_matches_claim(interaction, claim)
                    or not RuntimeCoordinationRepository(connection).claim_is_current(
                        claim
                    )
                ):
                    raise TurnWriteConflictError(
                        f"Workflow interaction fence is stale: {turn.id}"
                    )
            await asyncio.wait(
                (local_wake,),
                timeout=self.interaction_poll_seconds,
            )


    def _finish(
        self,
        run_id: str,
        *,
        status: WorkflowStatus,
        outcome: WorkflowOutcome | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        checkpoint_patch: JsonObject | None = None,
        turn_status: TurnStatus | None = None,
        turn_stop_reason: str | None = None,
        claim: ResourceClaim | None = None,
    ) -> WorkflowRun:
        if not status.is_terminal:
            raise ValueError("finish requires a terminal workflow status")
        current = self.read(run_id).run
        if current.status.is_terminal:
            if claim is not None:
                coordinator = self._require_execution_coordinator()
                with self.database.read() as connection:
                    if RuntimeCoordinationRepository(connection).claim_is_current(
                        claim
                    ):
                        raise TurnWriteConflictError(
                            f"terminal Workflow still holds its execution fence: "
                            f"{current.turn_id}"
                        )
                coordinator.confirm_released(claim)
            return current
        artifacts = self._prepare_artifacts(current, outcome)
        events: list[DomainEvent] = []
        released_claim = False
        coordinator = self._execution_coordinator
        with self.database.transaction() as connection:
            runs = WorkflowRepository(connection)
            run = runs.get(run_id)
            if run is None:
                raise WorkflowNotFoundError(f"workflow not found: {run_id}")
            if run.status.is_terminal:
                if claim is not None:
                    coordination = RuntimeCoordinationRepository(connection)
                    if coordination.claim_is_current(claim):
                        raise TurnWriteConflictError(
                            f"terminal Workflow still holds its execution fence: "
                            f"{run.turn_id}"
                        )
                    if coordinator is None:
                        raise RuntimeError(
                            "cannot confirm a claim without an execution coordinator"
                        )
                    coordinator.confirm_released(claim)
                return run
            now = utc_now()
            turns = TurnRepository(connection)
            turn = turns.get(run.turn_id)
            if turn is None:
                raise ConflictError("workflow turn is missing")
            if turn.executor is not TurnExecutor.WORKFLOW:
                raise TurnWriteConflictError(
                    f"Turn is not owned by the Workflow executor: {turn.id}"
                )
            if claim is not None:
                if claim.turn_id != turn.id:
                    raise TurnWriteConflictError(
                        f"claim does not belong to Workflow Turn: {turn.id}"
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
                    reason=turn_stop_reason or status.value,
                    released_at=release_at,
                ):
                    raise TurnWriteConflictError(
                        f"Workflow execution fence is stale: {turn.id}"
                    )
                released_claim = True
                now = max(now, release_at)
                turn = turns.get(run.turn_id)
                if turn is None:  # pragma: no cover - FK prevents deletion
                    raise ConflictError("workflow turn is missing")
            elif turn.execution_owner_id is not None:
                raise TurnWriteConflictError(
                    f"owned Workflow Turn requires its execution claim: {turn.id}"
                )
            checkpoint = dict(run.checkpoint)
            checkpoint.pop("interaction", None)
            if checkpoint_patch:
                checkpoint.update(checkpoint_patch)
            result = outcome.result if outcome is not None else run.result
            terminal = replace(
                run,
                status=status,
                result=result,
                checkpoint=checkpoint,
                progress_current=(run.progress_total or 100)
                if status is WorkflowStatus.COMPLETED
                else run.progress_current,
                progress_total=(run.progress_total or 100)
                if status is WorkflowStatus.COMPLETED
                else run.progress_total,
                updated_at=now,
                completed_at=now,
                error_code=error_code if status is WorkflowStatus.FAILED else None,
                error_message=(error_message or "workflow failed")[:MAX_SUMMARY_LENGTH]
                if status is WorkflowStatus.FAILED
                else None,
            )
            if not runs.update_if_current(terminal, expected=run):
                raise TurnWriteConflictError(
                    f"Workflow changed before terminal settlement: {run.id}"
                )
            items = ItemRepository(connection)
            event_repo = EventRepository(connection)
            for active_item in items.list_active_for_turn(run.turn_id):
                settled = replace(
                    active_item,
                    status=ItemStatus.COMPLETED
                    if status is WorkflowStatus.COMPLETED
                    else ItemStatus.FAILED,
                    updated_at=now,
                )
                items.update(settled)
                events.append(
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        item_id=settled.id,
                        type="item.updated",
                        payload={"item": item_view(settled)},
                    )
                )
            artifact_repo = ArtifactRepository(connection)
            for artifact in artifacts:
                artifact_repo.add(artifact)
                artifact_item = Item(
                    thread_id=run.thread_id,
                    turn_id=run.turn_id,
                    ordinal=items.next_ordinal(run.turn_id),
                    kind=ItemKind.ARTIFACT,
                    status=ItemStatus.COMPLETED,
                    summary=artifact.name[:500],
                    payload={"artifact": artifact_view(artifact)},
                    created_at=now,
                    updated_at=now,
                )
                items.add(artifact_item)
                events.append(
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        item_id=artifact_item.id,
                        type="artifact.created",
                        payload={
                            "artifact": artifact_view(artifact),
                            "item": item_view(artifact_item),
                        },
                    )
                )
            summary = (
                outcome.summary
                if outcome is not None
                else error_message
                or (
                    "Workflow cancelled"
                    if status is WorkflowStatus.CANCELLED
                    else "Workflow stopped"
                )
            )[:MAX_SUMMARY_LENGTH]
            completion = Item(
                thread_id=run.thread_id,
                turn_id=run.turn_id,
                ordinal=items.next_ordinal(run.turn_id),
                kind=ItemKind.COMPLETION,
                status=ItemStatus.COMPLETED
                if status is WorkflowStatus.COMPLETED
                else ItemStatus.FAILED,
                summary=summary,
                payload={
                    "workflowRunId": run.id,
                    "status": status.value,
                    "errorCode": terminal.error_code,
                },
                created_at=now,
                updated_at=now,
            )
            items.add(completion)
            resolved_turn_status = turn_status or (
                TurnStatus.COMPLETED
                if status is WorkflowStatus.COMPLETED
                else TurnStatus.INTERRUPTED
                if status is WorkflowStatus.CANCELLED
                else TurnStatus.FAILED
            )
            terminal_turn = replace(
                turn,
                status=resolved_turn_status,
                stop_reason=turn_stop_reason or status.value,
                error_code=terminal.error_code
                if resolved_turn_status is TurnStatus.FAILED
                else None,
                error_message=terminal.error_message
                if resolved_turn_status is TurnStatus.FAILED
                else None,
                home_worker_id=None,
                completed_at=now,
            )
            turns.update(terminal_turn)
            threads = ThreadRepository(connection)
            thread = threads.get(run.thread_id)
            if thread is None:
                raise ThreadNotFoundError(f"thread not found: {run.thread_id}")
            next_queued = turns.next_queued_for_thread(run.thread_id)
            settled_thread = replace(
                thread,
                status=(
                    ThreadStatus.RUNNING
                    if next_queued is not None
                    else ThreadStatus.FAILED
                    if status is WorkflowStatus.FAILED
                    else ThreadStatus.IDLE
                ),
                updated_at=now,
            )
            threads.update(settled_thread)
            events.extend(
                (
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        item_id=completion.id,
                        type="item.created",
                        payload={"item": item_view(completion)},
                    ),
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        type="workflow.completed",
                        payload={"workflow": workflow_view(terminal)},
                    ),
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        type="turn.completed",
                        payload={"turn": turn_view(terminal_turn)},
                    ),
                    event_repo.append(
                        thread_id=run.thread_id,
                        type="thread.status_changed",
                        payload={"thread": thread_view(settled_thread)},
                    ),
                )
            )
        if released_claim:
            assert claim is not None
            assert coordinator is not None
            coordinator.confirm_released(claim)
        elif coordinator is not None:
            coordinator.offer()
        self._publish(events)
        self._persist_workflow_terminal(terminal, summary)
        return terminal


    def _persist_workflow_start(
        self,
        run: WorkflowRun,
        prompt: str,
        workspace: Path,
    ) -> None:
        session = self.session_store.get_session(run.thread_id)
        if session is None:
            raise ThreadNotFoundError(f"session not found: {run.thread_id}")
        task_id = str(run.checkpoint.get("taskId") or run.id)
        attached = self.session_store.attach_task(
            run.thread_id,
            task_id,
            task_kind="paper",
            task_dir=workspace,
            status="running",
            metadata={
                "workflowRunId": run.id,
                "turnId": run.turn_id,
                "attempt": run.attempt,
                "retryOf": run.retry_of,
                "input": run.input,
            },
        )
        if attached is None:
            raise RuntimeError("could not attach workflow to canonical session")
        if not any(
            message.metadata
            and message.metadata.get("workflowRunId") == run.id
            and message.metadata.get("workflowStart") is True
            for message in session.messages
        ):
            stored = self.session_store.append_message(
                run.thread_id,
                "user",
                prompt,
                task_id_ref=task_id,
                metadata={
                    "client": "desktop",
                    "workflowRunId": run.id,
                    "workflowStart": True,
                },
            )
            if stored is None:
                raise RuntimeError("could not persist workflow prompt")


    def _persist_workflow_terminal(
        self,
        run: WorkflowRun,
        summary: str,
    ) -> None:
        task_id = str(run.checkpoint.get("taskId") or run.id)
        updated_task = self.session_store.update_task_status(
            run.thread_id,
            task_id,
            run.status.value,
            metadata={
                "workflowRunId": run.id,
                "attempt": run.attempt,
                "result": run.result,
                "checkpoint": run.checkpoint,
                "errorCode": run.error_code,
                "errorMessage": run.error_message,
            },
        )
        if updated_task is None:
            logging.getLogger(__name__).error(
                "workflow %s completed without canonical task %s",
                run.id,
                task_id,
            )
        session = self.session_store.get_session(run.thread_id)
        if session is None:
            logging.getLogger(__name__).error(
                "workflow %s completed without canonical session %s",
                run.id,
                run.thread_id,
            )
            return
        if any(
            message.metadata
            and message.metadata.get("workflowRunId") == run.id
            and message.metadata.get("workflowTerminal") is True
            for message in session.messages
        ):
            return
        stored = self.session_store.append_message(
            run.thread_id,
            "assistant",
            summary,
            task_id_ref=task_id,
            metadata={
                "client": "desktop",
                "workflowRunId": run.id,
                "workflowTerminal": True,
                "status": run.status.value,
            },
        )
        if stored is None:
            logging.getLogger(__name__).error(
                "workflow %s could not persist its terminal message",
                run.id,
            )


    def _prepare_artifacts(
        self, run: WorkflowRun, outcome: WorkflowOutcome | None
    ) -> tuple[Artifact, ...]:
        if outcome is None:
            return ()
        context = self.workspaces.resolve(run.thread_id)
        artifacts: list[Artifact] = []
        for spec in outcome.artifacts:
            try:
                resolved = spec.path.expanduser().resolve(strict=True)
            except OSError:
                continue
            if not resolved.is_relative_to(context.root):
                continue
            if not (resolved.is_file() or resolved.is_dir()):
                continue
            relative = resolved.relative_to(context.root).as_posix()
            artifacts.append(
                Artifact(
                    thread_id=run.thread_id,
                    turn_id=run.turn_id,
                    workflow_run_id=run.id,
                    kind=spec.kind[:100] or "artifact",
                    name=spec.name[:500] or resolved.name,
                    media_type=spec.media_type[:200] or "application/octet-stream",
                    storage_path=relative,
                    byte_size=resolved.stat().st_size if resolved.is_file() else None,
                    metadata=_bounded_json(spec.metadata, "artifact metadata"),
                )
            )
        return tuple(artifacts)


    def _publish(self, events: list[DomainEvent]) -> None:
        for event in events:
            self.broker.publish(event)


    @staticmethod
    def _wake_interaction_waiter(future: asyncio.Future[None]) -> None:
        if not future.done():
            future.set_result(None)


def _bounded_json(value: JsonObject, name: str) -> JsonObject:
    validate_json_object(value, name)
    import json

    if len(json.dumps(value, ensure_ascii=False)) > 64 * 1024:
        raise InvalidArgumentError(f"{name} exceeds 64 KiB")
    return dict(value)


def _interaction_matches_claim(
    interaction: dict[str, Any],
    claim: ResourceClaim,
) -> bool:
    turn_epoch = interaction.get("turnEpoch")
    return bool(
        interaction.get("workerId") == claim.worker_id
        and not isinstance(turn_epoch, bool)
        and isinstance(turn_epoch, int)
        and turn_epoch == claim.turn_epoch
    )
