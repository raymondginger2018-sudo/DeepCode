"""Pure Thread projection metadata helpers extracted from ThreadService."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

from core.agent_presets import AgentPresetError, resolve_agent_preset
from core.application.errors import (
    ConflictError,
    InvalidArgumentError,
    WorkspaceOutOfScopeError,
)
from core.config import ConfigError, load_config_for_workspace
from core.domain.common import utc_now
from core.domain.execution_profile import (
    MAX_CONTEXT_WINDOW_TOKENS,
    MIN_CONTEXT_WINDOW_TOKENS,
    ExecutionSelection,
)
from core.domain.execution_security import (
    ExecutionAccessPreset,
    ExecutionSecurityProfile,
    parse_access_preset_override,
)
from core.domain.runtime_coordination import ExecutionClass
from core.domain.thread import ThreadMode
from core.persistence.thread_repository import ThreadRepository
from core.providers.reasoning import normalize_reasoning_effort
from core.sessions import Session, SessionMessage

logger = logging.getLogger(__name__)


class ThreadProjectionFieldsMixin:
    @staticmethod
    def _parent_for(metadata: dict, threads: ThreadRepository) -> str | None:
        raw = metadata.get("parent_session_id") or metadata.get("branched_from")
        if not raw:
            return None
        parent_id = str(raw)
        return parent_id if threads.get(parent_id) is not None else None

    @staticmethod
    def _mode_for(session: Session) -> ThreadMode:
        metadata = session.metadata or {}
        inferred = (
            ThreadMode.PAPER
            if any(task.task_kind == "paper" for task in session.tasks)
            else ThreadMode.CODE
        )
        raw = str(metadata.get("mode") or inferred)
        try:
            return ThreadMode(raw)
        except ValueError:
            return ThreadMode.CODE

    @staticmethod
    def _model_for(metadata: dict) -> str | None:
        raw = metadata.get("model")
        if raw is None:
            return None
        return str(raw).strip() or None

    @staticmethod
    def _connection_for(metadata: dict) -> str | None:
        raw = metadata.get("connection_id") or metadata.get("connectionId")
        if raw is None:
            return None
        return str(raw).strip().lower() or None

    @staticmethod
    def _reasoning_for(metadata: dict) -> str | None:
        raw = metadata.get("reasoning_effort") or metadata.get("reasoningEffort")
        return normalize_reasoning_effort(str(raw)) if raw is not None else None

    @staticmethod
    def _context_window_for(metadata: dict) -> int | None:
        raw = metadata.get("context_window") or metadata.get("contextWindow")
        if (
            isinstance(raw, bool)
            or not isinstance(raw, int)
            or raw < MIN_CONTEXT_WINDOW_TOKENS
            or raw > MAX_CONTEXT_WINDOW_TOKENS
        ):
            return None
        return raw

    @staticmethod
    def _normalize_context_window(value: int | None) -> int | None:
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int)
        ):
            raise InvalidArgumentError("context_window must be an integer or None")
        try:
            return ExecutionSelection(context_window=value).normalized().context_window
        except ValueError as exc:
            raise InvalidArgumentError(str(exc)) from exc

    @staticmethod
    def _access_preset_for(metadata: dict) -> ExecutionAccessPreset | None:
        try:
            return parse_access_preset_override(metadata)
        except ValueError:
            # Keep the application recoverable while never interpreting
            # damaged metadata as inheritance (which could resolve to Full
            # access). Admission still rejects the corrupt canonical value
            # until the user saves a valid Session selection.
            return ExecutionAccessPreset.ASK

    @staticmethod
    def _execution_security_for(
        messages: list[SessionMessage],
    ) -> ExecutionSecurityProfile | None:
        """Recover one canonical Turn snapshot without guessing on damage."""

        selected: ExecutionSecurityProfile | None = None
        for message in messages:
            metadata = message.metadata or {}
            if "executionSecurityProfile" not in metadata:
                continue
            raw = metadata["executionSecurityProfile"]
            if raw is None:
                # Explicit null is the canonical representation of an older
                # Turn that predates complete security snapshots.
                continue
            parsed = ExecutionSecurityProfile.from_dict(raw)
            if parsed is None:
                raise ConflictError(
                    "canonical Session contains an invalid execution security "
                    "profile; projection rebuild stopped fail-closed"
                )
            if selected is not None and parsed != selected:
                raise ConflictError(
                    "canonical Session contains conflicting execution security "
                    "profiles for one Turn"
                )
            selected = parsed
        return selected

    @staticmethod
    def _goal_id_for(messages: list[SessionMessage]) -> str | None:
        selected: str | None = None
        for message in messages:
            raw = (message.metadata or {}).get("goalId")
            if raw is None:
                continue
            candidate = str(raw).strip()
            if not candidate.startswith("goal_"):
                raise ConflictError("canonical Session contains an invalid goalId")
            if selected is not None and candidate != selected:
                raise ConflictError(
                    "canonical Session contains conflicting goalId values"
                )
            selected = candidate
        return selected

    @staticmethod
    def _execution_class_for(messages: list[SessionMessage]) -> ExecutionClass:
        selected: ExecutionClass | None = None
        for message in messages:
            raw = (message.metadata or {}).get("executionClass")
            if raw is None:
                continue
            try:
                candidate = ExecutionClass(str(raw))
            except ValueError as exc:
                raise ConflictError(
                    "canonical Session contains an invalid executionClass"
                ) from exc
            if selected is not None and candidate is not selected:
                raise ConflictError(
                    "canonical Session contains conflicting executionClass values"
                )
            selected = candidate
        return selected or ExecutionClass.INTERACTIVE

    @staticmethod
    def _parse_time(raw: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
        except (TypeError, ValueError):
            return utc_now()

    @staticmethod
    def _is_within(workspace: Path, project: Path) -> bool:
        workspace = workspace.expanduser().resolve(strict=False)
        project = project.expanduser().resolve(strict=False)
        return workspace == project or workspace.is_relative_to(project)

    @staticmethod
    def _existing_directory(path: str) -> Path:
        if not str(path).strip():
            raise InvalidArgumentError("workspace path must not be empty")
        try:
            workspace = Path(path).expanduser().resolve(strict=True)
        except OSError as exc:
            raise InvalidArgumentError(
                f"workspace path does not exist: {path}"
            ) from exc
        if not workspace.is_dir():
            raise InvalidArgumentError("workspace path must be a directory")
        return workspace

    @classmethod
    def _workspace_within(cls, workspace_path: str, project_path: str) -> Path:
        workspace = cls._existing_directory(workspace_path)
        if not cls._is_within(workspace, Path(project_path)):
            raise WorkspaceOutOfScopeError(
                f"workspace is outside project boundary: {workspace}"
            )
        return workspace

    @staticmethod
    def _configured_default_preset(workspace: Path):
        """The configured default composition for new Sessions, if usable.

        Failures are deliberately swallowed: a stale preset name (or an
        unreadable config) must never block creating a Session — it simply
        starts with the default composition, and the roster view is where a
        broken preset gets surfaced.
        """
        try:
            configured = load_config_for_workspace(
                workspace
            ).agents.defaults.default_preset
        except ConfigError:
            return None
        if configured is None or not configured.strip():
            return None
        try:
            return resolve_agent_preset(configured.strip(), workspace)
        except AgentPresetError:
            logger.warning(
                "configured default agent preset %r is not resolvable; "
                "starting the Session without it",
                configured,
            )
            return None
