"""Lifecycle Hook views (list/approve/edit) plus Skill-service compatibility."""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

from core.application.errors import InvalidArgumentError
from core.application.project_service import ProjectService, approved_hooks_digest
from core.domain.project import TrustState
from core.harness.hooks import discover_hooks
from core.harness.hooks.discovery import _hook_source_files
from core.harness.hooks.events import HOOK_EVENT_NAMES, validate_matcher
from core.application.skill_service import (
    SkillDetail,
    SkillDiscovery,
    SkillService,
)


MAX_HOOK_HANDLERS = 500
MAX_DISCOVERY_WARNINGS = 100


_HOOK_LOCKS_GUARD = threading.Lock()
_HOOK_FILE_LOCKS: dict[str, threading.RLock] = {}


def _hook_file_lock(path: Path) -> threading.RLock:
    """One lock per hooks file so concurrent read-modify-writes do not race."""
    key = os.path.normcase(os.path.abspath(str(path)))
    with _HOOK_LOCKS_GUARD:
        lock = _HOOK_FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _HOOK_FILE_LOCKS[key] = lock
        return lock


def _same_file_path(left: Path, right: Path) -> bool:
    try:
        resolved_left = left.expanduser().resolve(strict=False)
        resolved_right = right.expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    return os.path.normcase(str(resolved_left)) == os.path.normcase(
        str(resolved_right)
    )


@dataclass(frozen=True, slots=True)
class HookInfo:
    event_name: str
    matcher: str | None
    command: str
    timeout_seconds: int
    source: str
    source_path: str
    display_order: int
    status_message: str | None
    # Position of the matcher-group inside the event array in its source file.
    group_index: int
    # Position of this handler inside the matcher-group in its source file.
    handler_index: int
    # True when the project is untrusted: the workspace declares this hook, but
    # no session will run it (mirrors MCP's "blocked" configuration state).
    blocked: bool


@dataclass(frozen=True, slots=True)
class ProjectHooksApproval:
    """Whether the project's own hooks will run on the next Turn.

    ``status`` is ``none`` when the project declares no runnable hooks,
    ``approved`` when ``digest`` is the approved one, else ``unapproved``.
    """

    digest: str
    approved_digest: str | None
    status: str


@dataclass(frozen=True, slots=True)
class HookDiscovery:
    hooks: tuple[HookInfo, ...]
    warnings: tuple[str, ...]
    truncated: bool
    project_hooks: ProjectHooksApproval


class ExtensionService:
    """Expose the exact discovery inputs used by Agent Sessions."""

    def __init__(self, projects: ProjectService, skills: SkillService) -> None:
        self.projects = projects
        self._skills = skills

    def skills(self, project_id: str) -> SkillDiscovery:
        return self._skills.list(project_id)

    def skill(self, project_id: str, identifier: str) -> SkillDetail:
        return self._skills.read(project_id, identifier)

    def hooks(
        self, project_id: str, *, workspace: str | None = None
    ) -> HookDiscovery:
        """Every hook the project's sessions would discover, project hooks
        included whether or not they are approved, plus their approval."""
        project = self.projects.read(project_id)
        root = self._workspace_root(project_id, workspace)
        discovery = discover_hooks(
            str(root),
            project_trusted=project.trust_state is TrustState.TRUSTED,
        )
        visible = discovery.handlers[:MAX_HOOK_HANDLERS]
        digest = discovery.project_digest
        approved = approved_hooks_digest(project)
        if approved is None and project.trust_state is TrustState.TRUSTED:
            # The next Turn adopts these (ProjectService.hook_approval).
            approved = digest
        if not any(handler.source == "project" for handler in discovery.handlers):
            status = "none"
        elif approved == digest:
            status = "approved"
        else:
            status = "unapproved"
        return HookDiscovery(
            hooks=tuple(
                HookInfo(
                    event_name=handler.event_name,
                    matcher=handler.matcher,
                    command=handler.command,
                    timeout_seconds=handler.timeout_sec,
                    source=handler.source,
                    source_path=handler.source_path,
                    display_order=handler.display_order,
                    status_message=handler.status_message,
                    group_index=handler.group_index,
                    handler_index=handler.handler_index,
                    blocked=handler.blocked,
                )
                for handler in visible
            ),
            warnings=_bounded_warnings(discovery.warnings),
            truncated=len(discovery.handlers) > len(visible),
            project_hooks=ProjectHooksApproval(
                digest=digest,
                approved_digest=approved,
                status=status,
            ),
        )

    def approve_hooks(
        self,
        project_id: str,
        digest: str,
        *,
        workspace: str | None = None,
    ) -> HookDiscovery:
        """Approve the project hooks listed under ``digest``; list them again."""
        root = self._workspace_root(project_id, workspace)
        if workspace is not None:
            self.projects.approve_hooks(project_id, digest, workspace=str(root))
        else:
            self.projects.approve_hooks(project_id, digest)
        return self._list_hooks(project_id, workspace)

    def _list_hooks(
        self, project_id: str, workspace: str | None
    ) -> HookDiscovery:
        if workspace is None:
            return self.hooks(project_id)
        return self.hooks(project_id, workspace=workspace)

    def upsert_hook(
        self,
        project_id: str,
        *,
        event: str,
        matcher: str | None,
        handler: dict,
        scope: str = "user",
        index: int | None = None,
        source_path: str | None = None,
        handler_index: int | None = None,
        workspace: str | None = None,
    ) -> HookDiscovery:
        """Add or edit one handler in a hooks file.

        Without ``index`` a new matcher-group is appended. With ``index`` and
        no ``handler_index`` a single-handler group is replaced wholesale
        (compatibility); a multi-handler group keeps its sibling handlers and
        appends the new one. With ``handler_index`` only that handler changes.
        """
        event = self._validated_event(event)
        matcher_text = (matcher or "").strip()
        if matcher_text:
            error = validate_matcher(matcher_text)
            if error is not None:
                raise InvalidArgumentError(f"invalid hook matcher: {error}")
        if handler_index is not None and index is None:
            raise InvalidArgumentError("handlerIndex requires a matcher-group index")
        validated_handler = self._validated_handler(handler)
        entry = {"matcher": matcher_text, "hooks": [validated_handler]}
        path = self._hooks_file(
            project_id, scope, source_path=source_path, workspace=workspace
        )
        with _hook_file_lock(path):
            data = self._read_hooks_file(path)
            groups = self._event_groups(data, event, create=True)
            if index is None:
                groups.append(entry)
            else:
                if not 0 <= index < len(groups):
                    raise InvalidArgumentError(
                        f"{event} has no matcher-group at index {index}"
                    )
                existing = groups[index]
                if not isinstance(existing, dict):
                    raise InvalidArgumentError(
                        f"{event} matcher-group at index {index} is not an object"
                    )
                existing_handlers = existing.get("hooks")
                if existing_handlers is None:
                    existing_handlers = []
                if not isinstance(existing_handlers, list):
                    raise InvalidArgumentError(
                        f"{event} matcher-group at index {index} has invalid hooks"
                    )
                if handler_index is None:
                    if len(existing_handlers) > 1:
                        existing_handlers.append(validated_handler)
                        existing["hooks"] = existing_handlers
                        if matcher is not None:
                            existing["matcher"] = matcher_text
                    else:
                        groups[index] = entry
                else:
                    if not 0 <= handler_index < len(existing_handlers):
                        raise InvalidArgumentError(
                            f"{event} matcher-group {index} has no handler at "
                            f"index {handler_index}"
                        )
                    existing_handlers[handler_index] = validated_handler
                    existing["hooks"] = existing_handlers
                    if matcher is not None:
                        existing["matcher"] = matcher_text
            self._write_hooks_file(path, data)
        return self._list_hooks(project_id, workspace)

    def remove_hook(
        self,
        project_id: str,
        *,
        event: str,
        index: int,
        scope: str = "user",
        source_path: str | None = None,
        handler_index: int | None = None,
        workspace: str | None = None,
    ) -> HookDiscovery:
        """Remove a matcher-group, or one handler when ``handler_index`` is given."""
        event = self._validated_event(event)
        path = self._hooks_file(
            project_id, scope, source_path=source_path, workspace=workspace
        )
        with _hook_file_lock(path):
            data = self._read_hooks_file(path)
            groups = self._event_groups(data, event, create=False)
            if not 0 <= index < len(groups):
                raise InvalidArgumentError(
                    f"{event} has no matcher-group at index {index}"
                )
            if handler_index is None:
                groups.pop(index)
            else:
                group = groups[index]
                if not isinstance(group, dict):
                    raise InvalidArgumentError(
                        f"{event} matcher-group at index {index} is not an object"
                    )
                handlers = group.get("hooks")
                if not isinstance(handlers, list):
                    handlers = []
                if not 0 <= handler_index < len(handlers):
                    raise InvalidArgumentError(
                        f"{event} matcher-group {index} has no handler at index "
                        f"{handler_index}"
                    )
                handlers.pop(handler_index)
                group["hooks"] = handlers
                if not handlers:
                    groups.pop(index)
            if not groups:
                data.get("hooks", {}).pop(event, None)
            self._write_hooks_file(path, data)
        return self._list_hooks(project_id, workspace)

    def _hooks_file(
        self,
        project_id: str,
        scope: str,
        *,
        source_path: str | None = None,
        workspace: str | None = None,
    ) -> Path:
        if scope not in {"user", "project"}:
            raise InvalidArgumentError("hook scope must be 'user' or 'project'")
        if source_path is not None and str(source_path).strip():
            candidate = Path(str(source_path)).expanduser()
            if not candidate.is_absolute():
                raise InvalidArgumentError("sourcePath must be an absolute path")
            root = self._workspace_root(project_id, workspace)
            for allowed, _label in _hook_source_files(str(root), None):
                if _same_file_path(allowed, candidate):
                    return allowed
            raise InvalidArgumentError(
                f"sourcePath is not a hooks config file for this workspace: {source_path}"
            )
        if scope == "project":
            return self._workspace_root(project_id, workspace) / ".deepcode" / "hooks.json"
        return Path.home() / ".deepcode" / "hooks.json"

    def _read_hooks_file(self, path: Path) -> dict:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InvalidArgumentError(f"cannot read hooks config {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise InvalidArgumentError(f"hooks config {path} must be a JSON object")
        return data

    def _write_hooks_file(self, path: Path, data: dict) -> None:
        temporary: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(
                f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            )
            payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            with open(temporary, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            temporary = None
        except OSError as exc:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            raise InvalidArgumentError(f"cannot write hooks config {path}: {exc}") from exc

    def _event_groups(self, data: dict, event: str, *, create: bool) -> list:
        hooks = data.get("hooks")
        if hooks is None:
            if not create:
                raise InvalidArgumentError(f"no hooks configured for {event}")
            hooks = data["hooks"] = {}
        if not isinstance(hooks, dict):
            raise InvalidArgumentError("hooks config 'hooks' must be an object")
        groups = hooks.get(event)
        if groups is None:
            if not create:
                raise InvalidArgumentError(f"no hooks configured for {event}")
            groups = hooks[event] = []
        if not isinstance(groups, list):
            raise InvalidArgumentError(f"hooks config {event} must be an array")
        return groups

    @staticmethod
    def _validated_event(event: str) -> str:
        if event not in HOOK_EVENT_NAMES:
            raise InvalidArgumentError(
                f"unknown hook event {event!r}; expected one of {', '.join(HOOK_EVENT_NAMES)}"
            )
        return event

    @staticmethod
    def _validated_handler(handler: dict) -> dict:
        htype = handler.get("type", "command")
        if not isinstance(htype, str) or htype not in {"command", "prompt", "agent"}:
            raise InvalidArgumentError(
                "hook type must be 'command', 'prompt', or 'agent'"
            )
        entry: dict = {"type": htype}
        if htype == "command":
            command = handler.get("command")
            if not isinstance(command, str) or not command.strip():
                raise InvalidArgumentError("command hooks require a non-empty command")
            entry["command"] = command.strip()
        else:
            prompt = handler.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                raise InvalidArgumentError(f"{htype} hooks require a non-empty prompt")
            entry["prompt"] = prompt.strip()
        timeout = handler.get("timeout")
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
                raise InvalidArgumentError("hook timeout must be a positive integer")
            entry["timeout"] = timeout
        if handler.get("async") is True:
            entry["async"] = True
        if "priority" in handler:
            priority = handler["priority"]
            if isinstance(priority, bool) or not isinstance(priority, int):
                raise InvalidArgumentError("hook priority must be an integer")
            entry["priority"] = priority
        status_message = handler.get("statusMessage")
        if status_message is not None:
            if not isinstance(status_message, str) or not status_message.strip():
                raise InvalidArgumentError("statusMessage must be a non-empty string")
            entry["statusMessage"] = status_message.strip()
        return entry

    def _workspace_root(
        self, project_id: str, workspace: str | None = None
    ) -> Path:
        if workspace is None:
            return self._project_root(project_id)
        try:
            root = Path(workspace).expanduser().resolve(strict=True)
        except OSError as exc:
            raise InvalidArgumentError(
                f"workspace path does not exist: {workspace}"
            ) from exc
        if not root.is_dir():
            raise InvalidArgumentError("workspace path must be a directory")
        return root

    def _project_root(self, project_id: str) -> Path:
        project = self.projects.read(project_id)
        try:
            root = Path(project.canonical_path).resolve(strict=True)
        except OSError as exc:
            raise InvalidArgumentError(
                f"project path does not exist: {project.canonical_path}"
            ) from exc
        if not root.is_dir():
            raise InvalidArgumentError("project path must be a directory")
        return root


def _bounded_warnings(values: list[str]) -> tuple[str, ...]:
    return tuple(str(value)[:2_000] for value in values[:MAX_DISCOVERY_WARNINGS])
