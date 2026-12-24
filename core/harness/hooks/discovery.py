"""Hook discovery — parse ``hooks.json`` into runnable handlers (C3).

Adapted from the reference agent's ``hooks/src/engine/discovery.rs``. The
enterprise-only machinery there (MDM / managed requirements) does not apply to
DeepCode and is left out. Project hooks are gated by a digest of their
declarations instead (see :mod:`core.harness.hooks.trust`): given a
:class:`ProjectHookApproval`, project hooks whose current digest is not the
approved one are skipped. The config shape both agents share:

    {
      "hooks": {
        "PreToolUse": [
          { "matcher": "Bash",
            "hooks": [ { "type": "command", "command": "...", "timeout": 60 } ] }
        ]
      }
    }

Sources are read lowest-precedence first so ``display_order`` — which fixes the
fold order when several hooks fire for one event — is stable and deterministic:

    1. user     ``~/.deepcode/hooks.json``
    2. user     ``~/.claude/settings.json``  (Claude-Code-compatible)
    3. project  ``<workspace>/.deepcode/hooks.json``
    4. project  ``<workspace>/.claude/settings.json``  (Claude-Code-compatible)
    5. project  ``<workspace>/.claude/settings.local.json``

``CLAUDE_CONFIG_DIR`` overrides the user Claude directory. Claude's
``disableAllHooks`` is honoured when it appears in a source this engine may
load (the user file always; project files only when the project is trusted).

``type: command`` handlers run as before. ``prompt`` / ``agent`` handlers are
model-backed: the session supplies a prompt runner at runtime, and the model's
stdout-shaped reply is decoded with the same per-event contract.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from core.harness.hooks.events import (
    HOOK_EVENT_NAMES,
    matcher_applies_to_event,
    validate_matcher,
)
from core.harness.hooks.trust import (
    MISSING,
    UNREADABLE,
    ProjectHookApproval,
    canonical_declaration,
    digest_declarations,
)

_DEFAULT_TIMEOUT_SEC = 600
_SESSION_END_DEFAULT_TIMEOUT_SEC = 2
_SESSION_END_MAX_TIMEOUT_SEC = 60


@dataclass(slots=True)
class Handler:
    """One discovered, runnable hook: an external command bound to an event."""

    event_name: str
    matcher: str | None
    command: str
    timeout_sec: int
    source: str  # "user" | "project" — for reporting only
    source_path: str
    display_order: int
    # ``command`` (default) executes a shell command; ``prompt`` / ``agent``
    # ask the session's model to judge the event. ``prompt`` carries the
    # instruction text for the model-backed types.
    handler_type: str = "command"
    prompt: str | None = None
    # Explicit ordering above declaration order: higher speaks first. Default 0 keeps
    # every pre-existing config byte-for-byte on declaration order (see ``_fold``).
    priority: int = 0
    status_message: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    # Fire-and-forget (Claude-Code-compatible ``"async": true``): the engine
    # spawns the command in the background and does not await it or fold its
    # decision. Async hooks can observe (telemetry, indexing) but can never
    # block, rewrite input, or inject context.
    async_: bool = False
    # Workspace-supplied config from an untrusted project: discovered so callers
    # can show what the workspace is asking for, never dispatched by the engine.
    blocked: bool = False
    # Position of this handler's matcher-group inside its event array. Editing
    # APIs (``hooks/upsert``/``hooks/remove``) address groups by this index.
    group_index: int = 0
    # Position of this handler inside its matcher-group's ``hooks`` array, so
    # a Claude-style multi-handler group can be edited without dropping its
    # sibling handlers.
    handler_index: int = 0


@dataclass(slots=True)
class DiscoveryResult:
    handlers: list[Handler]
    warnings: list[str]
    # Digest of the project hook declarations these handlers were read from.
    project_digest: str = ""
    # True when project hooks exist but were left out as unapproved.
    project_hooks_skipped: bool = False


def _claude_config_dir(home_dir: Path) -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if override:
        try:
            return Path(os.path.expanduser(override))
        except (OSError, RuntimeError):
            pass
    return home_dir / ".claude"


def _hook_source_files(workspace: str, home: str | None) -> list[tuple[Path, str]]:
    """The (path, source-label) list, lowest precedence first."""
    home_dir = Path(home) if home is not None else Path.home()
    ws = Path(workspace)
    claude_dir = _claude_config_dir(home_dir)
    return [
        (home_dir / ".deepcode" / "hooks.json", "user"),
        (claude_dir / "settings.json", "user"),
        (ws / ".deepcode" / "hooks.json", "project"),
        (ws / ".claude" / "settings.json", "project"),
        (ws / ".claude" / "settings.local.json", "project"),
    ]


def discover_hooks(
    workspace: str,
    home: str | None = None,
    *,
    project_trusted: bool = False,
    project_hook_approval: ProjectHookApproval | None = None,
) -> DiscoveryResult:
    """Discover all configured hook handlers for ``workspace``.

    Returns a :class:`DiscoveryResult`; an empty ``handlers`` list means the
    feature is dormant (no config files), which callers use to skip hook wiring
    entirely so a project with no hooks pays zero cost.

    Two gates apply to workspace-supplied code, and both must pass:

    ``project_trusted`` — project config (``<workspace>/.deepcode/hooks.json``
    and ``<workspace>/.claude/settings.json``) is *workspace-supplied code*, so
    it is only executable when the project is trusted. Untrusted project
    handlers are still discovered and reported — callers can show what the
    workspace is asking for — but they carry ``blocked=True`` and the engine
    refuses to dispatch them. This mirrors how MCP servers from an untrusted
    project are listed with ``configuration_state="blocked"`` rather than
    hidden. User-level config (``~/.deepcode/hooks.json``) is the operator's
    own machine and is never gated.

    ``project_hook_approval`` — project hooks run only if the digest of the
    declarations read here equals the approved digest. Otherwise they are left
    out and one warning says so; the user's own hooks are never gated. The
    digest is taken from the same bytes the handlers are built from, so a file
    edited mid-discovery cannot slip in under an older approval.
    """
    warnings: list[str] = []
    loaded: list[tuple[Path, str, dict | None]] = []
    declarations: list[tuple[str, bytes]] = []
    disable_all = False
    workspace_root = Path(workspace)
    for path, source in _hook_source_files(workspace, home):
        events, canonical, file_disables = _load_hook_events(path, warnings)
        if source == "project" and (
            path.is_file() or path.name != "settings.local.json"
        ):
            # The optional local file joins the digest only once it exists, so
            # adding support for it does not invalidate existing approvals.
            label = path.relative_to(workspace_root).as_posix()
            declarations.append((label, canonical))
        if file_disables and (source == "user" or project_trusted):
            disable_all = True
        loaded.append((path, source, events))
    digest = digest_declarations(declarations)
    if disable_all:
        warnings.append(
            "hooks are disabled by disableAllHooks in the loaded Claude settings"
        )
        return DiscoveryResult(
            handlers=[],
            warnings=warnings,
            project_digest=digest,
        )

    handlers: list[Handler] = []
    order = 0
    for path, source, events in loaded:
        if not events:
            continue
        blocked = source == "project" and not project_trusted
        blocked_reported = False
        for event_name, groups in events.items():
            if event_name not in HOOK_EVENT_NAMES:
                # Still not dispatched -- a config written for a newer engine must
                # not break this one -- but no longer silent.  Measured 2026-09-27:
                # this project declared a cerebellum failure-signal hook under
                # ``OnError``, a key the engine never dispatches, so the hook was
                # dead config: ``skill_signals`` stayed 0 and the whole
                # self-evolution chain behind it (proposals, gate runs, lineage)
                # was empty, with no symptom anywhere a user would look.
                warnings.append(
                    f"{path}: hook event {event_name!r} is never dispatched by this "
                    f"engine, so its hooks cannot run (known events: "
                    f"{', '.join(HOOK_EVENT_NAMES)})"
                )
                continue
            for group_index, group in enumerate(groups):
                before = len(handlers)
                order = _append_group(
                    handlers,
                    warnings,
                    event_name,
                    group,
                    source,
                    path,
                    order,
                    blocked=blocked,
                    group_index=group_index,
                )
                if blocked and len(handlers) > before and not blocked_reported:
                    blocked_reported = True
                    warnings.append(
                        f"project hooks in {path} are blocked: "
                        "the project is not trusted"
                    )

    skipped = False
    if (
        project_hook_approval is not None
        and project_hook_approval.approved_digest != digest
        and any(handler.source == "project" for handler in handlers)
    ):
        handlers = [handler for handler in handlers if handler.source != "project"]
        skipped = True
        warnings.append(
            "Project hooks were not run: the hooks declared in .deepcode/"
            "hooks.json or .claude/settings.json are new or changed since they "
            "were approved. Run `deepcode hooks approve` in this project to "
            "enable them."
        )
    return DiscoveryResult(
        handlers=handlers,
        warnings=warnings,
        project_digest=digest,
        project_hooks_skipped=skipped,
    )


def project_declaration_digest(workspace: str) -> str:
    """Digest of ``workspace``'s project hook declarations, without warnings."""
    workspace_root = Path(workspace)
    declarations = [
        (path.relative_to(workspace_root).as_posix(), _load_hook_events(path, [])[1])
        for path, source in _hook_source_files(workspace, None)
        if source == "project"
        and (path.is_file() or path.name != "settings.local.json")
    ]
    return digest_declarations(declarations)


def _load_hook_events(
    path: Path, warnings: list[str]
) -> tuple[dict | None, bytes, bool]:
    """Read one config file: ``hooks``, canonical declarations, disable flag."""
    if not path.is_file():
        return None, MISSING, False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warnings.append(f"failed to read hooks config {path}: {exc}")
        return None, UNREADABLE, False
    canonical = canonical_declaration(data)
    if not isinstance(data, dict):
        return None, canonical, False
    disable_all = data.get("disableAllHooks") is True
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return None, canonical, disable_all
    return hooks, canonical, disable_all


def _append_group(
    handlers: list[Handler],
    warnings: list[str],
    event_name: str,
    group: object,
    source: str,
    path: Path,
    order: int,
    blocked: bool = False,
    group_index: int = 0,
) -> int:
    """Append every command handler in one matcher-group; return the next order."""
    if not isinstance(group, dict):
        warnings.append(f"skipping non-object hook group for {event_name} in {path}")
        return order
    raw_matcher = group.get("matcher")
    matcher = matcher_applies_to_event(
        event_name, raw_matcher if isinstance(raw_matcher, str) else None
    )
    if matcher is not None:
        err = validate_matcher(matcher)
        if err is not None:
            warnings.append(f"invalid matcher {matcher!r} in {path}: {err}")
            return order
    raw_handlers = group.get("hooks", []) or []
    if not isinstance(raw_handlers, list):
        warnings.append(f"skipping non-array hook handlers for {event_name} in {path}")
        return order
    for handler_index, handler in enumerate(raw_handlers):
        if not isinstance(handler, dict):
            continue
        htype = handler.get("type", "command")
        if not isinstance(htype, str) or htype not in {
            "command",
            "prompt",
            "agent",
        }:
            warnings.append(f"skipping {htype!r} hook in {path}: unsupported hook type")
            continue
        is_async = bool(handler.get("async"))
        command = handler.get("command")
        prompt = handler.get("prompt")
        if htype == "command":
            if not isinstance(command, str) or not command.strip():
                warnings.append(f"skipping empty hook command in {path}")
                continue
        else:
            if not isinstance(prompt, str) or not prompt.strip():
                warnings.append(f"skipping empty {htype} hook prompt in {path}")
                continue
            command = ""
        timeout = handler.get("timeout")
        if event_name == "SessionEnd":
            default_timeout = _SESSION_END_DEFAULT_TIMEOUT_SEC
        elif htype == "command":
            default_timeout = _DEFAULT_TIMEOUT_SEC
        else:
            # Model-backed hooks are a single short judgment call, not a job.
            default_timeout = 60
        try:
            timeout_sec = (
                max(1, int(timeout)) if timeout is not None else default_timeout
            )
        except (TypeError, ValueError):
            timeout_sec = default_timeout
        if event_name == "SessionEnd":
            timeout_sec = min(timeout_sec, _SESSION_END_MAX_TIMEOUT_SEC)
        # Junk falls back to 0 silently, mirroring ``timeout`` above: a bad priority
        # must not drop a handler that is otherwise perfectly runnable.
        try:
            priority = int(handler.get("priority", 0))
        except (TypeError, ValueError):
            priority = 0
        status_message = handler.get("statusMessage") or handler.get("status_message")
        handlers.append(
            Handler(
                event_name=event_name,
                matcher=matcher,
                command=command,
                timeout_sec=timeout_sec,
                source=source,
                source_path=str(path),
                display_order=order,
                handler_type=htype,
                prompt=prompt if isinstance(prompt, str) else None,
                priority=priority,
                status_message=status_message
                if isinstance(status_message, str)
                else None,
                async_=is_async,
                blocked=blocked,
                group_index=group_index,
                handler_index=handler_index,
            )
        )
        order += 1
    return order
