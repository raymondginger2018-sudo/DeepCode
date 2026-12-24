"""Durable Paper2Code orchestration shared by every product frontend."""

from __future__ import annotations

from .workflow_service_ops import WorkflowServiceOps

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

SUPPORTED_KINDS = frozenset({"paper2code"})
SUPPORTED_SOURCE_TYPES = frozenset({"local", "url", "repository", "requirement"})
MAX_SOURCE_LENGTH = 16_384
MAX_SUMMARY_LENGTH = 4_000
MAX_PREVIEW_BYTES = 128 * 1024
DEFAULT_INTERACTION_POLL_SECONDS = 0.2


@dataclass(frozen=True, slots=True)
class WorkflowSnapshot:
    run: WorkflowRun
    turn: Turn
    items: tuple[Item, ...]
    artifacts: tuple[Artifact, ...]


@dataclass(frozen=True, slots=True)
class ArtifactContent:
    artifact: Artifact
    content: str | None
    truncated: bool
    directory: bool


@dataclass(slots=True)
class _InteractionWaiter:
    interaction_id: str
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[None]


class WorkflowService(WorkflowServiceOps):
    """Own workflow lifecycle, checkpoints, interactions, and artifacts."""

    def __init__(
        self,
        database: Database,
        broker: EventBroker,
        workspaces: WorkspaceService,
        registry: ExecutionRegistry,
        *,
        session_store: SessionStore,
        runner: WorkflowRunner | None = None,
        llm_configuration: LLMConfigurationService | None = None,
        interaction_poll_seconds: float = DEFAULT_INTERACTION_POLL_SECONDS,
    ) -> None:
        if interaction_poll_seconds <= 0:
            raise ValueError("interaction_poll_seconds must be positive")
        self.database = database
        self.broker = broker
        self.workspaces = workspaces
        self.registry = registry
        self.session_store = session_store
        self.runner = runner or DefaultWorkflowRunner()
        self.llm_configuration = llm_configuration or LLMConfigurationService()
        self.interaction_poll_seconds = interaction_poll_seconds
        self._execution_coordinator: ExecutionCoordinator | None = None
        self._interaction_lock = threading.RLock()
        self._interactions: dict[str, _InteractionWaiter] = {}

    def configure_execution_coordinator(
        self,
        coordinator: ExecutionCoordinator,
    ) -> None:
        """Attach the shared claim/fencing owner before accepting work."""

        if (
            self._execution_coordinator is not None
            and self._execution_coordinator is not coordinator
        ):
            raise RuntimeError("workflow execution coordinator is already configured")
        self._execution_coordinator = coordinator

    def start(
        self,
        thread_id: str,
        *,
        kind: str,
        source_type: str,
        source: str,
        options: JsonObject | None = None,
    ) -> WorkflowSnapshot:
        return self._start(
            thread_id,
            kind=kind,
            source_type=source_type,
            source=source,
            options=options or {},
        )

    def retry(self, run_id: str) -> WorkflowSnapshot:
        previous = self.read(run_id).run
        if previous.status not in {
            WorkflowStatus.FAILED,
            WorkflowStatus.CANCELLED,
        }:
            raise ConflictError("only failed or cancelled workflows can be retried")
        return self._start(
            previous.thread_id,
            kind=previous.kind,
            source_type=str(previous.input.get("sourceType", "")),
            source=str(previous.input.get("source", "")),
            options=_require_object(previous.input.get("options", {}), "options"),
            retry_of=previous,
        )

    def read(self, run_id: str) -> WorkflowSnapshot:
        with self.database.read() as connection:
            run = WorkflowRepository(connection).get(run_id)
            if run is None:
                raise WorkflowNotFoundError(f"workflow not found: {run_id}")
            turn = TurnRepository(connection).get(run.turn_id)
            if turn is None:
                raise ConflictError("workflow turn is missing")
            items = ItemRepository(connection).list_for_turn(run.turn_id)
            artifacts = ArtifactRepository(connection).list_for_workflow(run.id)
        return WorkflowSnapshot(run, turn, tuple(items), tuple(artifacts))

    def list_for_thread(self, thread_id: str) -> tuple[WorkflowRun, ...]:
        self.workspaces.resolve(thread_id)
        with self.database.read() as connection:
            runs = WorkflowRepository(connection).list_for_thread(thread_id)
        return tuple(runs)

    def list_artifacts(self, thread_id: str) -> tuple[Artifact, ...]:
        self.workspaces.resolve(thread_id)
        with self.database.read() as connection:
            artifacts = ArtifactRepository(connection).list_for_thread(thread_id)
        return tuple(artifacts)

    def read_artifact(
        self, artifact_id: str, *, max_bytes: int = MAX_PREVIEW_BYTES
    ) -> ArtifactContent:
        if not 1 <= max_bytes <= MAX_PREVIEW_BYTES:
            raise InvalidArgumentError(
                f"maxBytes must be between 1 and {MAX_PREVIEW_BYTES}"
            )
        with self.database.read() as connection:
            artifact = ArtifactRepository(connection).get(artifact_id)
        if artifact is None:
            raise ArtifactNotFoundError(f"artifact not found: {artifact_id}")
        context = self.workspaces.resolve(artifact.thread_id)
        path = self.workspaces.path(context, artifact.storage_path)
        if path.is_dir():
            return ArtifactContent(artifact, None, False, True)
        if not path.is_file():
            raise ArtifactNotFoundError("artifact is no longer a regular file")
        if not _is_text_artifact(artifact, path):
            return ArtifactContent(artifact, None, False, False)
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
        truncated = len(raw) > max_bytes
        return ArtifactContent(
            artifact,
            raw[:max_bytes].decode("utf-8", errors="replace"),
            truncated,
            False,
        )

    def interrupt(self, run_id: str) -> tuple[bool, WorkflowRun]:
        snapshot = self.read(run_id)
        run = snapshot.run
        turn = snapshot.turn
        if run.status.is_terminal:
            return False, run
        if turn.status is TurnStatus.QUEUED and turn.execution_owner_id is None:
            try:
                cancelled = self._finish(
                    run.id,
                    status=WorkflowStatus.CANCELLED,
                )
            except TurnWriteConflictError:
                pass
            else:
                return True, cancelled

        requested = self._request_cancellation(turn.id)
        if requested.status.is_terminal:
            return False, self.read(run_id).run
        accepted = self.registry.interrupt(turn.id)
        if not accepted and requested.execution_owner_id is not None:
            accepted = True
        coordinator = self._execution_coordinator
        if coordinator is not None:
            coordinator.offer()
        if not accepted:
            return False, self.read(run_id).run
        return True, self.read(run_id).run

    def respond(
        self,
        run_id: str,
        *,
        interaction_id: str,
        response: JsonObject,
    ) -> WorkflowRun:
        """Resolve a durable interaction from any application process."""

        clean_response = _bounded_json(response, "response")
        events: list[DomainEvent] = []
        with self.database.transaction() as connection:
            runs = WorkflowRepository(connection)
            run = runs.get(run_id)
            if run is None:
                raise WorkflowNotFoundError(f"workflow not found: {run_id}")
            interaction = run.checkpoint.get("interaction")
            if not isinstance(interaction, dict):
                if run.status.is_terminal:
                    raise WorkflowInteractionError(
                        "workflow interaction is no longer active",
                        details={
                            "reason": "terminal",
                            "interactionId": interaction_id,
                        },
                    )
                last_interaction = run.checkpoint.get("lastInteraction")
                if (
                    isinstance(last_interaction, dict)
                    and last_interaction.get("id") == interaction_id
                ):
                    raise WorkflowInteractionError(
                        "workflow interaction is already resolved",
                        details={
                            "reason": "already_resolved",
                            "interactionId": interaction_id,
                        },
                    )
                raise WorkflowInteractionError(
                    "workflow interaction is no longer active",
                    details={
                        "reason": "stale",
                        "interactionId": interaction_id,
                    },
                )
            if interaction.get("id") != interaction_id:
                raise WorkflowInteractionError(
                    "workflow interaction is stale",
                    details={
                        "reason": "stale",
                        "interactionId": interaction_id,
                        "activeInteractionId": interaction.get("id"),
                    },
                )
            if run.status is not WorkflowStatus.WAITING:
                raise WorkflowInteractionError(
                    "workflow interaction is no longer waiting",
                    details={
                        "reason": "expired",
                        "interactionId": interaction_id,
                    },
                )
            turns = TurnRepository(connection)
            turn = turns.get(run.turn_id)
            if turn is None:
                raise ConflictError("workflow turn is missing")
            if (
                turn.executor is not TurnExecutor.WORKFLOW
                or turn.status is not TurnStatus.WAITING_APPROVAL
            ):
                raise WorkflowInteractionError(
                    "workflow interaction has expired",
                    details={
                        "reason": "expired",
                        "interactionId": interaction_id,
                    },
                )
            if turn.cancel_requested_at is not None:
                raise WorkflowInteractionError(
                    "workflow interaction cannot be resolved after cancellation",
                    details={
                        "reason": "cancel_requested",
                        "interactionId": interaction_id,
                    },
                )
            claim = RuntimeCoordinationRepository(connection).current_claim_for_turn(
                turn.id
            )
            if claim is None or not _interaction_matches_claim(
                interaction,
                claim,
            ):
                raise WorkflowInteractionError(
                    "workflow interaction execution claim is stale",
                    details={
                        "reason": "claim_stale",
                        "interactionId": interaction_id,
                    },
                )
            now = utc_now()
            checkpoint = dict(run.checkpoint)
            checkpoint.pop("interaction", None)
            checkpoint["lastInteraction"] = {
                "id": interaction_id,
                "response": clean_response,
                "workerId": claim.worker_id,
                "turnEpoch": claim.turn_epoch,
            }
            resumed = replace(
                run,
                status=WorkflowStatus.RUNNING,
                checkpoint=checkpoint,
                updated_at=now,
            )
            if not runs.update_if_current(resumed, expected=run):
                raise WorkflowInteractionError(
                    "workflow interaction changed before response",
                    details={
                        "reason": "concurrent_update",
                        "interactionId": interaction_id,
                    },
                )
            resumed_turn = replace(turn, status=TurnStatus.RUNNING)
            turns.update(resumed_turn)
            threads = ThreadRepository(connection)
            thread = threads.get(run.thread_id)
            if thread is None:
                raise ThreadNotFoundError(f"thread not found: {run.thread_id}")
            resumed_thread = replace(
                thread, status=ThreadStatus.RUNNING, updated_at=now
            )
            threads.update(resumed_thread)
            item_id = interaction.get("itemId")
            items = ItemRepository(connection)
            item = items.get(str(item_id)) if item_id else None
            if item is None or item.status is not ItemStatus.PENDING:
                raise WorkflowInteractionError(
                    "workflow interaction item is no longer pending",
                    details={
                        "reason": "expired",
                        "interactionId": interaction_id,
                    },
                )
            event_repo = EventRepository(connection)
            answered = replace(
                item,
                status=ItemStatus.COMPLETED,
                payload={**item.payload, "response": clean_response},
                updated_at=now,
            )
            items.update(answered)
            events.append(
                event_repo.append(
                    thread_id=run.thread_id,
                    turn_id=run.turn_id,
                    item_id=answered.id,
                    type="item.updated",
                    payload={"item": item_view(answered)},
                )
            )
            events.extend(
                (
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        type="workflow.updated",
                        payload={"workflow": workflow_view(resumed)},
                    ),
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        type="turn.updated",
                        payload={"turn": turn_view(resumed_turn)},
                    ),
                    event_repo.append(
                        thread_id=run.thread_id,
                        type="thread.status_changed",
                        payload={"thread": thread_view(resumed_thread)},
                    ),
                )
            )
        self._publish(events)
        with self._interaction_lock:
            waiter = self._interactions.get(run_id)
        if waiter is not None and waiter.interaction_id == interaction_id:
            try:
                waiter.loop.call_soon_threadsafe(
                    self._wake_interaction_waiter,
                    waiter.future,
                )
            except RuntimeError:
                # The durable response already committed.  A concurrently
                # closing owner loop simply does not receive the latency hint.
                pass
        return resumed

    def recover_incomplete(self) -> int:
        """Fail closed on restart while preserving a checkpoint for explicit retry."""

        with self.database.read() as connection:
            run_ids = [
                run.id
                for run in WorkflowRepository(connection).list_incomplete()
                if (
                    (turn := TurnRepository(connection).get(run.turn_id)) is not None
                    and turn.executor is TurnExecutor.WORKFLOW
                    and turn.execution_owner_id is None
                )
            ]
        for run_id in run_ids:
            self._finish(
                run_id,
                status=WorkflowStatus.FAILED,
                error_code="WORKFLOW_INTERRUPTED",
                error_message="workflow interrupted by application restart",
                checkpoint_patch={"resumable": True},
                turn_status=TurnStatus.INTERRUPTED,
                turn_stop_reason="application_restarted",
            )
        return len(run_ids)

    def start_claimed_execution(self, dispatch: ExecutionDispatch) -> None:
        """Start one Workflow only after its typed Turn claim is durable."""

        coordinator = self._require_execution_coordinator()
        if dispatch.executor is not TurnExecutor.WORKFLOW:
            raise TurnWriteConflictError(
                f"Workflow handler received {dispatch.executor.value} Turn "
                f"{dispatch.turn_id}"
            )
        if dispatch.claim.worker_id != coordinator.worker_id:
            raise TurnWriteConflictError(
                f"Workflow claim belongs to another worker: {dispatch.turn_id}"
            )
        with self.database.read() as connection:
            run = WorkflowRepository(connection).get_for_turn(dispatch.turn_id)
        if run is None:
            raise WorkflowNotFoundError(
                f"workflow for Turn not found: {dispatch.turn_id}"
            )
        workspace = self.workspaces.resolve(
            run.thread_id,
            require_trusted=True,
        ).root
        self.registry.start(
            dispatch.turn_id,
            lambda: self._execute(
                run.id,
                workspace,
                claim=dispatch.claim,
            ),
            on_cancelled_before_start=lambda: self._finish(
                run.id,
                status=WorkflowStatus.CANCELLED,
                claim=dispatch.claim,
            ),
        )

    def fail_claimed_start(
        self,
        dispatch: ExecutionDispatch,
        error: Exception,
    ) -> None:
        """Fail closed when the shared runtime rejects an admitted Workflow."""

        with self.database.read() as connection:
            run = WorkflowRepository(connection).get_for_turn(dispatch.turn_id)
        if run is None:
            raise WorkflowNotFoundError(
                f"workflow for Turn not found: {dispatch.turn_id}"
            )
        self._finish(
            run.id,
            status=WorkflowStatus.FAILED,
            error_code="SCHEDULER_ERROR",
            error_message=str(error),
            claim=dispatch.claim,
        )

    def cancel_claimed_execution(self, claim: ResourceClaim) -> None:
        """Deliver cancellation only inside the Workflow claim-owning process."""

        coordinator = self._require_execution_coordinator()
        if claim.worker_id != coordinator.worker_id or claim.turn_id is None:
            raise TurnWriteConflictError("cancellation claim belongs to another worker")
        if self.registry.interrupt(claim.turn_id):
            return
        with self.database.read() as connection:
            turn = TurnRepository(connection).get(claim.turn_id)
            run = WorkflowRepository(connection).get_for_turn(claim.turn_id)
        if turn is None:
            raise ConflictError("workflow turn is missing")
        if run is None:
            raise WorkflowNotFoundError(f"workflow for Turn not found: {claim.turn_id}")
        if turn.status.is_terminal:
            return
        if turn.status is TurnStatus.QUEUED:
            self._finish(
                run.id,
                status=WorkflowStatus.CANCELLED,
                claim=claim,
            )
            return
        raise ConflictError(
            "claim-owning runtime could not interrupt an executing Workflow",
            details={"turnId": claim.turn_id, "status": turn.status.value},
        )

    def recover_orphaned_execution(self, orphan: OrphanedExecution) -> None:
        """Fail dead-worker Workflow execution without replaying mutations."""

        if orphan.executor is not TurnExecutor.WORKFLOW:
            raise ValueError(f"Workflow handler cannot recover {orphan.executor.value}")
        with self.database.read() as connection:
            run = WorkflowRepository(connection).get_for_turn(orphan.turn_id)
        if run is None:
            raise WorkflowNotFoundError(
                f"workflow for Turn not found: {orphan.turn_id}"
            )
        self._finish(
            run.id,
            status=WorkflowStatus.FAILED,
            error_code="WORKFLOW_INTERRUPTED",
            error_message="workflow interrupted after its worker crashed",
            checkpoint_patch={"resumable": True},
            turn_status=TurnStatus.INTERRUPTED,
            turn_stop_reason="worker_crashed",
            claim=orphan.claim,
        )

    def interrupt_unclaimed_queued_for_worker(self, worker_id: str) -> int:
        """Settle this closing worker's queued Workflow Turns."""

        with self.database.read() as connection:
            run_ids = [
                str(row["run_id"])
                for row in connection.execute(
                    "SELECT workflow_runs.id AS run_id "
                    "FROM workflow_runs "
                    "JOIN turns ON turns.id = workflow_runs.turn_id "
                    "WHERE turns.executor = ? AND turns.status = 'queued' "
                    "AND turns.execution_owner_id IS NULL "
                    "AND turns.home_worker_id = ? "
                    "ORDER BY turns.enqueued_at, turns.thread_id, "
                    "turns.ordinal, turns.id",
                    (TurnExecutor.WORKFLOW.value, worker_id),
                ).fetchall()
            ]
        for run_id in run_ids:
            self._finish(
                run_id,
                status=WorkflowStatus.CANCELLED,
                turn_stop_reason="application_closed",
            )
        return len(run_ids)

    def _request_cancellation(self, turn_id: str) -> Turn:
        events: tuple[DomainEvent, ...] = ()
        with self.database.transaction() as connection:
            turns = TurnRepository(connection)
            turn = turns.get(turn_id)
            if turn is None:
                raise ConflictError("workflow turn is missing")
            if turn.executor is not TurnExecutor.WORKFLOW:
                raise TurnWriteConflictError(
                    f"Turn is not owned by the Workflow executor: {turn.id}"
                )
            if turn.status.is_terminal or turn.cancel_requested_at is not None:
                return turn
            requested = replace(turn, cancel_requested_at=utc_now())
            turns.update(requested)
            event = EventRepository(connection).append(
                thread_id=turn.thread_id,
                turn_id=turn.id,
                type="turn.cancel_requested",
                payload={"turnId": turn.id},
            )
            events = (event,)
        self._publish(list(events))
        return requested

    def _submitting_worker_id(self) -> str:
        coordinator = self._require_execution_coordinator()
        worker = coordinator.worker
        if worker is None:
            raise RuntimeError("execution coordinator is not started")
        return worker.id

    def _require_execution_coordinator(self) -> ExecutionCoordinator:
        coordinator = self._execution_coordinator
        if coordinator is None:
            raise RuntimeError("workflow execution coordinator is not configured")
        return coordinator

    def _start(
        self,
        thread_id: str,
        *,
        kind: str,
        source_type: str,
        source: str,
        options: JsonObject,
        retry_of: WorkflowRun | None = None,
    ) -> WorkflowSnapshot:
        clean_kind, clean_source_type, clean_source, clean_options = _validate_input(
            kind, source_type, source, options
        )
        submitting_worker_id = self._submitting_worker_id()
        context = self.workspaces.resolve(thread_id, require_trusted=True)
        # A runner may refuse up front (Paper2Code does without its MCP
        # servers), before there is a run and turn to leave behind failed.
        preflight = getattr(self.runner, "preflight", None)
        if preflight is not None:
            preflight(
                load_config_for_workspace(context.root),
                source_type=clean_source_type,
                options=clean_options,
                workspace=context.root,
            )
        if clean_source_type == "local":
            try:
                local_path = Path(clean_source).expanduser().resolve(strict=True)
            except OSError as exc:
                raise InvalidArgumentError(
                    "local workflow source does not exist"
                ) from exc
            if not local_path.is_file():
                raise InvalidArgumentError("local workflow source must be a file")
            clean_source = str(local_path)

        events: list[DomainEvent] = []
        with self.database.transaction() as connection:
            threads = ThreadRepository(connection)
            thread = threads.get(thread_id)
            if thread is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            project = ProjectRepository(connection).get(thread.project_id)
            if project is None or project.trust_state is not TrustState.TRUSTED:
                raise ProjectNotTrustedError(
                    "project must remain trusted for workflow execution"
                )
            if thread.status is ThreadStatus.ARCHIVED:
                raise ConflictError("cannot start a workflow in an archived thread")
            selection = ExecutionSelection(
                connection_id=thread.connection_id,
                model_id=thread.model,
                reasoning_effort=thread.reasoning_effort,
                context_window=thread.context_window,
            )
            phase_profiles = self.llm_configuration.resolve_phases(
                context.root,
                selection,
                phases=("planning", "implementation"),
            )
            turns = TurnRepository(connection)
            active = turns.active_for_thread(thread_id)
            if active is not None:
                raise TurnAlreadyRunningError(
                    f"thread already has an active turn: {active.id}"
                )
            if WorkflowRepository(connection).active_for_thread(thread_id) is not None:
                raise ConflictError("thread already has an active workflow")
            prompt = _workflow_prompt(clean_source_type, clean_source)
            turn = Turn(
                thread_id=thread_id,
                ordinal=turns.next_ordinal(thread_id),
                prompt=prompt,
                executor=TurnExecutor.WORKFLOW,
                execution_profile=phase_profiles["implementation"],
            )
            turns.add(turn)
            runs = WorkflowRepository(connection)
            run = WorkflowRun(
                thread_id=thread_id,
                turn_id=turn.id,
                kind=clean_kind,
                input={
                    "sourceType": clean_source_type,
                    "source": clean_source,
                    "options": clean_options,
                    "executionProfiles": {
                        phase: profile.to_dict()
                        for phase, profile in phase_profiles.items()
                    },
                },
                attempt=(retry_of.attempt + 1) if retry_of else 1,
                retry_of=retry_of.id if retry_of else None,
                checkpoint=dict(retry_of.checkpoint) if retry_of else {},
            )
            checkpoint = dict(run.checkpoint)
            checkpoint["taskId"] = str(checkpoint.get("taskId") or run.id)
            checkpoint.pop("interaction", None)
            checkpoint.pop("resumable", None)
            run = replace(run, checkpoint=checkpoint)
            runs.add(run)
            now = utc_now()
            items = ItemRepository(connection)
            user_item = Item(
                thread_id=thread_id,
                turn_id=turn.id,
                ordinal=items.next_ordinal(turn.id),
                kind=ItemKind.USER_MESSAGE,
                status=ItemStatus.COMPLETED,
                summary=prompt[:160],
                payload={
                    "text": prompt,
                    "workflowRunId": run.id,
                    "executionProfiles": {
                        phase: profile.to_dict()
                        for phase, profile in phase_profiles.items()
                    },
                },
                created_at=now,
                updated_at=now,
            )
            items.add(user_item)
            running_thread = replace(
                thread, status=ThreadStatus.RUNNING, updated_at=now
            )
            threads.update(running_thread)
            event_repo = EventRepository(connection)
            events.extend(
                (
                    event_repo.append(
                        thread_id=thread_id,
                        turn_id=turn.id,
                        type="turn.queued",
                        payload={"turn": turn_view(turn)},
                    ),
                    event_repo.append(
                        thread_id=thread_id,
                        turn_id=turn.id,
                        item_id=user_item.id,
                        type="item.created",
                        payload={"item": item_view(user_item)},
                    ),
                    event_repo.append(
                        thread_id=thread_id,
                        turn_id=turn.id,
                        type="workflow.started",
                        payload={"workflow": workflow_view(run)},
                    ),
                    event_repo.append(
                        thread_id=thread_id,
                        type="thread.status_changed",
                        payload={"thread": thread_view(running_thread)},
                    ),
                )
            )
        self._publish(events)
        try:
            self._persist_workflow_start(run, prompt, context.root)
        except Exception as exc:
            self._finish(
                run.id,
                status=WorkflowStatus.FAILED,
                error_code="SESSION_PERSISTENCE_ERROR",
                error_message=str(exc),
            )
            raise
        with self.database.transaction() as connection:
            turns = TurnRepository(connection)
            current_turn = turns.get(turn.id)
            if current_turn is None:
                raise ConflictError("workflow turn is missing")
            if (
                current_turn.status is not TurnStatus.QUEUED
                or current_turn.execution_owner_id is not None
            ):
                raise TurnWriteConflictError(
                    f"Workflow Turn changed before admission: {turn.id}"
                )
            turn = replace(
                current_turn,
                home_worker_id=submitting_worker_id,
            )
            turns.update(turn)
        self._require_execution_coordinator().offer()
        return WorkflowSnapshot(run, turn, (user_item,), ())

    async def _execute(
        self,
        run_id: str,
        workspace: Path,
        *,
        claim: ResourceClaim,
    ) -> None:
        try:
            run = self._mark_running(run_id, claim=claim)
            source_type = str(run.input["sourceType"])
            source = str(run.input["source"])
            options = _require_object(run.input.get("options", {}), "options")
            request = WorkflowExecutionRequest(
                run_id=run.id,
                kind=run.kind,
                source_type=source_type,
                source=source,
                options=options,
                workspace=workspace,
                checkpoint=run.checkpoint,
            )
            runtime = DeepCodeRuntime(
                load_config_for_workspace(workspace),
                credential_store=self.llm_configuration.credentials,
                phase_execution_profiles=_execution_profiles(run.input),
                config_loader=lambda: load_config_for_workspace(workspace),
            )
            try:
                with use_runtime(runtime):
                    outcome = await self.runner.run(
                        request,
                        WorkflowCallbacks(
                            progress=lambda stage, current, total, message, metadata: (
                                self._progress(
                                    run.id,
                                    stage=stage,
                                    current=current,
                                    total=total,
                                    message=message,
                                    metadata=metadata,
                                )
                            ),
                            interact=lambda interaction: self._interact(
                                run.id,
                                interaction,
                                claim=claim,
                            ),
                        ),
                    )
            finally:
                await runtime.aclose()
            if outcome.status == "completed":
                self._finish(
                    run.id,
                    status=WorkflowStatus.COMPLETED,
                    outcome=outcome,
                    claim=claim,
                )
            elif outcome.status == "cancelled":
                self._finish(
                    run.id,
                    status=WorkflowStatus.CANCELLED,
                    outcome=outcome,
                    claim=claim,
                )
            else:
                self._finish(
                    run.id,
                    status=WorkflowStatus.FAILED,
                    outcome=outcome,
                    error_code="WORKFLOW_INCOMPLETE",
                    error_message=outcome.summary,
                    checkpoint_patch={"resumable": True},
                    claim=claim,
                )
        except asyncio.CancelledError:
            self._finish(
                run_id,
                status=WorkflowStatus.CANCELLED,
                claim=claim,
            )
            raise
        except Exception as exc:  # noqa: BLE001 - durable failure boundary
            self._finish(
                run_id,
                status=WorkflowStatus.FAILED,
                error_code="WORKFLOW_EXECUTION_ERROR",
                error_message=f"{type(exc).__name__}: {exc}",
                checkpoint_patch={"resumable": True},
                claim=claim,
            )
        finally:
            with self._interaction_lock:
                current = self._interactions.get(run_id)
                if current is not None:
                    self._interactions.pop(run_id, None)

    def _mark_running(
        self,
        run_id: str,
        *,
        claim: ResourceClaim,
    ) -> WorkflowRun:
        events: list[DomainEvent] = []
        with self.database.transaction() as connection:
            runs = WorkflowRepository(connection)
            run = runs.get(run_id)
            if run is None:
                raise WorkflowNotFoundError(f"workflow not found: {run_id}")
            if run.status.is_terminal:
                raise ConflictError("workflow became terminal before execution")
            now = utc_now()
            running = replace(
                run,
                status=WorkflowStatus.RUNNING,
                started_at=run.started_at or now,
                updated_at=now,
            )
            runs.update(running)
            turns = TurnRepository(connection)
            turn = turns.get(run.turn_id)
            if turn is None:
                raise ConflictError("workflow turn is missing")
            if turn.executor is not TurnExecutor.WORKFLOW:
                raise TurnWriteConflictError(
                    f"Turn is not owned by the Workflow executor: {turn.id}"
                )
            if turn.status is not TurnStatus.QUEUED:
                raise ConflictError("only a queued Workflow Turn can begin execution")
            if claim.turn_id != turn.id:
                raise TurnWriteConflictError(
                    f"claim does not belong to Workflow Turn: {turn.id}"
                )
            if not RuntimeCoordinationRepository(connection).claim_is_current(claim):
                raise TurnWriteConflictError(
                    f"Workflow execution fence is stale: {turn.id}"
                )
            running_turn = replace(
                turn,
                status=TurnStatus.RUNNING,
                started_at=turn.started_at or now,
            )
            turns.update(running_turn)
            event_repo = EventRepository(connection)
            events.extend(
                (
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        type="workflow.updated",
                        payload={"workflow": workflow_view(running)},
                    ),
                    event_repo.append(
                        thread_id=run.thread_id,
                        turn_id=run.turn_id,
                        type="turn.updated",
                        payload={"turn": turn_view(running_turn)},
                    ),
                )
            )
        self._publish(events)
        return running











def _execution_profiles(value: JsonObject) -> dict[str, ExecutionProfile]:
    """Decode profiles captured at admission; legacy runs fall back to config."""

    raw = value.get("executionProfiles")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise InvalidArgumentError("workflow executionProfiles must be an object")
    profiles: dict[str, ExecutionProfile] = {}
    for phase in ("planning", "implementation"):
        profile = ExecutionProfile.from_dict(raw.get(phase))
        if profile is None:
            raise InvalidArgumentError(
                f"workflow execution profile for {phase} is invalid"
            )
        profiles[phase] = profile
    return profiles


def _validate_input(
    kind: str, source_type: str, source: str, options: JsonObject
) -> tuple[str, str, str, JsonObject]:
    clean_kind = kind.strip().lower()
    if clean_kind not in SUPPORTED_KINDS:
        raise InvalidArgumentError(f"unsupported workflow kind: {kind}")
    clean_source_type = source_type.strip().lower()
    if clean_source_type not in SUPPORTED_SOURCE_TYPES:
        raise InvalidArgumentError(f"unsupported workflow source type: {source_type}")
    clean_source = source.strip()
    if not clean_source or len(clean_source) > MAX_SOURCE_LENGTH:
        raise InvalidArgumentError(
            f"workflow source must be between 1 and {MAX_SOURCE_LENGTH} characters"
        )
    if clean_source_type == "url":
        parsed = urlsplit(clean_source)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise InvalidArgumentError("workflow URL must use HTTP or HTTPS")
        if parsed.username or parsed.password:
            raise InvalidArgumentError("workflow URL must not contain credentials")
    clean_options = _bounded_json(options, "options")
    allowed = {"enableIndexing", "planReview"}
    unknown = set(clean_options) - allowed
    if unknown:
        raise InvalidArgumentError(
            f"unsupported workflow option(s): {', '.join(sorted(unknown))}"
        )
    for key, value in clean_options.items():
        if not isinstance(value, bool):
            raise InvalidArgumentError(f"workflow option {key} must be boolean")
    return clean_kind, clean_source_type, clean_source, clean_options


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


def _require_object(value: Any, name: str) -> JsonObject:
    if not isinstance(value, dict):
        raise InvalidArgumentError(f"{name} must be an object")
    return value


def _bounded_json(value: JsonObject, name: str) -> JsonObject:
    validate_json_object(value, name)
    import json

    if len(json.dumps(value, ensure_ascii=False)) > 64 * 1024:
        raise InvalidArgumentError(f"{name} exceeds 64 KiB")
    return dict(value)


def _workflow_prompt(source_type: str, source: str) -> str:
    display = Path(source).name if source_type == "local" else source
    return f"Run Paper2Code from {source_type}: {display}"[:2_000]


def _is_text_artifact(artifact: Artifact, path: Path) -> bool:
    if artifact.media_type.startswith("text/"):
        return True
    return path.suffix.lower() in {
        ".md",
        ".txt",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".py",
        ".rs",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".css",
        ".html",
    }

# Late-bind module globals into the mixin module so inherited methods resolve
# helpers/constants defined anywhere in this module.
import sys as _sys
from . import workflow_service_ops as _ops_mod
for _k, _v in list(globals().items()):
    if _k not in _ops_mod.__dict__:
        _ops_mod.__dict__[_k] = _v
