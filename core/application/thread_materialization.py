"""Thread materialization and workspace-resolution mixin for ThreadService."""

from __future__ import annotations

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from core.agent_presets import (
    AgentPresetSnapshot,
    normalize_tool_name,
)
from core.application.errors import (
    InvalidArgumentError,
    ProjectNotFoundError,
    ThreadNotFoundError,
    WorkspaceOutOfScopeError,
)
from core.domain.common import utc_now
from core.domain.item import Item, ItemKind
from core.domain.project import Project, TrustState
from core.domain.thread import Thread, ThreadStatus
from core.agent_runtime.tools.model_notes import before_hook_context
from core.events.session import display_preview
from core.persistence.automation_repository import AutomationRepository
from core.persistence.project_repository import ProjectRepository
from core.persistence.thread_repository import ThreadRepository
from core.sessions import Session, SessionMessage
from core.sessions.transcript import (
    is_context_note,
)

logger = logging.getLogger(__name__)

from core.application.thread_types import (
    _AUTOMATION_KIND,
    _DESKTOP_KIND,
    _MISSING_WORKSPACE_DIR,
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


class ThreadMaterializationMixin:
    def _materialization_snapshot(
        self,
        thread_id: str,
    ) -> tuple[Thread, str, str | None]:
        """Read Thread ownership in one SQLite snapshot."""

        with self.database.read() as connection:
            thread = ThreadRepository(connection).get(thread_id)
            if thread is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            project = ProjectRepository(connection).get(thread.project_id)
            if project is None:
                raise ThreadNotFoundError(
                    f"thread project no longer exists: {thread_id}"
                )
            automation = AutomationRepository(connection).get_for_thread(
                thread_id,
                include_retired=True,
            )
        return (
            thread,
            project.canonical_path,
            automation.id if automation is not None else None,
        )

    @staticmethod
    def _materialization_metadata(
        thread: Thread,
        *,
        project_path: str,
        automation_id: str | None,
    ) -> dict:
        metadata = {
            "kind": (_AUTOMATION_KIND if automation_id is not None else _DESKTOP_KIND),
            "workspace": thread.workspace_path,
            "project_path": project_path,
            "mode": thread.mode.value,
            "model": thread.model,
            "connection_id": thread.connection_id,
            "reasoning_effort": thread.reasoning_effort,
            "context_window": thread.context_window,
            "access_preset_override": (
                thread.access_preset_override.value
                if thread.access_preset_override is not None
                else None
            ),
            "archived": thread.status is ThreadStatus.ARCHIVED,
            "archived_at": (
                thread.archived_at.isoformat()
                if thread.archived_at is not None
                else None
            ),
        }
        if automation_id is not None:
            metadata["automation_id"] = automation_id
        if thread.parent_thread_id is not None:
            metadata["parent_session_id"] = thread.parent_thread_id
        return metadata

    @staticmethod
    def _materialization_signature(
        thread: Thread,
        *,
        project_path: str,
        automation_id: str | None,
    ) -> tuple[object, ...]:
        """Fields a new empty Session would make canonical on projection."""

        return (
            thread.id,
            thread.project_id,
            thread.parent_thread_id,
            thread.title,
            thread.mode,
            thread.workspace_path,
            thread.model,
            thread.connection_id,
            thread.reasoning_effort,
            thread.context_window,
            thread.access_preset_override,
            thread.status is ThreadStatus.ARCHIVED,
            thread.archived_at,
            project_path,
            automation_id,
        )

    @staticmethod
    def _session_matches_materialization(
        session: Session,
        *,
        thread: Thread,
        project_path: str,
        automation_id: str | None,
    ) -> bool:
        """Reject identity collisions while allowing later presentation edits."""

        if session.session_id != thread.id:
            return False
        # Outside the narrow DB-first Automation bootstrap, JSONL remains
        # canonical. A concurrently appearing CLI/TUI Session may legitimately
        # have a different surface kind; ordinary projection reconciliation
        # owns those metadata semantics.
        if automation_id is None:
            return True
        metadata = session.metadata or {}
        return bool(
            metadata.get("kind") == _AUTOMATION_KIND
            and metadata.get("automation_id") == automation_id
            and metadata.get("workspace") == thread.workspace_path
            and metadata.get("project_path") == project_path
            and metadata.get("mode") == thread.mode.value
        )

    def _discard_new_empty_automation_session(
        self,
        thread_id: str,
        *,
        automation_id: str,
        expected_fingerprint: tuple[object, ...],
    ) -> bool:
        """Remove only this materializer's untouched, now-ownerless Session."""

        with self.session_store.deletion_guard(thread_id) as guarded:
            if not guarded.exists or guarded.pending:
                return False
            session = self.session_store.get_session(thread_id)
            if (
                session is None
                or session.messages
                or session.tasks
                or session.metadata.get("kind") != _AUTOMATION_KIND
                or session.metadata.get("automation_id") != automation_id
            ):
                return False
            if self._empty_session_fingerprint(session) != expected_fingerprint:
                return False
            try:
                children = {child.name for child in guarded.directory.iterdir()}
            except OSError:
                return False
            if children != {"session.jsonl"}:
                return False
            ticket = guarded.stage()
            return guarded.finalize(ticket)

    @staticmethod
    def _empty_session_fingerprint(session: Session) -> tuple[object, ...]:
        return (
            session.session_id,
            session.title,
            session.created_at,
            session.updated_at,
            dict(session.metadata),
        )

    def _merge_projection_tail(
        self,
        canonical: Session,
        projected_items: list[Item],
        *,
        projection_thread_id: str,
    ) -> bool:
        projected_items = _visible_conversation_items(projected_items)
        canonical_pairs = [
            (message.role, message.content)
            for message in canonical.messages
            if message.role in {"user", "assistant"}
            and message.content
            and not is_context_note(message)
        ]
        projected_pairs = [
            (
                "user" if item.kind is ItemKind.USER_MESSAGE else "assistant",
                str(item.payload.get("text", item.summary)),
            )
            for item in projected_items
        ]
        if projected_pairs == canonical_pairs[: len(projected_pairs)]:
            return True
        if canonical_pairs != projected_pairs[: len(canonical_pairs)]:
            return False
        for item, (role, content) in zip(
            projected_items[len(canonical_pairs) :],
            projected_pairs[len(canonical_pairs) :],
            strict=True,
        ):
            stored = self.session_store.append_message(
                canonical.session_id,
                role,
                content,
                metadata={
                    "recoveredFromP6Projection": projection_thread_id,
                    "recoveredFromItemId": item.id,
                    "createdAt": item.created_at.isoformat(),
                },
            )
            if stored is None:
                return False
        return True

    def _project_for_workspace(
        self,
        projects: ProjectRepository,
        workspace: Path,
        *,
        project_hint: str | None,
        scope: _ProjectScope | None = None,
    ) -> Project:
        if project_hint is not None:
            hinted = projects.get(project_hint)
            if hinted is None:
                raise ProjectNotFoundError(f"project not found: {project_hint}")
            if not self._is_within(workspace, Path(hinted.canonical_path)):
                raise WorkspaceOutOfScopeError(
                    f"workspace is outside project boundary: {workspace}"
                )
            return hinted

        resolved = workspace.expanduser().resolve(strict=False)
        key = str(resolved)
        if scope is not None:
            cached = scope.selected.get(key)
            if cached is not None:
                return cached
            selected = scope.find(resolved)
            if selected is not None:
                scope.selected[key] = selected
                return selected
        else:
            candidates = [
                project
                for project in projects.list(limit=100_000)
                if self._is_within(workspace, Path(project.canonical_path))
            ]
            manual = [
                project
                for project in candidates
                if not bool(project.settings.get("sessionDiscovered"))
            ]
            selected = manual or candidates
            if selected:
                return max(
                    selected,
                    key=lambda project: len(Path(project.canonical_path).parts),
                )

        now = utc_now()
        canonical = str(workspace)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
        project = Project(
            id=f"proj_{digest}",
            canonical_path=canonical,
            display_name=workspace.name or canonical,
            trust_state=TrustState.UNTRUSTED,
            settings={"sessionDiscovered": True},
            created_at=now,
            updated_at=now,
            last_opened_at=now,
        )
        projects.add(project)
        if scope is not None:
            scope.add(project)
            scope.selected[key] = project
        return project

    def _workspace_for(self, session: Session) -> Path:
        raw = str((session.metadata or {}).get("workspace") or "").strip()
        if raw:
            path = Path(raw).expanduser()
            if not path.is_absolute():
                path = Path.cwd() / path
            return path.resolve(strict=False)
        return (
            self.session_store.root / _MISSING_WORKSPACE_DIR / session.session_id
        ).resolve(strict=False)
