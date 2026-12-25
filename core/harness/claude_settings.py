"""Claude Code permission rules, read from ``.claude/settings.json``.

DEEPCODE's native rule syntax is a nested ``{permission: {pattern: action}}``
map evaluated last-match-wins (see :mod:`core.harness.permissions`). Claude
Code uses a different, additive shape: three flat string arrays —

    "permissions": {
      "allow": ["Bash(git status:*)", "Read(./src/**)"],
      "ask":   ["Bash(git push:*)"],
      "deny":  ["Bash(rm -rf:*)", "Read(./.env*)"]
    }

— with a fixed ``deny > ask > allow`` precedence that no ordering can flip.
This module parses that shape and answers a three-valued verdict for one
tool call. It is deliberately a *compatibility* layer, not a second policy
engine: the caller (``PermissionEngine``) consults native rules first,
applies this verdict next, and keeps every boundary above it (sensitive-path
denylist, read-only preset, hook-config writes).

Two pieces carry real security weight:

* **Bash rules are segment-aware.** ``Bash(git diff:*)`` covers a compound
  line only when *every* simple command in it is covered (``git diff && git
  log``). An allow rule can never turn into a glob over the raw text — that
  is the classic ``Bash(git diff*)`` hole that also allows ``git diff; rm -rf
  /``. A line the parser cannot follow (command substitution, here-docs,
  ``for``/``if``) is matched by no prefix allow rule at all; deny and ask
  rules still scan its apparent segments, because over-matching those is
  safe.
* **Project files are trust-gated.** ``<workspace>/.claude/settings.json``
  and ``settings.local.json`` decide what runs without asking, so an
  untrusted checkout must not be able to grant itself ``Bash(*)``. Only the
  user file (``~/.claude/settings.json``) loads unconditionally; project
  files load when the caller says the workspace is trusted.

MCP tools use the same ``mcp__server__tool`` names in both products, so those
rules match by name; ``mcp__server`` (one ``__``) covers the whole server.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "ClaudeMcpServerApproval",
    "ClaudePermissionSettings",
    "ClaudeRule",
    "ClaudeRuntimeSettings",
    "load_claude_mcp_approval",
    "load_claude_permission_settings",
    "load_claude_runtime_settings",
    "parse_claude_permission_rules",
]

# ---- tool-name mapping -----------------------------------------------------

# Claude Code spells tool names in CamelCase; the kernel uses lowercase names
# (with ``_file`` / ``_bash`` variants inside the harness). A rule maps to the
# whole family so ``Read(…)`` also covers ``read_file``.
_TOOL_ALIASES: dict[str, frozenset[str]] = {
    "Bash": frozenset(
        {"bash", "exec", "execute_bash", "execute_commands", "powershell"}
    ),
    "Read": frozenset({"read", "read_file", "read_multiple_files"}),
    "Write": frozenset({"write", "write_file", "create_file"}),
    # apply_patch is DEEPCODE's structured edit tool; treating it as Edit is
    # what a Claude settings file's author means by an edit rule. Its paths are
    # read from the patch envelope, never from the raw text.
    "Edit": frozenset({"edit", "edit_file", "apply_patch", "multi_edit"}),
    "NotebookEdit": frozenset({"notebook_edit"}),
    "Grep": frozenset({"grep", "search_code"}),
    "Glob": frozenset({"glob", "file_search"}),
    "WebFetch": frozenset({"web_fetch"}),
    "WebSearch": frozenset({"web_search"}),
    "Task": frozenset({"spawn_agent", "wait_agent"}),
    "Agent": frozenset({"spawn_agent", "wait_agent"}),
    "TodoWrite": frozenset({"update_plan"}),
}

_SHELL_TOOL_NAMES = _TOOL_ALIASES["Bash"]

# Keys a shell tool keeps its command text under (same list the engine uses).
_COMMAND_KEYS = ("command", "cmd", "commands", "script")
_PATH_ARG_KEYS = ("file_path", "path", "root", "workspace_path", "target", "filename")
_PATCH_PATH_PREFIXES = (
    "*** Add File: ",
    "*** Update File: ",
    "*** Delete File: ",
    "*** Move to: ",
)

# A rule is ``Tool`` or ``Tool(pattern)``. Tool tokens may be MCP names with
# ``__`` and dashes; the argument may itself contain parentheses, so the
# closing paren is the last character.
_RULE_RE = re.compile(
    r"^([A-Za-z][A-Za-z0-9_-]*(?:__[A-Za-z0-9_-]+)*)(?:\((.*)\))?$", re.S
)


def _norm(text: str) -> str:
    return " ".join(text.split())


def _casefold(text: str) -> str:
    return text.casefold() if os.name == "nt" else text


def _is_shell(tool_name: str) -> bool:
    return tool_name in _SHELL_TOOL_NAMES or any(
        tool_name.endswith(f"_{name}") for name in _SHELL_TOOL_NAMES
    )


# ---- rule model ------------------------------------------------------------


@dataclass(frozen=True)
class ClaudeRule:
    """One entry from ``allow`` / ``ask`` / ``deny``.

    ``argument`` is ``None`` for a bare tool rule (``Bash``, ``Read``).
    ``prefix`` marks ``Bash(command:*)``: ``command`` is a literal prefix,
    matched at a word boundary, never as a glob.
    """

    raw: str
    tool: str
    argument: str | None
    prefix: bool = False

    def covers_tool(self, tool_name: str) -> bool:
        if self.tool.startswith("mcp__"):
            # ``mcp__server__tool`` names the tool; ``mcp__server`` the server.
            if self.tool.count("__") == 1:
                return tool_name.startswith(self.tool + "__")
            return tool_name == self.tool
        return tool_name in _TOOL_ALIASES.get(self.tool, ())


def parse_claude_permission_rule(raw: str) -> ClaudeRule | None:
    """Parse one rule string; ``None`` when it is not a rule we understand."""

    text = raw.strip()
    if not text:
        return None
    match = _RULE_RE.match(text)
    if match is None:
        logger.debug("claude settings: ignoring unparseable permission rule %r", raw)
        return None
    tool, argument = match.group(1), match.group(2)
    known = tool.startswith("mcp__") or tool in _TOOL_ALIASES
    if not known:
        # Unknown tools are ignored rather than guessing at their shape: a
        # rule for a tool DEEPCODE never calls is harmless to skip, and an
        # allow rule must never match something it did not name.
        return None
    if argument is not None:
        argument = argument.strip()
        if not argument:
            argument = None
    prefix = False
    if argument is not None and argument.endswith(":*"):
        prefix = True
        argument = argument[:-2].strip()
        if not argument:
            argument = None
            prefix = False
    if prefix and tool != "Bash":
        # ``X(prefix:*)`` is only defined for Bash; for other tools ``*`` is a
        # glob, which the ordinary pattern path already handles.
        prefix = False
        argument = f"{argument}*"
    if argument == "*":
        # A glob that matches everything is a bare rule in every context; for
        # Bash this also avoids treating "*" as a literal exact command.
        argument = None
        prefix = False
    return ClaudeRule(raw=raw, tool=tool, argument=argument, prefix=prefix)


def parse_claude_permission_rules(values: Iterable[Any]) -> tuple[ClaudeRule, ...]:
    rules: list[ClaudeRule] = []
    for value in values:
        if not isinstance(value, str):
            continue
        rule = parse_claude_permission_rule(value)
        if rule is not None:
            rules.append(rule)
    return tuple(rules)


# ---- settings discovery ----------------------------------------------------


@dataclass(frozen=True)
class ClaudePermissionSettings:
    """Merged ``permissions`` block of the Claude settings files on disk."""

    allow: tuple[ClaudeRule, ...] = ()
    ask: tuple[ClaudeRule, ...] = ()
    deny: tuple[ClaudeRule, ...] = ()
    default_mode: str | None = None
    # Absolute directories the file tools may write outside the workspace
    # (``permissions.additionalDirectories``). Reading outside the workspace is
    # already unrestricted; this list widens only the write fence.
    additional_directories: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.allow or self.ask or self.deny)

    # -- matching ----------------------------------------------------------

    def verdict(
        self,
        tool_name: str,
        arguments: Mapping[str, object] | None,
        *,
        cwd: str | None = None,
    ) -> tuple[str, str] | None:
        """Return ``(action, reason)`` for this call, or ``None`` if unmatched.

        ``action`` is ``"allow"`` / ``"ask"`` / ``"deny"``; the caller maps it
        to its own enum. Precedence is fixed: deny, then ask, then allow —
        which is why allow is evaluated last and requires *every* part of a
        compound Bash line to be covered.
        """

        arguments = arguments or {}
        for rule in self.deny:
            if self._covers(rule, tool_name, arguments, cwd, mode="any"):
                return "deny", f"Blocked by Claude Code permission rule `{rule.raw}`."
        for rule in self.ask:
            if self._covers(rule, tool_name, arguments, cwd, mode="any"):
                return (
                    "ask",
                    f"Your Claude Code permission rule `{rule.raw}` asks before this runs.",
                )
        if self.allow:
            if _is_shell(tool_name):
                allowed = _shell_allowed(
                    self.allow, tool_name, _command_text(arguments)
                )
            else:
                allowed = any(
                    self._covers(rule, tool_name, arguments, cwd, mode="all")
                    for rule in self.allow
                )
            if allowed:
                return (
                    "allow",
                    "Allowed by your Claude Code permission rule(s) from "
                    + ", ".join(self.sources),
                )
            if any(rule.covers_tool(tool_name) for rule in self.allow):
                return (
                    "ask",
                    "Your Claude Code allow rules name this tool but none "
                    "covers these arguments.",
                )
        return None

    def _covers(
        self,
        rule: ClaudeRule,
        tool_name: str,
        arguments: Mapping[str, object],
        cwd: str | None,
        *,
        mode: str,
    ) -> bool:
        if not rule.covers_tool(tool_name):
            return False
        if rule.argument is None:
            return True
        if _is_shell(tool_name):
            return _bash_matches(rule, _command_text(arguments), mode=mode)
        return _tool_argument_matches(rule, tool_name, arguments, cwd, mode=mode)


# ---- shell matching --------------------------------------------------------


def _command_text(arguments: Mapping[str, object]) -> str:
    for key in _COMMAND_KEYS:
        value = arguments.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, (list, tuple)):
            return "\n".join(str(part) for part in value)
    return ""


def _simple_commands(command: str) -> tuple[tuple[str, ...], ...] | None:
    """Split a shell line into simple commands, or ``None`` when unsafe.

    Lazy import: ``approval_scope`` imports this module's package sibling at
    load time, so the dependency only resolves after both are initialized.
    """

    from core.harness.approval_scope import simple_commands

    return simple_commands(command)


def _opaque_segments(command: str) -> list[str]:
    """Best-effort apparent commands of a line the parser cannot follow.

    Only deny/ask use this, where over-matching is the safe direction.
    """

    parts: list[str] = []
    for chunk in re.split(r"&&|\|\||[;|\n]", command):
        piece = chunk.strip().lstrip("(").lstrip("{").lstrip("!").strip()
        for marker in ("$(", "`", "<(", ">("):
            if piece.startswith(marker):
                piece = piece[len(marker) :].strip()
        if piece:
            parts.append(piece)
    return parts


def _literal(segment: str) -> str:
    return _norm(segment).strip("\"'")


def _prefix_covers(segment: str, prefix: str) -> bool:
    segment, prefix = _literal(segment), _norm(prefix)
    return segment == prefix or segment.startswith(prefix + " ")


def _exact(segment: str, command: str) -> bool:
    return _literal(segment) == _norm(command)


def _bash_matches(rule: ClaudeRule, command: str, *, mode: str) -> bool:
    """Whether one Bash ``deny`` / ``ask`` rule sees itself in ``command``.

    Only the ``any`` quantifier is used here: a deny or ask rule that matches
    one simple command is decisive for the whole line. Allow is decided by
    :func:`_shell_allowed`, which needs all rules at once.
    """

    argument = rule.argument
    if argument is None:
        return True
    segments = _simple_commands(command)
    if segments is None:
        # Opaque construct: scan the apparent segments of the raw text. This
        # can only over-match, which is the safe direction for deny / ask.
        apparent = _opaque_segments(command)
        return any(
            _prefix_covers(piece, argument) if rule.prefix else _exact(piece, argument)
            for piece in apparent
        )
    if not segments:
        return False
    if rule.prefix:
        return any(_prefix_covers(" ".join(words), argument) for words in segments)
    return any(_exact(" ".join(words), argument) for words in segments)


def _shell_allowed(rules: Iterable[ClaudeRule], tool_name: str, command: str) -> bool:
    """Whether the allow rules together cover the whole compound line.

    Every simple command must be covered by at least one allow rule (a bare
    ``Bash`` rule covers everything). A line the parser cannot follow is
    covered only by a bare rule or an exact whole-line rule — never by a
    prefix, so ``Bash(git diff:*)`` cannot allow ``git diff; $(rm -rf /)``.
    """

    relevant = [rule for rule in rules if rule.covers_tool(tool_name)]
    if not relevant:
        return False
    if any(rule.argument is None for rule in relevant):
        return True
    segments = _simple_commands(command)
    if segments is None:
        return any(
            not rule.prefix
            and rule.argument is not None
            and _exact(command, rule.argument)
            for rule in relevant
        )
    if not segments:
        return False
    for words in segments:
        segment = " ".join(words)
        if not any(
            _prefix_covers(segment, rule.argument)
            if rule.prefix
            else _exact(segment, rule.argument)
            for rule in relevant
            if rule.argument is not None
        ):
            return False
    return True


# ---- non-shell matching ----------------------------------------------------


def _argument_string(tool_name: str, arguments: Mapping[str, object]) -> str:
    for key in _PATH_ARG_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return " ".join(f"{key}={value}" for key, value in sorted(arguments.items()))


def _path_values(arguments: Mapping[str, object]) -> list[str]:
    """Path-like argument values, including apply_patch envelope targets."""

    found: list[str] = []

    def walk(value: object, key: str) -> None:
        if isinstance(value, Mapping):
            for name, item in value.items():
                walk(item, str(name))
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                walk(item, key)
            return
        if not isinstance(value, str) or not value.strip():
            return
        lowered = key.casefold()
        if any(token in lowered for token in ("path", "file", "dir", "root", "target")):
            found.append(value.strip())

    walk(dict(arguments), "")

    patch = arguments.get("patch")
    if isinstance(patch, str):
        for line in patch.splitlines():
            for prefix in _PATCH_PATH_PREFIXES:
                if line.startswith(prefix):
                    candidate = line[len(prefix) :].strip()
                    if candidate:
                        found.append(candidate)
                    break
    # Deduplicate, keep order.
    seen: set[str] = set()
    unique: list[str] = []
    for value in found:
        if value not in seen:
            seen.add(value)
            unique.append(value)
    return unique


def _glob_path(pattern: str, raw: str, cwd: str | None) -> bool:
    """Gitignore-ish glob match of a Claude path rule against one argument."""

    pattern = os.path.expanduser(pattern.strip())
    if not pattern:
        return False
    try:
        base = os.path.abspath(cwd) if cwd else os.getcwd()
    except (OSError, ValueError):
        return False
    candidate = os.path.expanduser(raw.strip())
    if not candidate:
        return False
    if not os.path.isabs(candidate):
        candidate = os.path.join(base, candidate)
    candidate = os.path.normpath(candidate).replace("\\", "/")
    pattern = pattern.replace("\\", "/")

    absolute = (
        pattern.startswith("/")
        or re.match(r"^[A-Za-z]:/", pattern) is not None
        or pattern.startswith("//")
    )
    if absolute:
        return fnmatch.fnmatch(_casefold(candidate), _casefold(pattern))

    normalized_base = os.path.normpath(base).replace("\\", "/")
    relative = os.path.relpath(candidate, normalized_base).replace("\\", "/")
    if relative == ".." or relative.startswith("../"):
        return False
    pattern = re.sub(r"^\./", "", pattern)
    return fnmatch.fnmatch(_casefold(relative), _casefold(pattern))


def _host(url: str) -> str:
    from urllib.parse import urlparse

    raw = url if "://" in url else f"https://{url}"
    try:
        return (urlparse(raw).hostname or "").casefold()
    except ValueError:
        return ""


def _tool_argument_matches(
    rule: ClaudeRule,
    tool_name: str,
    arguments: Mapping[str, object],
    cwd: str | None,
    *,
    mode: str,
) -> bool:
    pattern = rule.argument or ""

    if rule.tool == "WebFetch" and pattern.startswith("domain:"):
        domain = pattern[len("domain:") :].strip()
        value = arguments.get("url") or arguments.get("uri") or ""
        if not isinstance(value, str):
            return False
        host = _host(value)
        return bool(host) and fnmatch.fnmatch(host, _casefold(domain).casefold())

    paths = _path_values(arguments)
    if paths:
        hits = [glob for glob in paths if _glob_path(pattern, glob, cwd)]
        return len(hits) == len(paths) if mode == "all" else bool(hits)

    # No declared path: match the pattern as a glob over the argument string.
    # An allow only fires when the pattern actually says something; ``*``
    # behaves as documented.
    return fnmatch.fnmatch(_argument_string(tool_name, arguments), pattern)


# ---- loading ---------------------------------------------------------------


# Parsed files, keyed by path with the (mtime_ns, size) identity of the content
# read. Settings are re-read per agent construction, and a Session may build
# several; this keeps a match to three tiny stat calls.
_CACHE: dict[str, tuple[tuple[int, int], Any]] = {}


def _read_json(path: Path) -> Mapping[str, Any] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    identity = (stat.st_mtime_ns, stat.st_size)
    cached = _CACHE.get(str(path))
    if cached is not None and cached[0] == identity:
        return cached[1]
    try:
        raw = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.debug("claude settings: cannot read %s: %s", path, exc)
        data = None
    mapping = data if isinstance(data, Mapping) else None
    _CACHE[str(path)] = (identity, mapping)
    return mapping


def _settings_paths(
    workspace: str | None, *, project_trusted: bool
) -> tuple[list[Path], list[Path]]:
    """``(user_paths, project_paths)`` for the Claude settings files."""

    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    user = [home / "settings.json"]
    project: list[Path] = []
    if project_trusted and workspace:
        root = Path(workspace)
        project = [
            root / ".claude" / "settings.json",
            root / ".claude" / "settings.local.json",
        ]
    return user, project


@dataclass(frozen=True)
class ClaudeMcpServerApproval:
    """Approval state for project ``.mcp.json`` servers.

    Claude Code treats a project ``.mcp.json`` as a proposal: nothing in it
    starts until the user approves the server, either wholesale with
    ``enableAllProjectMcpServers`` or per name with
    ``enabledMcpjsonServers``. ``disabledMcpjsonServers`` always wins. The
    same three keys are read from the user settings file (always) and the
    trusted project settings files, matching the permission loader.
    """

    enable_all: bool = False
    enabled: frozenset[str] = frozenset()
    disabled: frozenset[str] = frozenset()
    sources: tuple[str, ...] = ()

    def approved(self, name: str) -> bool:
        if name in self.disabled:
            return False
        return self.enable_all or name in self.enabled

    @property
    def empty(self) -> bool:
        return not (self.enable_all or self.enabled or self.disabled)


def load_claude_mcp_approval(
    workspace: str | None,
    *,
    project_trusted: bool = False,
) -> ClaudeMcpServerApproval:
    """Merge ``.mcp.json`` approval keys from the Claude settings files."""

    user_paths, project_paths = _settings_paths(
        workspace, project_trusted=project_trusted
    )
    enable_all = False
    enabled: set[str] = set()
    disabled: set[str] = set()
    sources: list[str] = []
    for path in [*user_paths, *project_paths]:
        data = _read_json(path)
        if data is None:
            continue
        touched = False
        if data.get("enableAllProjectMcpServers") is True:
            enable_all = True
            touched = True
        for key, bucket in (
            ("enabledMcpjsonServers", enabled),
            ("disabledMcpjsonServers", disabled),
        ):
            values = data.get(key)
            if isinstance(values, list):
                for value in values:
                    if isinstance(value, str) and value.strip():
                        bucket.add(value.strip())
                        touched = True
        if touched:
            sources.append(str(path))
    return ClaudeMcpServerApproval(
        enable_all=enable_all,
        enabled=frozenset(enabled),
        disabled=frozenset(disabled),
        sources=tuple(sources),
    )


def _additional_directory(value: str, workspace: str | None) -> str:
    """Resolve one ``additionalDirectories`` entry to an absolute path.

    ``~`` and environment variables expand; a relative entry is resolved
    against the workspace (the directory the session was started in), which is
    how Claude Code reads ``../shared-libs`` from project settings.
    """

    expanded = os.path.expandvars(os.path.expanduser(value.strip()))
    candidate = Path(expanded)
    if not candidate.is_absolute():
        base = Path(workspace) if workspace else Path.cwd()
        candidate = base / candidate
    try:
        return str(candidate.resolve())
    except OSError:
        return str(candidate)


def load_claude_permission_settings(
    workspace: str | None,
    *,
    project_trusted: bool = False,
) -> ClaudePermissionSettings:
    """Merge the permission blocks of the Claude settings files on disk.

    User settings always load. Project and project-local settings load only
    when ``project_trusted`` — an untrusted checkout must not be able to
    grant itself permissions. Each file contributes its ``permissions``
    arrays in order; there is no per-file override because the merged
    verdict is precedence-fixed (deny > ask > allow).
    """

    user_paths, project_paths = _settings_paths(
        workspace, project_trusted=project_trusted
    )
    allow: list[ClaudeRule] = []
    ask: list[ClaudeRule] = []
    deny: list[ClaudeRule] = []
    mode: str | None = None
    directories: list[str] = []
    seen_directories: set[str] = set()
    sources: list[str] = []
    for path in [*user_paths, *project_paths]:
        data = _read_json(path)
        if data is None:
            continue
        permissions = data.get("permissions")
        if not isinstance(permissions, Mapping):
            continue
        sources.append(str(path))
        for key, bucket in (("allow", allow), ("ask", ask), ("deny", deny)):
            values = permissions.get(key)
            if isinstance(values, list):
                bucket.extend(parse_claude_permission_rules(values))
        raw_mode = permissions.get("defaultMode")
        if mode is None and isinstance(raw_mode, str) and raw_mode.strip():
            mode = raw_mode.strip()
        values = permissions.get("additionalDirectories")
        if isinstance(values, list):
            for value in values:
                if not isinstance(value, str) or not value.strip():
                    continue
                resolved = _additional_directory(value, workspace)
                if resolved not in seen_directories:
                    seen_directories.add(resolved)
                    directories.append(resolved)
    return ClaudePermissionSettings(
        allow=tuple(allow),
        ask=tuple(ask),
        deny=tuple(deny),
        default_mode=mode,
        additional_directories=tuple(directories),
        sources=tuple(sources),
    )


# ---- runtime / retention keys ----------------------------------------------


@dataclass(frozen=True)
class ClaudeRuntimeSettings:
    """Top-level Claude settings DEEPCODE acts on outside the permission layer.

    ``cleanup_period_days`` is ``None`` when no settings file sets it and
    ``0`` means "keep transcripts forever" — Claude Code's own meaning of the
    key. DEEPCODE deliberately has no 30-day default: transcripts are only
    pruned when a user explicitly asks for it with a positive value.

    ``include_co_authored_by`` is ``None`` when unset; DEEPCODE does not add a
    commit trailer unless a file turns it on.
    """

    cleanup_period_days: int | None = None
    include_co_authored_by: bool | None = None
    sources: tuple[str, ...] = ()

    def commit_attribution_instruction(self) -> str | None:
        """Prompt instruction for ``includeCoAuthoredBy: true``, else ``None``.

        ``false`` needs no instruction: DEEPCODE never adds the trailer on its
        own, so the documented outcome already matches.
        """

        if self.include_co_authored_by is not True:
            return None
        return (
            "When you create a git commit, end the commit message with a blank "
            "line followed by the trailer "
            "`Co-Authored-By: DEEPCODE <noreply@deepcode.ai>`."
        )


def load_claude_runtime_settings(
    workspace: str | None,
    *,
    project_trusted: bool = False,
) -> ClaudeRuntimeSettings:
    """Read ``cleanupPeriodDays`` / ``includeCoAuthoredBy`` from Claude files.

    Same discovery and trust rules as the permission loader: the user file
    always loads, project files only for a trusted workspace. Later files win
    (user → project → project-local), matching Claude Code's write precedence
    for scalar keys. Unknown or malformed values are ignored rather than
    guessed at; in particular a non-integer ``cleanupPeriodDays`` never
    triggers deletion.
    """

    user_paths, project_paths = _settings_paths(
        workspace, project_trusted=project_trusted
    )
    cleanup_days: int | None = None
    co_authored_by: bool | None = None
    sources: list[str] = []
    for path in [*user_paths, *project_paths]:
        data = _read_json(path)
        if data is None:
            continue
        touched = False
        raw_days = data.get("cleanupPeriodDays")
        # ``bool`` is an ``int`` subclass; a JSON ``true`` is not a day count.
        if (
            isinstance(raw_days, int)
            and not isinstance(raw_days, bool)
            and raw_days >= 0
        ):
            cleanup_days = raw_days
            touched = True
        raw_co_author = data.get("includeCoAuthoredBy")
        if isinstance(raw_co_author, bool):
            co_authored_by = raw_co_author
            touched = True
        if touched:
            sources.append(str(path))
    return ClaudeRuntimeSettings(
        cleanup_period_days=cleanup_days,
        include_co_authored_by=co_authored_by,
        sources=tuple(sources),
    )
