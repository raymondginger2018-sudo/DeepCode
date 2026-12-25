"""Shared constants/types for permissions and its split modules."""

from __future__ import annotations



import fnmatch
import logging
import os
import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse
from core.domain.execution_security import (
    ApprovalPolicy,
    ExecutionPermissionRuleSnapshot,
    normalize_permission_rules,
)
from core.harness.claude_permission_contract import ClaudePermissionSettings
from core.harness.command_guard import screen_command
from core.harness.risk_evaluator import RiskEvaluator
from core.harness.tool_kind import FILE_EDIT_TOOL_NAMES as _KIND_FILE_EDIT_TOOL_NAMES
from core.harness.tool_kind import READ_ONLY_TOOL_NAMES as _KIND_READ_ONLY_TOOL_NAMES
from core.harness.tool_kind import SHELL_TOOL_NAMES as _KIND_SHELL_TOOL_NAMES
from core.harness.write_scope import WriteScope


class PermissionDecision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class PermissionMode(str, Enum):
    DEFAULT = "default"
    PLAN = "plan"
    FULL_AUTO = "full_auto"
    # Six-mode ladder (2026-10-14): each rung relaxes exactly one constraint —
    # plan (deny mutations) < default (ask) < accept_edits (edits auto-allow) <
    # auto (all mutations auto-allow, destructive shell still asks) <
    # full_auto (rules only) < bypass (no asks at all; deny rules and the
    # sensitive-path denylist still hold — only the Full Access preset lifts
    # the denylist).
    ACCEPT_EDITS = "accept_edits"
    AUTO = "auto"
    BYPASS = "bypass"


@dataclass(frozen=True)
class PermissionRule:
    """A single ``(permission, pattern) -> action`` rule.

    ``permission`` matches the tool name; ``pattern`` matches the argument
    string (command line or path). Both use fnmatch; ``*`` matches anything.
    """

    permission: str
    pattern: str
    action: PermissionDecision
    # A rule from the project's settings file. It is read apart from the
    # user's rules and can only make their decision stricter (see
    # ``PermissionEngine._evaluate``).
    from_project: bool = False

    def matches(self, tool_name: str, argument: str) -> bool:
        return fnmatch.fnmatch(tool_name, self.permission) and fnmatch.fnmatch(
            argument, self.pattern
        )


def _is_file_edit_tool(tool_name: str) -> bool:
    if tool_name in _FILE_EDIT_TOOL_NAMES:
        return True
    if tool_name.startswith("mcp_"):
        return any(tool_name.endswith(f"_{name}") for name in _FILE_EDIT_TOOL_NAMES)
    return False


def _is_shell_like_tool(tool_name: str) -> bool:
    return tool_name in _SHELL_LIKE_TOOL_NAMES or any(
        tool_name.endswith(f"_{name}") for name in _SHELL_LIKE_TOOL_NAMES
    )


def confirmation_reason(tool_name: str) -> str:
    """Why a call waits for the user, in words every client can show.

    The approval prompt shows this sentence (the TUI under its heading, the
    Desktop and Web card as its body) and a denied call reports it to the
    model, so it names the action, not the engine's internals.
    """

    if _is_shell_tool(tool_name):
        return "Running a command needs your approval."
    if is_file_edit_tool(tool_name):
        return "Changing files needs your approval."
    return f"{tool_name} can make changes, so it needs your approval."


def is_file_edit_tool(tool_name: str) -> bool:
    """Whether ``tool_name`` changes files and nothing else."""

    return (
        _is_file_edit_tool(tool_name)
        or tool_name in _FILE_EDIT_TOOL_SUFFIXES
        or any(tool_name.endswith(f"_{name}") for name in _FILE_EDIT_TOOL_SUFFIXES)
    )


_FILE_EDIT_TOOL_NAMES = frozenset(
    {
        "write",
        "edit",
        "hashline_edit",
        "apply_patch",
        "create_file",
        "multi_edit",
        "notebook_edit",
        "write_file",
        "edit_file",
    }
) | _KIND_FILE_EDIT_TOOL_NAMES


_FILE_EDIT_TOOL_SUFFIXES = ("write_file", "edit_file", "create_file")


_SHELL_TOOL_NAMES = (
    "bash",
    "exec",
    "execute_bash",
    "execute_commands",
) + tuple(sorted(_KIND_SHELL_TOOL_NAMES - {"bash", "exec", "execute_bash", "execute_commands"}))


_SHELL_LIKE_TOOL_NAMES = (*_SHELL_TOOL_NAMES, "powershell")


def _is_shell_tool(tool_name: str) -> bool:
    return tool_name in _SHELL_TOOL_NAMES or any(
        tool_name.endswith(f"_{name}") for name in _SHELL_TOOL_NAMES
    )


SENSITIVE_PATH_PATTERNS: tuple[str, ...] = (
    "*/.ssh",
    "*/.ssh/*",
    "*/.aws",
    "*/.aws/*",
    "*/.config/gcloud",
    "*/.config/gcloud/*",
    "*/.azure",
    "*/.azure/*",
    "*/.gnupg",
    "*/.gnupg/*",
    "*/.docker/config.json",
    "*/.kube/config",
    "*/.netrc",
    "*/.npmrc",
    "*/.pypirc",
    "*/.git-credentials",
    "*/.deepcode/credentials*",
    "*/deepcode_config.json",
    "*/secrets.json",
    "*/.env",
    "*/.env.*",
    "*.pem",
    "*.key",
    "*id_rsa*",
    "*id_ed25519*",
    # MCP / hook process sources (CVE-2026-103572 同构): these files decide
    # which external processes the *next* session spawns (MCP stdio servers,
    # workspace hooks), so a written-in server definition is delayed code
    # execution; the generated copies also carry plaintext env-derived keys
    # (2026-10-07 scan §9.4). Hand-maintained via the sync script, so blocking
    # the tools here breaks no legitimate in-session workflow.
    "*/.mcp.json",
    "*/mcp_servers_canonical.json",
    "*/.deepcode/settings.json",
    "*/.deepcode-plus/settings.json",
    # ``*/.claude/settings.json`` is deliberately absent: for a workspace it is
    # a hook-discovery file, governed by the hook-write confirmation
    # (``is_hook_config_path``) — reads stay free there, and a tool write asks
    # first. A shell command reaching the user's home copy is still fenced by
    # the OS sandbox.
)


SCOPE_KEY_PREFIXES: tuple[str, ...] = ("cmd:", "cmd=")


_FILE_URL = re.compile(r"file:\S*", re.IGNORECASE)


_SHELL_OPERATORS = "();<>|&\n"


_SHELL_OPERATOR_CHARS = frozenset(_SHELL_OPERATORS)


_SHLEX_MAX_CHARS = 20_000


_SHELL_WORD_RE = re.compile(r"[();<>|&\n]+|[^\s();<>|&]+")


_NESTED_COMMAND_DEPTH = 2


def _strip_file_scheme(raw: str) -> str:
    """Return the filesystem path a ``file:`` URL denotes; other strings pass through.

    A tool argument carrying a ``file:`` URL (``url="file:///home/u/.ssh/id_rsa"``,
    the shape browser- and fetch-style MCP tools accept) would otherwise
    resolve as a cwd-relative literal and miss every credential pattern.
    Decoding mirrors what the consuming tool does before it opens the file, so
    ``%69d_rsa`` cannot smuggle ``id_rsa`` past the probe either. A non-local
    netloc stays a UNC-style ``//host/path``.
    """
    url = raw.strip()
    if _FILE_URL.fullmatch(url) is None:
        return raw
    try:
        parts = urlparse(url)
    except ValueError:
        return raw
    path = unquote(parts.path or "")
    if parts.netloc and parts.netloc.lower() not in ("localhost", "127.0.0.1", "::1"):
        if re.match(r"^[A-Za-z]:[\\/]", parts.netloc):
            # Windows drive form written without the third slash:
            # file://C:\x -> C:\x (the whole path lands in netloc).
            path = unquote(parts.netloc) + path
        else:
            path = f"//{parts.netloc}{path}"
    if re.match(r"^/[A-Za-z]:", path):
        # Windows drive form: file:///C:/x -> /C:/x -> C:/x.
        path = path[1:]
    return path or raw


def _names_sensitive_path(path: str) -> bool:
    """Whether the absolute ``path``, as given, matches a protected pattern.

    Case is ignored, and a variant with trailing dots and spaces stripped from
    each component is tried too (see :func:`is_sensitive_path`).
    """
    probe = path.replace(os.sep, "/").casefold()
    # Keep "." and ".." components intact (rstrip would blank them).
    for variant in {probe, "/".join(p.rstrip(" .") or p for p in probe.split("/"))}:
        name = variant.rsplit("/", 1)[-1]
        for pattern in SENSITIVE_PATH_PATTERNS:
            if fnmatch.fnmatchcase(variant, pattern) or fnmatch.fnmatchcase(
                name, pattern
            ):
                return True
    return False


def _shell_words(command: str) -> list[str]:
    """Split a command into words, with shell operators as words of their own.

    ``echo x >out`` and ``echo x>out`` both yield ``[..., ">", "out"]``, so a
    redirection target is a word like any other operand. ``#`` is an ordinary
    character, as it is for bash anywhere but the start of a word. Unbalanced
    quotes and very long commands are split by a pattern instead.
    """
    if len(command) <= _SHLEX_MAX_CHARS:
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=_SHELL_OPERATORS)
            lexer.whitespace = " \t\r"
            lexer.whitespace_split = True
            lexer.commenters = ""
            return list(lexer)
        except ValueError:
            pass
    return _SHELL_WORD_RE.findall(command)


def _shell_operands(command: str, depth: int = 0) -> Iterable[str]:
    """The words of ``command`` that may name a file, as written.

    ``argv[0]`` is the program, not an operand. ``--opt=value``, ``if=value``
    and curl's ``@file`` name a file by their value. A word that itself holds
    command text is read again, so ``bash -c 'cat video.mp4'`` and
    ``"$(cat video.mp4)"`` reach ``video.mp4``.
    """
    words = _shell_words(command)
    for index, word in enumerate(words):
        if not word or set(word) <= _SHELL_OPERATOR_CHARS:
            continue
        if depth < _NESTED_COMMAND_DEPTH and (
            "$(" in word or "`" in word or any(ch.isspace() for ch in word)
        ):
            nested = word.replace("$(", " ( ").replace("`", " ")
            yield from _shell_operands(nested, depth + 1)
        if word.startswith("-"):
            values = [word.partition("=")[2]]
        elif "=" in word:
            values = [word, word.partition("=")[2]]
        else:
            values = [word]
        for value in values:
            # Strip shell punctuation that wraps a path (``a.mp4;``, ``(x)``).
            cleaned = value.strip("'\"`").rstrip(";,&|)").lstrip("@")
            if not cleaned:
                continue
            if (
                index == 0
                and value is word
                and "/" not in cleaned
                and "\\" not in cleaned
            ):
                continue
            yield cleaned


def shell_command_symlink_alias(
    command: str, cwd: str | None = None
) -> tuple[str, str] | None:
    """Return ``(alias, target)`` when a command word reaches a secret through a link.

    A shell tool carries its operands inside the command string, under a key no
    path rule names, so ``_path_values`` never sees them. Screening every word
    would make ordinary commands impossible to approve, though: ``cp
    .env.example .env``, ``source .env`` and ``git add .env.example`` would all
    become denials that no rule can override, and builds legitimately read
    files with those names.

    The shape that actually hides a target from the approval prompt is narrower:
    a word whose own path says nothing, but which resolves through a symlink --
    the file itself or a directory on the way (``data/credentials`` with
    ``data`` linked to ``~/.aws``) -- to a protected path. The prompt then shows
    ``video.mp4`` while the write lands on ``.env``. Only that shape is
    returned here.

    A word that reaches no link is left alone: a plain ``.env`` is already
    governed by the sandbox, which keeps shell commands away from the home
    credential stores. A word whose own path is already sensitive is also left
    to the ordinary path check, so this helper never weakens it.

    Redirections count as operands: ``echo x >video.mp4`` and ``cat
    <video.mp4`` touch the link as surely as ``cp video.mp4 out/``. A word-based
    reading cannot follow ``cd`` or expand globs and variables; the sandbox
    remains the boundary.
    """
    try:
        base = os.path.abspath(cwd) if cwd else os.getcwd()
        real_base = os.path.realpath(base)
    except (OSError, ValueError):
        return None
    # Directories resolve once per scan: most words share a directory, and a
    # word that is no link then costs one lstat.
    real_dirs: dict[str, str] = {}
    seen: set[str] = set()
    for word in _shell_operands(command):
        if word in seen:
            continue
        seen.add(word)
        try:
            expanded = os.path.expanduser(_strip_file_scheme(word))
            relative = not os.path.isabs(expanded)
            joined = os.path.join(base, expanded) if relative else expanded
            parent, name = os.path.split(joined)
            real_parent = real_dirs.get(parent)
            if real_parent is None:
                # ``..`` is resolved after the link before it, as the OS does.
                real_parent = real_dirs[parent] = os.path.realpath(parent)
            reached = os.path.join(real_parent, name)
            # A Windows directory junction is a link too, though not to islink().
            target = (
                os.path.realpath(reached)
                if os.path.islink(reached) or os.path.isjunction(reached)
                else os.path.normpath(reached)
            )
        except (OSError, ValueError):
            continue
        # The workspace's own location is the user's choice, not a disguise: a
        # relative word is measured from the workspace's resolved path.
        expected = os.path.normpath(
            os.path.join(real_base, expanded) if relative else expanded
        )
        if target == expected:
            continue  # no link on the way
        # "Own path" is judged without resolving the link, by the same rules
        # as the target; is_sensitive_path() would resolve it and answer for
        # the TARGET, skipping the one shape this helper exists to report.
        if _names_sensitive_path(os.path.normpath(joined)):
            continue
        if _names_sensitive_path(target):
            return word, target
    return None


def is_shell_tool(tool_name: str) -> bool:
    """Whether ``tool_name`` runs a shell command."""

    return _is_shell_tool(tool_name)

