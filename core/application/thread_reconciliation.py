"""Thread projection reconciliation mixin for ThreadService."""

from __future__ import annotations

from __future__ import annotations

import logging
import sqlite3
from dataclasses import replace
from pathlib import Path

from core.agent_presets import (
    AgentPresetSnapshot,
    normalize_tool_name,
)
from core.application.errors import (
    InvalidArgumentError,
)
from core.application.views import item_view, thread_view, turn_view, workflow_view
from core.domain.common import new_id
from core.domain.event import DomainEvent
from core.domain.execution_profile import (
    ExecutionProfile,
)
from core.domain.item import Item, ItemKind, ItemStatus
from core.domain.message_provenance import TurnInputSource
from core.domain.thread import Thread, ThreadStatus
from core.domain.turn import Turn, TurnExecutor, TurnStatus
from core.domain.workflow import WorkflowRun, WorkflowStatus
from core.agent_runtime.tools.model_notes import before_hook_context
from core.events.session import display_preview
from core.persistence.automation_repository import AutomationRepository
from core.persistence.event_repository import EventRepository
from core.persistence.execution_repository import ItemRepository, TurnRepository
from core.persistence.legacy_import_repository import LegacyImportRepository
from core.persistence.project_repository import ProjectRepository
from core.persistence.thread_repository import ThreadRepository
from core.persistence.workflow_repository import WorkflowRepository
from core.sessions import Session, SessionMessage
from core.sessions.transcript import (
    is_compaction_checkpoint as _is_compaction_checkpoint,
    is_context_note,
)

logger = logging.getLogger(__name__)

from core.application.thread_types import (
    _ProjectScope,
)


# Claude Code headless flags: ``--append-system-prompt``,
# ``--allowedTools`` and ``--disallowedTools`` narrow one Session. They ride
# the existing by-value preset snapshot (resolved composition persisted in the
# Session), so no extra runtime plumbing is needed: the adapter already
# applies the snapshot's prompt and tool filter.
_CLI_SYSTEM_PROMPT_CHAR_LIMIT = 200_000
_CLI_TOOL_LIMIT = 500


def _normalize_cli_tools(names: tuple[str, ...] | None) -> tuple[str, ...] | None:
    if not names:
        return None
    if len(names) > _CLI_TOOL_LIMIT:
        raise InvalidArgumentError(
            f"tool list may contain at most {_CLI_TOOL_LIMIT} entries"
        )
    normalized: list[str] = []
    for value in names:
        name = normalize_tool_name(str(value))
        if not name:
            continue
        if len(name) > 128:
            raise InvalidArgumentError("tool names must be at most 128 characters")
        if name not in normalized:
            normalized.append(name)
    return tuple(normalized) or None


def _apply_cli_composition(
    base: AgentPresetSnapshot | None,
    append_system_prompt: str | None,
    allowed_tools: tuple[str, ...] | None,
    disallowed_tools: tuple[str, ...] | None,
) -> AgentPresetSnapshot | None:
    """Fold CLI overrides onto the Session's resolved preset snapshot.

    ``--allowedTools`` intersects an existing allowlist (a CLI choice can only
    narrow), ``--disallowedTools`` unions into the denylist, and
    ``--append-system-prompt`` extends whatever system prompt the Session
    already composes. With no preset, a bare ``cli`` snapshot is created.
    """
    if (
        append_system_prompt is None
        and allowed_tools is None
        and disallowed_tools is None
    ):
        return base
    resolved = base if base is not None else AgentPresetSnapshot(id="cli")
    prompt = resolved.prompt
    if append_system_prompt:
        prompt = (
            f"{prompt}\n\n{append_system_prompt}" if prompt else append_system_prompt
        )
    tools = resolved.tools
    if allowed_tools is not None:
        if tools is None:
            tools = allowed_tools
        else:
            permitted = frozenset(allowed_tools)
            tools = tuple(name for name in tools if name in permitted)
    existing_denied = tuple(resolved.disallowed_tools or ())
    merged_denied = existing_denied + tuple(
        name for name in (disallowed_tools or ()) if name not in existing_denied
    )
    return AgentPresetSnapshot(
        id=resolved.id,
        prompt=prompt,
        prompt_mode=resolved.prompt_mode,
        tools=tools,
        disallowed_tools=merged_denied or None,
        allow_spawn=resolved.allow_spawn,
    )


def _visible_conversation_items(items: list[Item]) -> list[Item]:
    """Match the canonical text conversation, retaining tool-only timeline items.

    An assistant record carrying toolCalls can have no text. Its reconstructed
    item belongs to the timeline, but neither side counts it as spoken text.
    """
    return [item for item in items if str(item.payload.get("text", item.summary))]


def _projected_item_kind(message: SessionMessage) -> ItemKind:
    """The item kind a rebuilt-from-JSONL record should carry.

    Mirrors the live projection's tool families
    (`TurnProjection._kind_for_tool`) so a session rebuilt from the canonical
    file renders the same way as one watched live.
    """
    if message.role == "user":
        return ItemKind.USER_MESSAGE
    if message.role != "tool":
        return ItemKind.ASSISTANT_MESSAGE
    name = str((message.metadata or {}).get("name") or "").lower()
    if name in {"update_plan", "plan"}:
        return ItemKind.PLAN
    if name in {"bash", "exec", "execute_bash", "execute_commands"}:
        return ItemKind.COMMAND_EXECUTION
    if any(token in name for token in ("write", "edit", "apply_patch")):
        return ItemKind.FILE_CHANGE
    return ItemKind.TOOL_CALL


def _projected_item_payload(message: SessionMessage) -> dict[str, object]:
    """Payload matching what the live projection stores for the same kind."""
    if message.role != "tool":
        payload = {"text": message.content, "projectedFromSession": True}
        if message.role == "user":
            # Keep admission receipts when rebuilding disposable SQLite state.
            metadata = message.metadata or {}
            for key in (
                "messageId",
                "requestFingerprint",
                "expectedTurnId",
                "deliveryState",
                "source",
                "delivery",
                "client",
            ):
                if isinstance(metadata.get(key), str):
                    payload[key] = metadata[key]
            if isinstance(retry_of := metadata.get("retryOf"), dict):
                payload["retryOf"] = dict(retry_of)
        return payload
    metadata = message.metadata or {}
    name = str(metadata.get("name") or "tool")
    return {
        "callId": str(metadata.get("toolCallId") or ""),
        "name": name,
        "detail": message.content[:160],
        "activity": None,
        "isError": False,
        # The preview a live Turn stores, made from what the model read: for
        # an output too large to keep inline that is its saved-file notice.
        # Where hook context begins was not recorded, so it is found by mark.
        "resultPreview": display_preview(before_hook_context(message.content)),
        "projectedFromSession": True,
    }


class ThreadReconciliationMixin:
    def _ensure_projection(
        self,
        session: Session,
        *,
        project_hint: str | None = None,
        workspace_override: Path | None = None,
        event_type: str | None = None,
        scope: _ProjectScope | None = None,
    ) -> tuple[Thread, bool]:
        workspace = (
            workspace_override
            or self._workspace_overrides.get(session.session_id)
            or self._workspace_for(session)
        )
        # Nearly every read, list and resume finds the projection current.
        # Reconcile in a read-only snapshot first, so comparing a long Session
        # neither takes nor waits for the write lock. Only when that pass has
        # something to write does it run again, in a write transaction.
        try:
            with self.database.snapshot() as connection:
                projected, _events = self._reconcile_projection(
                    connection,
                    session,
                    workspace=workspace,
                    project_hint=project_hint,
                    event_type=event_type,
                    scope=scope,
                )
            return projected, False
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_READONLY:
                raise
        with self.database.transaction() as connection:
            projected, events = self._reconcile_projection(
                connection,
                session,
                workspace=workspace,
                project_hint=project_hint,
                event_type=event_type,
                scope=scope,
            )
        for event in events:
            self.broker.publish(event)
        return projected, bool(events)

    def _reconcile_projection(
        self,
        connection,
        session: Session,
        *,
        workspace: Path,
        project_hint: str | None,
        event_type: str | None,
        scope: _ProjectScope | None = None,
    ) -> tuple[Thread, list[DomainEvent]]:
        """Repair one Thread's projection from its Session; return its events.

        It must write only what differs: a current projection is recognized
        by this running in a snapshot that refuses writes.
        """
        canonical_created = self._parse_time(session.created_at)
        canonical_updated = self._parse_time(session.updated_at)
        metadata = session.metadata or {}
        mode = self._mode_for(session)
        model = self._model_for(metadata)
        connection_id = self._connection_for(metadata)
        reasoning_effort = self._reasoning_for(metadata)
        context_window = self._context_window_for(metadata)
        access_preset_override = self._access_preset_for(metadata)
        archived = bool(metadata.get("archived"))
        archived_at = (
            self._parse_time(str(metadata.get("archived_at"))) if archived else None
        )
        events: list[DomainEvent] = []

        projects = ProjectRepository(connection)
        project = self._project_for_workspace(
            projects,
            workspace,
            project_hint=project_hint,
            scope=scope,
        )
        threads = ThreadRepository(connection)
        existing = threads.get(session.session_id)
        parent_id = self._parent_for(metadata, threads)
        title = session.title.strip() or f"Session {session.session_id}"

        if existing is None:
            projected = Thread(
                id=session.session_id,
                project_id=project.id,
                parent_thread_id=parent_id,
                title=title,
                mode=mode,
                status=ThreadStatus.ARCHIVED if archived else ThreadStatus.IDLE,
                model=model,
                connection_id=connection_id,
                reasoning_effort=reasoning_effort,
                context_window=context_window,
                access_preset_override=access_preset_override,
                workspace_path=str(workspace),
                created_at=canonical_created,
                updated_at=canonical_updated,
                archived_at=archived_at,
            )
            threads.add(projected)
            event = EventRepository(connection).append(
                thread_id=projected.id,
                type=event_type or "thread.projected",
                payload={"thread": thread_view(projected)},
            )
            events.append(event)
        else:
            status = (
                ThreadStatus.ARCHIVED
                if archived
                else (
                    ThreadStatus.IDLE
                    if existing.status is ThreadStatus.ARCHIVED
                    else existing.status
                )
            )
            # Canonical transcript time drives recency, but projection-only
            # runtime transitions (recovery, approval, worktree state) may
            # legitimately be newer and must never move backwards.
            updated_at = max(existing.updated_at, canonical_updated)
            projected = replace(
                existing,
                project_id=project.id,
                parent_thread_id=parent_id,
                title=title,
                mode=mode,
                status=status,
                model=model,
                connection_id=connection_id,
                reasoning_effort=reasoning_effort,
                context_window=context_window,
                access_preset_override=access_preset_override,
                workspace_path=str(workspace),
                updated_at=updated_at,
                archived_at=archived_at,
            )
            stored = projected
            if not threads.has_context_window:
                # A legacy schema cannot store the context window. Comparing
                # it as a change rewrote every Session-derived Thread on
                # every pass and emitted a thread.reconciled event each time.
                stored = replace(projected, context_window=existing.context_window)
            if stored != existing:
                threads.update(stored)
                event = EventRepository(connection).append(
                    thread_id=projected.id,
                    type=event_type or "thread.reconciled",
                    payload={"thread": thread_view(projected)},
                )
                events.append(event)

        transcript_events = self._reconcile_transcript(
            connection,
            projected,
            session,
        )
        events.extend(transcript_events)
        workflow_events = self._reconcile_session_tasks(
            connection,
            projected,
            session,
        )
        events.extend(workflow_events)

        return projected, events

    def _reconcile_transcript(
        self,
        connection,
        thread: Thread,
        session: Session,
    ) -> list[DomainEvent]:
        """Append missing visible JSONL messages into the disposable timeline."""

        # Two views of the same records. The TRANSCRIPT is what the
        # projected/canonical comparison is defined over — text the user
        # exchanged with the agent, which is what `conversation_for_thread`
        # returns. The TIMELINE additionally carries the tool records Phase 1
        # started persisting, so a session rebuilt from JSONL shows what the
        # agent did and not only what it said. A compaction checkpoint is in
        # neither: it rides a user-role record but is bookkeeping, not
        # conversation.
        timeline = [
            message
            for message in session.messages
            if message.role in {"user", "assistant", "tool"}
            and (message.content or (message.metadata or {}).get("toolCalls"))
            and not is_context_note(message)
            and not _is_compaction_checkpoint(message)
        ]
        items = ItemRepository(connection)
        projected_items = _visible_conversation_items(
            items.conversation_for_thread(thread.id)
        )
        # A Turn this service ran is projected live, and the records it wrote
        # to JSONL carry its id. It is on both sides already, though not in
        # the same order: steering reaches JSONL when it arrives and the
        # Turn's replies when it ends, and what the model said before an
        # interrupt or a failure is only in SQLite. Comparing such a Turn
        # declares a conflict, which stops all later projection, so only the
        # rest is compared.
        ran_here = {item.turn_id for item in projected_items} & {
            (message.metadata or {}).get("turnId") for message in timeline
        }
        timeline = [
            message
            for message in timeline
            if (message.metadata or {}).get("turnId") not in ran_here
        ]
        projected_items = [
            item for item in projected_items if item.turn_id not in ran_here
        ]
        canonical = [
            message
            for message in timeline
            if message.role in {"user", "assistant"} and message.content
        ]
        projected = [
            (
                "user" if item.kind is ItemKind.USER_MESSAGE else "assistant",
                str(item.payload.get("text", item.summary)),
            )
            for item in projected_items
        ]
        canonical_pairs = [(message.role, message.content) for message in canonical]

        if projected == canonical_pairs:
            return []
        if canonical_pairs == projected[: len(canonical_pairs)]:
            # The live SQLite stream may briefly be ahead of JSONL between the
            # assistant event and its canonical append. Never duplicate it.
            return []
        if projected != canonical_pairs[: len(projected)]:
            # Preserve execution artifacts on disagreement. The next explicit
            # rebuild (delete projection DB) still deterministically follows
            # JSONL, while this event makes the conflict diagnosable.
            event_repo = EventRepository(connection)
            if event_repo.has_type(thread.id, "thread.projection_conflict"):
                return []
            event = event_repo.append(
                thread_id=thread.id,
                type="thread.projection_conflict",
                payload={
                    "canonicalMessageCount": len(canonical_pairs),
                    "projectedMessageCount": len(projected),
                },
            )
            return [event]

        # Resume the timeline just past the text messages already projected,
        # so tool records that belong to an already-projected turn are not
        # appended a second time.
        consumed = len(projected)
        start = len(timeline)
        seen = 0
        for index, message in enumerate(timeline):
            if message.role in {"user", "assistant"} and message.content:
                if seen == consumed:
                    start = index
                    break
                seen += 1
        else:
            if seen == consumed:
                start = len(timeline)
        missing = timeline[start:]
        groups: list[list[SessionMessage]] = []
        for message in missing:
            # A compaction checkpoint is runtime bookkeeping that happens to
            # ride a user-role record. Treating it as a prompt opened an empty
            # Turn in the Desktop projection whose title was the summary
            # preamble; it belongs to the Turn it closed, not to a new one.
            # A Steer is user input to the Turn it was read in, not a prompt.
            starts_turn = (
                message.role == "user"
                and not _is_compaction_checkpoint(message)
                and (message.metadata or {}).get("source")
                != TurnInputSource.STEER.value
            )
            if starts_turn or not groups:
                groups.append([message])
            else:
                groups[-1].append(message)

        turns = TurnRepository(connection)
        event_repo = EventRepository(connection)
        events: list[DomainEvent] = []
        for messages in groups:
            timestamps = [self._parse_time(message.timestamp) for message in messages]
            execution_security_profile = self._execution_security_for(messages)
            first_user = next(
                (
                    message
                    for message in messages
                    if message.role == "user" and not _is_compaction_checkpoint(message)
                ),
                None,
            )
            turn = Turn(
                thread_id=thread.id,
                ordinal=turns.next_ordinal(thread.id),
                prompt=(
                    first_user.content
                    if first_user is not None
                    else "Projected session response"
                ),
                execution_profile=next(
                    (
                        parsed
                        for message in messages
                        for parsed in [
                            ExecutionProfile.from_dict(
                                (message.metadata or {}).get("executionProfile")
                            )
                        ]
                        if parsed is not None
                    ),
                    None,
                ),
                execution_permission_mode=(
                    execution_security_profile.permission_mode
                    if execution_security_profile is not None
                    else None
                ),
                execution_security_profile=execution_security_profile,
                goal_id=self._goal_id_for(messages),
                execution_class=self._execution_class_for(messages),
                status=TurnStatus.COMPLETED,
                stop_reason="session_projection",
                started_at=min(timestamps),
                completed_at=max(timestamps),
            )
            turns.add(turn)
            events.append(
                event_repo.append(
                    thread_id=thread.id,
                    turn_id=turn.id,
                    type="turn.projected",
                    payload={"turn": turn_view(turn)},
                )
            )
            for message, created_at in zip(messages, timestamps, strict=True):
                reasoning_summary = (message.metadata or {}).get("reasoningSummary")
                if (
                    message.role == "assistant"
                    and isinstance(reasoning_summary, str)
                    and reasoning_summary.strip()
                ):
                    reasoning_item = Item(
                        thread_id=thread.id,
                        turn_id=turn.id,
                        ordinal=items.next_ordinal(turn.id),
                        kind=ItemKind.REASONING_SUMMARY,
                        status=ItemStatus.COMPLETED,
                        summary=reasoning_summary.strip()[:160],
                        payload={
                            "text": reasoning_summary.strip(),
                            "projectedFromSession": True,
                        },
                        created_at=created_at,
                        updated_at=created_at,
                    )
                    items.add(reasoning_item)
                    events.append(
                        event_repo.append(
                            thread_id=thread.id,
                            turn_id=turn.id,
                            item_id=reasoning_item.id,
                            type="item.projected",
                            payload={"item": item_view(reasoning_item)},
                        )
                    )
                item = Item(
                    thread_id=thread.id,
                    turn_id=turn.id,
                    ordinal=items.next_ordinal(turn.id),
                    kind=_projected_item_kind(message),
                    status=ItemStatus.COMPLETED,
                    summary=message.content[:160],
                    payload=_projected_item_payload(message),
                    created_at=created_at,
                    updated_at=created_at,
                )
                items.add(item)
                events.append(
                    event_repo.append(
                        thread_id=thread.id,
                        turn_id=turn.id,
                        item_id=item.id,
                        type="item.projected",
                        payload={"item": item_view(item)},
                    )
                )
        return events

    def _reconcile_session_tasks(
        self,
        connection,
        thread: Thread,
        session: Session,
    ) -> list[DomainEvent]:
        """Rebuild minimal historical WorkflowRuns from canonical task links."""

        workflows = WorkflowRepository(connection)
        existing_task_ids = {
            str(
                run.checkpoint.get("sessionTaskId")
                or run.checkpoint.get("legacyTaskId")
                or run.checkpoint.get("taskId")
                or ""
            )
            for run in workflows.list_for_thread(thread.id, limit=10_000)
        }
        turns = TurnRepository(connection)
        items = ItemRepository(connection)
        event_repo = EventRepository(connection)
        events: list[DomainEvent] = []
        for task in session.tasks:
            if task.task_id in existing_task_ids:
                continue
            status = self._workflow_status_for_task(task.status)
            created = self._parse_time(task.created_at)
            updated = max(created, self._parse_time(task.updated_at))
            turn_status = (
                TurnStatus.COMPLETED
                if status is WorkflowStatus.COMPLETED
                else TurnStatus.INTERRUPTED
                if status is WorkflowStatus.CANCELLED
                else TurnStatus.FAILED
            )
            turn = Turn(
                thread_id=thread.id,
                ordinal=turns.next_ordinal(thread.id),
                prompt=f"Recovered workflow task {task.task_id}",
                executor=TurnExecutor.WORKFLOW,
                status=turn_status,
                stop_reason="session_task_projection",
                error_code=(
                    "SESSION_TASK_NOT_LIVE"
                    if turn_status is TurnStatus.FAILED
                    else None
                ),
                error_message=(
                    "Workflow runtime state was not available after projection rebuild"
                    if turn_status is TurnStatus.FAILED
                    else None
                ),
                started_at=created,
                completed_at=updated,
            )
            turns.add(turn)
            metadata = task.metadata or {}
            preferred_run_id = str(metadata.get("workflowRunId") or "")
            if (
                not preferred_run_id.startswith("wfr_")
                or workflows.get(preferred_run_id) is not None
            ):
                preferred_run_id = new_id("wfr")
            retry_candidate = str(metadata.get("retryOf") or "")
            run = WorkflowRun(
                id=preferred_run_id,
                thread_id=thread.id,
                turn_id=turn.id,
                kind="paper2code",
                status=status,
                input=(
                    metadata.get("input")
                    if isinstance(metadata.get("input"), dict)
                    else {}
                ),
                result=(
                    metadata.get("result")
                    if isinstance(metadata.get("result"), dict)
                    else {}
                ),
                attempt=self._positive_int(metadata.get("attempt")),
                retry_of=(
                    retry_candidate
                    if retry_candidate.startswith("wfr_")
                    and workflows.get(retry_candidate) is not None
                    else None
                ),
                checkpoint={
                    **(
                        metadata.get("checkpoint")
                        if isinstance(metadata.get("checkpoint"), dict)
                        else {}
                    ),
                    "sessionTaskId": task.task_id,
                    "taskDir": task.task_dir,
                    "projectedFromSession": True,
                },
                created_at=created,
                updated_at=updated,
                started_at=created,
                completed_at=updated,
                error_code=(
                    "SESSION_TASK_NOT_LIVE" if status is WorkflowStatus.FAILED else None
                ),
                error_message=(
                    "Workflow runtime state was not available after projection rebuild"
                    if status is WorkflowStatus.FAILED
                    else None
                ),
            )
            workflows.add(run)
            completion = Item(
                thread_id=thread.id,
                turn_id=turn.id,
                ordinal=items.next_ordinal(turn.id),
                kind=ItemKind.COMPLETION,
                status=(
                    ItemStatus.COMPLETED
                    if status is WorkflowStatus.COMPLETED
                    else ItemStatus.FAILED
                ),
                summary=f"Workflow {status.value}",
                payload={
                    "workflowRunId": run.id,
                    "sessionTaskId": task.task_id,
                    "status": status.value,
                    "projectedFromSession": True,
                },
                created_at=updated,
                updated_at=updated,
            )
            items.add(completion)
            events.extend(
                (
                    event_repo.append(
                        thread_id=thread.id,
                        turn_id=turn.id,
                        type="turn.projected",
                        payload={"turn": turn_view(turn)},
                    ),
                    event_repo.append(
                        thread_id=thread.id,
                        turn_id=turn.id,
                        type="workflow.projected",
                        payload={"workflow": workflow_view(run)},
                    ),
                    event_repo.append(
                        thread_id=thread.id,
                        turn_id=turn.id,
                        item_id=completion.id,
                        type="item.projected",
                        payload={"item": item_view(completion)},
                    ),
                )
            )
            existing_task_ids.add(task.task_id)
        return events

    @staticmethod
    def _workflow_status_for_task(raw: str) -> WorkflowStatus:
        normalized = raw.strip().lower()
        if normalized in {"completed", "complete"}:
            return WorkflowStatus.COMPLETED
        if normalized in {"cancelled", "canceled"}:
            return WorkflowStatus.CANCELLED
        return WorkflowStatus.FAILED

    @staticmethod
    def _positive_int(raw) -> int:
        try:
            return max(1, int(raw or 1))
        except (TypeError, ValueError):
            return 1

    def _adopt_sqlite_only_threads(self) -> None:
        """Resolve projection rows whose canonical Session file is missing.

        One-way data flow (the dsh invariant): JSONL owns identity, so a
        Thread row is promoted back into the canonical store only when SQLite
        is genuinely its system of record — a P1-P6 legacy import, or an
        Automation bootstrap whose idempotent Session materialization has not
        landed yet. Any other projection-only Thread is a stale shadow of a
        Session removed outside DeepCode; it is dropped from the projection
        instead of resurrected.
        """
        with self.database.read() as connection:
            threads = ThreadRepository(connection).list_all(
                include_archived=True,
                limit=100_000,
            )
        for thread in threads:
            # Cheap stat, never a transcript parse: with hundreds of sessions
            # get_session() here used to re-read every JSONL on startup. A
            # transcript that exists (even if unreadable) is left to the
            # reconciliation pass; only a genuinely missing Session can make
            # its projection stale or adoptable.
            if not self.session_store.is_missing(
                thread.id
            ) or self.session_store.is_deletion_pending(thread.id):
                continue
            if self._session_unreadable(thread.id):
                continue
            if self._sqlite_is_system_of_record(thread.id):
                self._adopt_thread(thread)
            else:
                self._drop_stale_projection(thread)

    def _session_unreadable(self, thread_id: str) -> bool:
        """True when the Session is on disk but could not be loaded.

        Its Thread is then neither adopted, which would rewrite the transcript,
        nor dropped, which would delete its turns, approvals and events for
        good. A later read can still succeed: the file may be locked, mid-sync
        or briefly unreadable.
        """

        if self.session_store.is_missing(thread_id):
            return False
        if thread_id not in self._unreadable_reported:
            self._unreadable_reported.add(thread_id)
            logger.warning(
                "Session %s is on disk but could not be read; its thread is kept",
                thread_id,
            )
        return True

    def _sqlite_is_system_of_record(self, thread_id: str) -> bool:
        """True when this Thread legitimately predates its canonical Session."""

        with self.database.read() as connection:
            if (
                LegacyImportRepository(connection).source_for_thread(thread_id)
                is not None
            ):
                return True
            return (
                AutomationRepository(connection).get_for_thread(
                    thread_id,
                    include_retired=True,
                )
                is not None
            )

    def _drop_stale_projection(self, thread: Thread) -> None:
        with self.database.transaction() as connection:
            removed = ThreadRepository(connection).remove(thread.id)
        if removed:
            logger.warning(
                "Dropped stale thread projection %s (%r): its canonical Session "
                "no longer exists and SQLite was never its system of record",
                thread.id,
                thread.title,
            )

    def _adopt_thread(self, thread: Thread) -> None:
        """Promote P1-P6 SQLite-only data into the canonical JSONL store."""

        with self.database.read() as connection:
            messages = ItemRepository(connection).conversation_for_thread(thread.id)
            legacy_source = LegacyImportRepository(connection).source_for_thread(
                thread.id
            )
        if legacy_source is not None:
            source_key, source_session_id = legacy_source
            source_root, separator, _source_id = source_key.rpartition("::")
            canonical_source = self.session_store.get_session(source_session_id)
            if (
                separator
                and Path(source_root).resolve() == self.session_store.root.resolve()
                and canonical_source is not None
                and self._merge_projection_tail(
                    canonical_source,
                    messages,
                    projection_thread_id=thread.id,
                )
            ):
                return
        session = self.materialize_session(thread.id)
        self._merge_projection_tail(
            session,
            messages,
            projection_thread_id=thread.id,
        )
