"""Session-backed Thread lifecycle and rebuildable Desktop projection."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

from core.agent_presets import METADATA_KEY as PRESET_METADATA_KEY
from core.agent_presets import (
    AgentPresetError,
    AgentPresetSnapshot,
    normalize_tool_name,
    resolve_agent_preset,
)
from core.harness.output_styles import (
    OutputStyleError,
    load_output_styles,
    resolve_output_style,
    selected_output_style_name,
)
from core.application.errors import (
    ConflictError,
    InvalidArgumentError,
    ProjectNotFoundError,
    ThreadNotFoundError,
    ThreadUnreadableError,
)
from core.application.event_service import EventBroker
from core.application.thread_materialization import ThreadMaterializationMixin
from core.application.thread_projection_fields import ThreadProjectionFieldsMixin
from core.application.thread_reconciliation import ThreadReconciliationMixin
from core.domain.common import utc_now
from core.domain.execution_security import (
    ExecutionAccessPreset,
)
from core.domain.item import Item, ItemKind
from core.domain.project import TrustState
from core.domain.thread import Thread, ThreadMode
from core.agent_runtime.tools.model_notes import before_hook_context
from core.events.session import display_preview
from core.persistence.database import Database
from core.persistence.project_repository import ProjectRepository
from core.persistence.thread_repository import ThreadRepository
from core.providers.reasoning import normalize_reasoning_effort
from core.sessions import Session, SessionMessage, SessionStore

logger = logging.getLogger(__name__)

from core.persistence.event_repository import EventRepository  # noqa: F401 - patched by tests
from core.application.thread_types import (
    _UNSET,
    _DESKTOP_KIND,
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


class ThreadService(
    ThreadProjectionFieldsMixin,
    ThreadReconciliationMixin,
    ThreadMaterializationMixin,
):
    """Expose canonical SessionStore records through Desktop Thread projections.

    JSONL sessions own identity, title, transcript, workspace origin, model,
    access preset, and archive metadata. SQLite owns only rebuildable UI/runtime
    state such as Turns, Items, approvals, worktrees, and event replay.
    """

    def __init__(
        self,
        database: Database,
        broker: EventBroker,
        session_store: SessionStore,
    ) -> None:
        self.database = database
        self.broker = broker
        self.session_store = session_store
        # A cross-directory resume is process-local execution context, not a
        # rewrite of the Session's recorded origin. Keep it stable until the
        # App Server exits so list/read reconciliation cannot silently undo the
        # user's explicit choice.
        self._workspace_overrides: dict[str, Path] = {}
        self._unreadable_reported: set[str] = set()
        # Reconcile is a repair pass, not something every list read needs.
        # Repeating it per RPC costs ~0.7s on this machine (109 sessions) and
        # The TUI issues several list calls while mounting. Throttle to one pass
        # per window; recovery still forces a full pass.
        try:
            interval = float(
                os.environ.get("DEEPCODE_THREAD_RECONCILE_INTERVAL_S", "5")
            )
        except ValueError:
            interval = 5.0
        self._reconcile_interval_s = max(0.0, interval)
        self._last_reconcile_at = 0.0
        # What a previous pass already verified, keyed by the Session's
        # stat signature. An unchanged JSONL file cannot drift from its
        # projection, so periodic passes only pay for sessions that moved.
        # A timed full pass (re-reading every session, changed or not) is
        # opt-in only: on a large store (hundreds of sessions / ~750 MB of
        # JSONL) it takes tens of seconds and used to run on the request
        # thread every 5 minutes, stalling ``thread/list`` and the
        # ``thread/start`` queued behind it until the client timed out.
        # Recovery boundaries still pass ``force=True``.
        self._reconciled_signatures: dict[str, tuple[int, ...]] = (
            self._load_signature_cache()
        )
        self._persisted_signatures: dict[str, tuple[int, ...]] = dict(
            self._reconciled_signatures
        )
        try:
            full_interval = float(
                os.environ.get("DEEPCODE_THREAD_FULL_RECONCILE_INTERVAL_S", "0")
            )
        except ValueError:
            full_interval = 0.0
        self._full_reconcile_interval_s = max(0.0, full_interval)
        self._last_full_reconcile_at = 0.0
        # Read-path reconciliation is asynchronous: list() schedules a
        # background pass and returns the current projection, so a changed or
        # large Session can never hold the RPC request thread.
        self._reconcile_lock = threading.RLock()
        self._reconcile_thread_lock = threading.Lock()
        self._reconcile_thread: threading.Thread | None = None
        self._reconcile_wake = threading.Event()
        self._reconcile_stop = threading.Event()
        self._closed = False

    def schedule_reconcile(self) -> None:
        """Wake the background reconciler; never runs a pass on the caller."""

        if self._closed:
            return
        with self._reconcile_thread_lock:
            if self._reconcile_thread is None or not self._reconcile_thread.is_alive():
                self._reconcile_thread = threading.Thread(
                    target=self._reconcile_loop,
                    name="deepcode-thread-reconcile",
                    daemon=True,
                )
                self._reconcile_thread.start()
        self._reconcile_wake.set()

    def _reconcile_loop(self) -> None:
        # Event-driven: a list/request wakes the worker; no idle polling.
        while not self._reconcile_stop.is_set():
            self._reconcile_wake.wait()
            self._reconcile_wake.clear()
            if self._reconcile_stop.is_set():
                break
            try:
                self.reconcile()
            except Exception:  # background repair must not die
                logger.exception("background thread reconcile failed")

    def close(self) -> None:
        """Stop the background reconciler (daemon; bounded wait)."""

        self._closed = True
        self._reconcile_stop.set()
        self._reconcile_wake.set()
        with self._reconcile_thread_lock:
            thread = self._reconcile_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _session_signature(self, session_id: str) -> tuple[int, ...] | None:
        accessor = getattr(self.session_store, "session_signature", None)
        if accessor is None:
            return None
        try:
            return accessor(session_id)
        except OSError:
            return None

    @property
    def _signature_cache_path(self) -> Path:
        path = self.database.path
        return path.with_name(f"{path.name}.thread-reconcile.json")

    def _database_identity(self) -> dict[str, object]:
        try:
            stat = self.database.path.stat()
        except OSError:
            return {
                "path": str(self.database.path.resolve()),
                "device": None,
                "inode": None,
            }
        return {
            "path": str(self.database.path.resolve()),
            "device": stat.st_dev,
            "inode": stat.st_ino,
        }

    def _load_signature_cache(self) -> dict[str, tuple[int, ...]]:
        """Load stat fingerprints verified by the previous process.

        Startup reconciliation on a large store otherwise re-parses every
        JSONL transcript (hundreds of sessions / ~750 MB), delaying readiness
        even when nothing changed. The cache is tied to the projection SQLite
        file identity so a rebuilt database re-verifies from scratch, and any
        JSONL stat change still forces that session through reconciliation.
        """

        path = self._signature_cache_path
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        if not isinstance(payload, dict) or payload.get("version") != 1:
            return {}
        if payload.get("database") != self._database_identity():
            return {}
        raw = payload.get("signatures")
        if not isinstance(raw, dict):
            return {}
        signatures: dict[str, tuple[int, ...]] = {}
        for session_id, value in raw.items():
            if not isinstance(session_id, str) or not isinstance(value, list):
                continue
            if not all(isinstance(item, int) for item in value):
                continue
            signatures[session_id] = tuple(value)
        return signatures

    def _save_signature_cache(self, signatures: dict[str, tuple[int, ...]]) -> None:
        if signatures == self._persisted_signatures:
            return
        path = self._signature_cache_path
        payload = {
            "version": 1,
            "database": self._database_identity(),
            "signatures": {
                session_id: list(signature)
                for session_id, signature in sorted(signatures.items())
            },
        }
        temporary = path.with_name(f"{path.name}.tmp")
        try:
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(temporary, path)
        except OSError:
            logger.exception("failed to persist thread reconcile signatures")
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return
        self._persisted_signatures = dict(signatures)

    def reconcile(self, *, force: bool = False, trust_cached: bool = False) -> int:
        """Repair both sides without treating established sessions as legacy.

        Throttled by default; pass ``force=True`` at recovery boundaries.
        ``trust_cached`` lets startup reuse signatures verified by a previous
        process against the same projection database, reconciling only
        sessions whose JSONL changed.
        """

        with self._reconcile_lock:
            return self._reconcile_locked(force=force, trust_cached=trust_cached)

    def _reconcile_locked(self, *, force: bool, trust_cached: bool) -> int:
        now = time.monotonic()
        if (
            not force
            and self._reconcile_interval_s > 0
            and now - self._last_reconcile_at < self._reconcile_interval_s
        ):
            return 0
        self._last_reconcile_at = now
        timed_full = (
            self._full_reconcile_interval_s > 0
            and now - self._last_full_reconcile_at >= self._full_reconcile_interval_s
        )
        full = force or timed_full
        recheck_all = timed_full or (force and not trust_cached)
        if full:
            self._last_full_reconcile_at = now
        self._adopt_sqlite_only_threads()
        # One read-only snapshot for the whole pass. A current projection
        # writes nothing, so it stays on this shared connection; only a
        # session that actually needs repair pays for its own write
        # transaction. Per-session snapshots cost ~0.7s over 109 sessions.
        dirty: list[tuple[object, Path, tuple[int, ...] | None]] = []
        current: dict[str, tuple[int, ...]] = {}
        with self.database.snapshot() as connection:
            scope = _ProjectScope(ProjectRepository(connection).list(limit=100_000))
            for summary in self.session_store.list_sessions(limit=100_000):
                session_id = summary.session_id
                signature = self._session_signature(session_id)
                if (
                    not recheck_all
                    and signature is not None
                    and self._reconciled_signatures.get(session_id) == signature
                ):
                    current[session_id] = signature
                    continue
                session = self.session_store.get_session(session_id)
                if session is None:
                    continue
                workspace = self._workspace_overrides.get(
                    session.session_id
                ) or self._workspace_for(session)
                try:
                    self._reconcile_projection(
                        connection,
                        session,
                        workspace=workspace,
                        project_hint=None,
                        event_type=None,
                        scope=scope,
                    )
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_READONLY:
                        raise
                    dirty.append((session, workspace, signature))
                else:
                    if signature is not None:
                        current[session_id] = signature
        repaired = 0
        for session, workspace, signature in dirty:
            _thread, changed = self._ensure_projection(
                session,
                workspace_override=workspace,
                scope=scope,
            )
            repaired += int(changed)
            if signature is not None:
                current[session.session_id] = signature
        self._reconciled_signatures = current
        self._save_signature_cache(current)
        return repaired

    def start(
        self,
        project_id: str,
        *,
        title: str,
        session_kind: str = _DESKTOP_KIND,
        mode: ThreadMode = ThreadMode.CODE,
        model: str | None = None,
        connection_id: str | None = None,
        reasoning_effort: str | None = None,
        context_window: int | None = None,
        access_preset_override: ExecutionAccessPreset | None = None,
        workspace_path: str | None = None,
        parent_thread_id: str | None = None,
        agent_preset: str | None = None,
        inherit_default_preset: bool = True,
        additional_directories: tuple[str, ...] = (),
        allowed_tools: tuple[str, ...] | None = None,
        disallowed_tools: tuple[str, ...] | None = None,
        append_system_prompt: str | None = None,
        output_style: str | None = None,
        auto_compact_window: int | str | None = None,
        max_iterations: int | None = None,
    ) -> Thread:
        clean_title = title.strip()
        if not clean_title:
            raise InvalidArgumentError("thread title must not be empty")
        clean_session_kind = session_kind.strip()
        if not clean_session_kind:
            raise InvalidArgumentError("session kind must not be empty")
        with self.database.read() as connection:
            project = ProjectRepository(connection).get(project_id)
            if project is None:
                raise ProjectNotFoundError(f"project not found: {project_id}")
            parent = (
                ThreadRepository(connection).get(parent_thread_id)
                if parent_thread_id is not None
                else None
            )
        if parent_thread_id is not None and (
            parent is None or parent.project_id != project_id
        ):
            raise ThreadNotFoundError(
                f"parent thread not found in project: {parent_thread_id}"
            )
        workspace = self._workspace_within(
            workspace_path or project.canonical_path,
            project.canonical_path,
        )
        resolved_model = model.strip() if model and model.strip() else None
        resolved_connection = (
            connection_id.strip().lower()
            if connection_id and connection_id.strip()
            else None
        )
        resolved_reasoning = normalize_reasoning_effort(reasoning_effort)
        resolved_context_window = self._normalize_context_window(context_window)
        if access_preset_override is not None and not isinstance(
            access_preset_override,
            ExecutionAccessPreset,
        ):
            raise TypeError(
                "access_preset_override must be an ExecutionAccessPreset or None"
            )
        preset_snapshot = None
        if agent_preset is not None and agent_preset.strip():
            # Resolve once and persist BY VALUE: editing the preset file later
            # never changes what this Session means (dsh pins a composition
            # generation; the canonical-JSONL equivalent is a snapshot).
            try:
                preset_snapshot = resolve_agent_preset(
                    agent_preset.strip(),
                    workspace,
                )
            except AgentPresetError as exc:
                raise InvalidArgumentError(str(exc)) from exc
        elif inherit_default_preset:
            # No explicit choice: fill the blank with the configured default
            # for new Sessions (agents.defaults.defaultPreset), through the
            # same by-value snapshot. The Session stays clearable/selectable
            # while blank via set_agent_preset, exactly as if the user had
            # picked the preset themselves.
            #
            # Callers that are not a human starting a session opt out: a
            # default chosen for safe interactive chatting (say, a read-only
            # composition) must not silently strip an automated run's tools
            # in a way nothing announces.
            preset_snapshot = self._configured_default_preset(workspace)
            if preset_snapshot is not None:
                logger.info(
                    "applying configured default agent preset %r to new session",
                    preset_snapshot.id,
                )
        appended_prompt = (append_system_prompt or "").strip() or None
        if (
            appended_prompt is not None
            and len(appended_prompt) > _CLI_SYSTEM_PROMPT_CHAR_LIMIT
        ):
            raise InvalidArgumentError(
                "append-system-prompt is too long "
                f"(max {_CLI_SYSTEM_PROMPT_CHAR_LIMIT} characters)"
            )
        preset_snapshot = _apply_cli_composition(
            preset_snapshot,
            appended_prompt,
            _normalize_cli_tools(allowed_tools),
            _normalize_cli_tools(disallowed_tools),
        )
        # Claude Code output style: baked into the same by-value composition
        # so a resumed Session keeps the style it started with.
        project_trusted = project.trust_state is TrustState.TRUSTED
        try:
            style = resolve_output_style(
                str(workspace),
                project_trusted=project_trusted,
                name=(
                    output_style.strip()
                    if isinstance(output_style, str) and output_style.strip()
                    else None
                ),
            )
        except OutputStyleError as exc:
            raise InvalidArgumentError(str(exc)) from exc
        if style.prompt:
            base_snapshot = (
                preset_snapshot
                if preset_snapshot is not None
                else AgentPresetSnapshot(id="output-style")
            )
            preset_snapshot = base_snapshot.with_output_style(
                name=style.name,
                prompt=style.prompt,
                keep=style.keep_coding_instructions,
            )
        metadata = {
            "kind": clean_session_kind,
            "workspace": str(workspace),
            "project_path": project.canonical_path,
            "mode": mode.value,
            "model": resolved_model,
            "connection_id": resolved_connection,
            "reasoning_effort": resolved_reasoning,
            "context_window": resolved_context_window,
            "access_preset_override": (
                access_preset_override.value
                if access_preset_override is not None
                else None
            ),
            "archived": False,
            "project_trusted": project_trusted,
        }
        if preset_snapshot is not None:
            metadata[PRESET_METADATA_KEY] = preset_snapshot.to_metadata()
        if parent_thread_id is not None:
            metadata["parent_session_id"] = parent_thread_id
        extra_directories: list[str] = []
        for value in additional_directories:
            if not isinstance(value, str) or not value.strip():
                continue
            candidate = Path(os.path.expanduser(value.strip()))
            if not candidate.is_absolute():
                candidate = Path(workspace) / candidate
            try:
                resolved = str(candidate.resolve())
            except OSError:
                resolved = str(candidate)
            if resolved not in extra_directories:
                extra_directories.append(resolved)
        if extra_directories:
            # Persisted by value so the write fence survives a resume, and so
            # a service-side Session build sees exactly what the client asked
            # for (``--add-dir`` parity).
            metadata["additional_directories"] = extra_directories
        if auto_compact_window is not None:
            # ``--autocompact`` flag: persisted by value so a resumed Session
            # keeps the window and a service-side build applies it.
            metadata["auto_compact_window"] = auto_compact_window
        if max_iterations is not None:
            if (
                isinstance(max_iterations, bool)
                or not isinstance(max_iterations, int)
                or max_iterations < 1
            ):
                raise InvalidArgumentError("max_iterations must be a positive integer")
            # ``--max-iterations`` flag: persisted by value for the same
            # embedded/service build parity as ``auto_compact_window``.
            metadata["max_iterations"] = max_iterations

        session = self.session_store.create_session(
            title=clean_title,
            metadata=metadata,
        )
        try:
            thread, _changed = self._ensure_projection(
                session,
                project_hint=project.id,
                event_type="thread.created",
            )
            return thread
        except BaseException:
            # The operation was never accepted and the new canonical session is
            # still empty, so compensating deletion is safe.
            self.session_store.delete_session(session.session_id)
            raise

    def resume(
        self,
        session_id: str,
        *,
        workspace_path: str | None = None,
    ) -> Thread:
        session = self.session_store.get_session(session_id)
        if session is None:
            if self._session_unreadable(session_id):
                raise ThreadUnreadableError(session_id)
            raise ThreadNotFoundError(f"session not found: {session_id}")
        override = None
        if workspace_path is not None:
            override = self._existing_directory(workspace_path)
            self._workspace_overrides[session_id] = override
        thread, _changed = self._ensure_projection(
            session,
            workspace_override=override,
            event_type="thread.resumed",
        )
        return thread

    def materialize_session(self, thread_id: str) -> Session:
        """Create the exact canonical Session for one committed SQLite Thread.

        Automation creation is the one narrow bootstrap exception to the
        usual Session-first lifecycle: its Thread, definition, revision, and
        events commit atomically before this idempotent filesystem step. Every
        read/recovery caller uses this same method, so a stopped creator and a
        second live process converge on identical Session metadata.
        """

        while True:
            thread, project_path, automation_id = self._materialization_snapshot(
                thread_id
            )
            metadata = self._materialization_metadata(
                thread,
                project_path=project_path,
                automation_id=automation_id,
            )
            created_here = False
            created_fingerprint: tuple[object, ...] | None = None
            try:
                session = self.session_store.create_session(
                    session_id=thread.id,
                    title=thread.title,
                    metadata=metadata,
                    created_at=thread.created_at.isoformat(),
                    updated_at=thread.updated_at.isoformat(),
                )
                created_here = True
                created_fingerprint = self._empty_session_fingerprint(session)
            except FileExistsError:
                session = self.session_store.get_session(thread.id)
                if session is None:
                    raise ConflictError(
                        "the canonical Session path exists without readable metadata"
                    )

            try:
                current, current_project_path, current_automation_id = (
                    self._materialization_snapshot(thread_id)
                )
            except ThreadNotFoundError:
                if created_here and automation_id is not None:
                    assert created_fingerprint is not None
                    self._discard_new_empty_automation_session(
                        thread_id,
                        automation_id=automation_id,
                        expected_fingerprint=created_fingerprint,
                    )
                raise

            if (
                current.project_id != thread.project_id
                or current_automation_id != automation_id
            ):
                if created_here and automation_id is not None:
                    assert created_fingerprint is not None
                    self._discard_new_empty_automation_session(
                        thread_id,
                        automation_id=automation_id,
                        expected_fingerprint=created_fingerprint,
                    )
                raise ThreadNotFoundError(
                    f"thread ownership changed during materialization: {thread_id}"
                )

            refreshed = self.session_store.get_session(thread.id)
            if refreshed is None:
                raise ConflictError(
                    f"canonical Session disappeared during materialization: {thread.id}"
                )
            if not self._session_matches_materialization(
                refreshed,
                thread=current,
                project_path=current_project_path,
                automation_id=current_automation_id,
            ):
                raise ConflictError(
                    "an existing canonical Session conflicts with the committed "
                    f"Thread ownership: {thread.id}"
                )

            if (
                created_here
                and automation_id is not None
                and self._materialization_signature(
                    thread,
                    project_path=project_path,
                    automation_id=automation_id,
                )
                != self._materialization_signature(
                    current,
                    project_path=current_project_path,
                    automation_id=current_automation_id,
                )
            ):
                assert created_fingerprint is not None
                if self._discard_new_empty_automation_session(
                    thread_id,
                    automation_id=automation_id,
                    expected_fingerprint=created_fingerprint,
                ):
                    continue
                refreshed = self.session_store.get_session(thread.id)
                if refreshed is None or not self._session_matches_materialization(
                    refreshed,
                    thread=current,
                    project_path=current_project_path,
                    automation_id=current_automation_id,
                ):
                    raise ConflictError(
                        "Thread changed while its canonical Session was materialized"
                    )
            return refreshed

    def read(self, thread_id: str) -> Thread:
        session = self.session_store.get_session(thread_id)
        if session is not None:
            thread, _changed = self._ensure_projection(session)
            return thread

        if self.session_store.is_deletion_pending(thread_id):
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        if self._session_unreadable(thread_id):
            raise ThreadUnreadableError(thread_id)

        # A projection-only thread may be encountered before startup
        # reconciliation. Adopt it in place (preserving its id) only when
        # SQLite is genuinely its system of record — legacy import or
        # Automation bootstrap; a stale shadow of a removed Session is
        # dropped, never resurrected (one-way data flow).
        with self.database.read() as connection:
            existing = ThreadRepository(connection).get(thread_id)
        if existing is not None:
            if self._sqlite_is_system_of_record(existing.id):
                self._adopt_thread(existing)
                session = self.session_store.get_session(thread_id)
                if session is not None:
                    thread, _changed = self._ensure_projection(session)
                    return thread
            else:
                self._drop_stale_projection(existing)
        raise ThreadNotFoundError(f"thread not found: {thread_id}")

    def list(
        self,
        project_id: str | None = None,
        *,
        cwd: str | None = None,
        include_archived: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Thread]:
        if not 1 <= limit <= 500 or offset < 0:
            raise InvalidArgumentError("invalid pagination")
        if project_id is not None:
            with self.database.read() as connection:
                if ProjectRepository(connection).get(project_id) is None:
                    raise ProjectNotFoundError(f"project not found: {project_id}")
        exact_cwd = str(self._existing_directory(cwd)) if cwd is not None else None
        # Read model: never reconcile on the request thread. The background
        # loop applies any out-of-band Session changes shortly after.
        self.schedule_reconcile()
        with self.database.read() as connection:
            rows = ThreadRepository(connection).list_all(
                include_archived=include_archived,
                limit=100_000,
            )
        visible = [
            thread
            for thread in rows
            if self._listable(thread.id)
            and (project_id is None or thread.project_id == project_id)
            and (exact_cwd is None or thread.workspace_path == exact_cwd)
        ]
        return visible[offset : offset + limit]

    def _listable(self, thread_id: str) -> bool:
        # A Session that can't be read right now is still listed: it has not
        # gone anywhere, and opening it says why it can't be read.
        if self.session_store.get_session(thread_id) is not None:
            return True
        return not self.session_store.is_deletion_pending(
            thread_id
        ) and not self.session_store.is_missing(thread_id)

    def rename(self, thread_id: str, title: str) -> Thread:
        clean_title = title.strip()
        if not clean_title:
            raise InvalidArgumentError("thread title must not be empty")
        if not self.session_store.rename_session(thread_id, clean_title):
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        return self._project_updated_session(thread_id, "thread.renamed")

    def set_model(self, thread_id: str, model: str | None) -> Thread:
        """Change the model snapshot used by future Turns."""

        resolved = model.strip() if model and model.strip() else None
        if not self.session_store.update_metadata(thread_id, {"model": resolved}):
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        return self._project_updated_session(thread_id, "thread.model_changed")

    def set_execution_selection(
        self,
        thread_id: str,
        *,
        connection_id: str | None,
        model: str | None,
        reasoning_effort: str | None | object = _UNSET,
        context_window: int | None | object = _UNSET,
    ) -> Thread:
        """Atomically change the selection used by future Turns."""

        resolved_connection = (
            connection_id.strip().lower()
            if connection_id and connection_id.strip()
            else None
        )
        resolved_model = model.strip() if model and model.strip() else None
        metadata: dict[str, object] = {
            "connection_id": resolved_connection,
            "model": resolved_model,
        }
        if reasoning_effort is not _UNSET:
            metadata["reasoning_effort"] = normalize_reasoning_effort(
                reasoning_effort if isinstance(reasoning_effort, str) else None
            )
        if context_window is not _UNSET:
            metadata["context_window"] = self._normalize_context_window(
                context_window if isinstance(context_window, int) else None
            )
        if not self.session_store.update_metadata(thread_id, metadata):
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        return self._project_updated_session(thread_id, "thread.model_changed")

    def set_access_preset(
        self,
        thread_id: str,
        access_preset: ExecutionAccessPreset | None,
    ) -> Thread:
        """Change the access preset inherited by future Turns in one Session."""

        if access_preset is not None and not isinstance(
            access_preset,
            ExecutionAccessPreset,
        ):
            raise TypeError("access_preset must be an ExecutionAccessPreset or None")
        if not self.session_store.update_metadata(
            thread_id,
            {
                "access_preset_override": (
                    access_preset.value if access_preset is not None else None
                )
            },
        ):
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        return self._project_updated_session(
            thread_id,
            "thread.permission_changed",
        )

    def set_agent_preset(self, thread_id: str, preset_id: str | None) -> Thread:
        """Select or clear the agent preset — only while the Session is blank.

        dsh's lock, for dsh's reason: once the conversation has started, its
        history was produced under one composition; swapping personas or tool
        faces mid-Session would make the record mean something it never
        meant. A new Session is the way to change composition.
        """

        session = self.session_store.get_session(thread_id)
        if session is None:
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        if session.messages:
            raise ConflictError(
                "agent preset is locked once the conversation has started",
                user_message=(
                    "This Session already has messages; start a new Session "
                    "to use a different agent preset."
                ),
            )
        snapshot_value = None
        if preset_id is not None and preset_id.strip():
            try:
                snapshot_value = resolve_agent_preset(
                    preset_id.strip(),
                    session.metadata.get("workspace"),
                ).to_metadata()
            except AgentPresetError as exc:
                raise InvalidArgumentError(str(exc)) from exc
        if not self.session_store.update_metadata(
            thread_id,
            {PRESET_METADATA_KEY: snapshot_value},
        ):
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        return self._project_updated_session(thread_id, "thread.reconciled")

    def set_output_style(self, thread_id: str, style_name: str | None) -> Thread:
        """Switch the Session's output style; applies to the next Turn.

        Unlike an agent preset, a style changes neither the tool face nor the
        persona, so Claude Code's mid-Session switch stays safe: the stored
        composition is refreshed in place and the resident runtime rebuilds
        because its key includes the style.
        """

        session = self.session_store.get_session(thread_id)
        if session is None:
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        workspace = self._workspace_for(session)
        try:
            style = resolve_output_style(
                str(workspace),
                project_trusted=bool(session.metadata.get("project_trusted")),
                name=(
                    style_name.strip()
                    if isinstance(style_name, str) and style_name.strip()
                    else "default"
                ),
            )
        except OutputStyleError as exc:
            raise InvalidArgumentError(str(exc)) from exc
        snapshot = AgentPresetSnapshot.from_metadata(
            session.metadata.get(PRESET_METADATA_KEY)
        ) or AgentPresetSnapshot(id="output-style")
        updated = snapshot.with_output_style(
            name=style.name if style.prompt else None,
            prompt=style.prompt,
            keep=style.keep_coding_instructions,
        )
        if not self.session_store.update_metadata(
            thread_id,
            {PRESET_METADATA_KEY: updated.to_metadata()},
        ):
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        return self._project_updated_session(thread_id, "thread.reconciled")

    def add_additional_directories(
        self, thread_id: str, directories: tuple[str, ...]
    ) -> tuple[str, ...]:
        """Widen this Session's writable roots (``/add-dir`` mid-session).

        Roots are persisted by value so a resumed Session keeps the fence.
        A resident runtime rebuilds on its next Turn because the runtime key
        includes the stored roots.
        """

        session = self.session_store.get_session(thread_id)
        if session is None:
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        workspace = self._workspace_for(session)
        stored = session.metadata.get("additional_directories")
        merged = (
            [str(value) for value in stored if isinstance(value, str) and value.strip()]
            if isinstance(stored, (list, tuple))
            else []
        )
        for value in directories:
            if not isinstance(value, str) or not value.strip():
                raise InvalidArgumentError("directory must not be empty")
            candidate = Path(os.path.expanduser(value.strip()))
            if not candidate.is_absolute():
                candidate = workspace / candidate
            try:
                resolved = str(candidate.resolve(strict=True))
            except OSError as exc:
                raise InvalidArgumentError(
                    f"directory does not exist: {value}"
                ) from exc
            if not Path(resolved).is_dir():
                raise InvalidArgumentError(f"not a directory: {value}")
            if resolved not in merged:
                merged.append(resolved)
        if not self.session_store.update_metadata(
            thread_id,
            {"additional_directories": merged},
        ):
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        self._project_updated_session(thread_id, "thread.reconciled")
        return tuple(merged)

    def list_output_styles(self, project_id: str) -> dict:
        """Available styles for one project's workspace, plus the selection."""

        with self.database.read() as connection:
            project = ProjectRepository(connection).get(project_id)
        if project is None:
            raise ProjectNotFoundError(f"project not found: {project_id}")
        trusted = project.trust_state is TrustState.TRUSTED
        styles = load_output_styles(project.canonical_path, project_trusted=trusted)
        selected = selected_output_style_name(
            project.canonical_path, project_trusted=trusted
        )
        return {
            "styles": list(styles.values()),
            "selected": selected or "default",
        }

    def archive(self, thread_id: str) -> Thread:
        now = utc_now()
        if not self.session_store.update_metadata(
            thread_id,
            {
                "archived": True,
                "archived_at": now.isoformat(),
            },
        ):
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        return self._project_updated_session(thread_id, "thread.archived")

    def forget(self, thread_id: str) -> None:
        """Drop process-local resume context after permanent deletion."""

        self._workspace_overrides.pop(thread_id, None)

    def fork(self, thread_id: str, *, title: str | None = None) -> Thread:
        source = self.session_store.get_session(thread_id)
        if source is None:
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        fork_title = title.strip() if title is not None else f"Fork of {source.title}"
        if not fork_title:
            raise InvalidArgumentError("thread title must not be empty")
        forked = self.session_store.branch_session(
            source.session_id,
            from_message_index=len(source.messages),
            title=fork_title,
        )
        if forked is None:  # pragma: no cover - source was read under the same store
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        metadata = {
            **source.metadata,
            "kind": _DESKTOP_KIND,
            "parent_session_id": source.session_id,
            "branched_from": source.session_id,
            "branched_at_message": len(source.messages),
            "archived": False,
            "archived_at": None,
            # A fork is a new Session. Never carry an access grant, especially
            # Full Access, into it without a fresh explicit user selection.
            "access_preset_override": None,
        }
        self.session_store.update_metadata(forked.session_id, metadata)
        forked = self.session_store.get_session(forked.session_id)
        assert forked is not None
        thread, _changed = self._ensure_projection(
            forked,
            event_type="thread.created",
        )
        return thread

    def _project_updated_session(self, session_id: str, event_type: str) -> Thread:
        session = self.session_store.get_session(session_id)
        if session is None:  # pragma: no cover - guarded by the mutation
            raise ThreadNotFoundError(f"thread not found: {session_id}")
        thread, _changed = self._ensure_projection(session, event_type=event_type)
        return thread
