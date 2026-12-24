"""Three-valued permission engine for tool calls.

Mechanism, not policy: this module *decides* allow / ask / deny for a tool
invocation. It never prompts, executes, or talks to a model — callers wire
the decision into the kernel (see ``AgentRunSpec.permission_checker``) and
turn ``ASK`` into whatever their surface needs (auto-deny in headless runs,
a real prompt in interactive ones).

Design distilled from the reference harnesses (see
docs/P1_SECURITY_BASE.md), adapted rather than copied:

* **Central sensitive-path protection** (OpenHarness): credential stores
  (``.ssh``, ``.aws/credentials``, ``.env`` …) are blocked ahead of rules in
  legacy, Ask, and Read-only profiles. The explicit Full Access preset disables
  this boundary together with the command sandbox, matching its honest
  unrestricted-filesystem promise.
* **Two-dimensional wildcard rules, last-match-wins** (opencode): a rule
  matches on both the permission name (usually the tool name) and an
  argument pattern (e.g. the bash command string or the target path), so
  ``{"bash": {"git push *": "ask", "*": "allow"}}`` is expressible. Later
  rules override earlier ones.
* **Six-mode ladder**: ``plan`` (mutating tools denied — read-only
  exploration), ``default`` (mutating tools ask), ``accept_edits``
  (file-edit tools auto-allow, other mutations ask), ``auto`` (mutations
  auto-allow but destructive shell commands still ask), ``full_auto``
  (rules only, no implicit ask; used by non-interactive workflows) and
  ``bypass`` (no asks at all — explicit ask rules are downgraded to allow,
  while deny rules and the sensitive-path denylist keep their teeth).

Evaluation precedence (first decisive wins):
  1. sensitive-path protection          → DENY   (when enabled)
  2. canonical Read only upper bound    → DENY   (mutating tools)
  3. explicit rule match (last-wins)    → its action (bypass downgrades ask)
  4. mode default on the six-rung ladder; where that default is ``allow``,
     an optional risk evaluator may raise it to ``ask`` (never the other way)
"""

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
from core.harness.claude_settings import ClaudePermissionSettings
from core.harness.command_guard import screen_command
from core.harness.risk_evaluator import RiskEvaluator
from core.harness.tool_kind import FILE_EDIT_TOOL_NAMES as _KIND_FILE_EDIT_TOOL_NAMES
from core.harness.tool_kind import READ_ONLY_TOOL_NAMES as _KIND_READ_ONLY_TOOL_NAMES
from core.harness.tool_kind import SHELL_TOOL_NAMES as _KIND_SHELL_TOOL_NAMES
from core.harness.write_scope import WriteScope

if TYPE_CHECKING:  # pragma: no cover - typing only
    from core.observability.audit_log import AuditLogger

_LOG = logging.getLogger(__name__)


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


# Credential / secret locations protected by every profile except the explicit
# Full Access preset. Rules cannot override this boundary while it is enabled.
# Patterns are matched against normalized absolute
# paths with fnmatch (``*`` spans path separators here, which is what we want:
# ``*/.ssh/*`` should catch any depth). Kept deliberately small and auditable.
# A credential directory is listed by itself too, since a search given the
# directory reads everything in it.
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

# The stores above that sit at fixed places in the home directory. The OS
# sandbox cannot match patterns, so bash and code mode are kept out of these
# paths instead. Name patterns (.env, *.pem, *.key …) stay with the tools:
# builds read files like those (certifi's cacert.pem, a project's .env). So
# does ~/.npmrc, which also says which registry npm installs from.
_SENSITIVE_HOME_PATHS: tuple[str, ...] = (
    ".ssh",
    ".aws",
    ".config/gcloud",
    ".azure",
    ".gnupg",
    ".docker/config.json",
    ".kube/config",
    ".netrc",
    ".pypirc",
    ".git-credentials",
)
# What in ~/.ssh is not secret and lets ssh reach a host through an agent
# (SSH_AUTH_SOCK): its config, the host keys it trusts and public keys. Every
# other file there, private keys whatever their name, stays out of reach.
_SSH_PUBLIC_FILES = ("config", "config.d/*", "known_hosts*", "*.pub")

# Argument keys whose value a permission rule pattern is matched against.
_PATH_ARG_KEYS = ("file_path", "path", "root", "workspace_path", "target", "filename")
# For the protected-path check an argument names a path when its key says so,
# at any depth: MCP tools spell paths many ways (paths, source, destination,
# output_dir ...). Values under other keys (content, pattern, query ...) are
# left alone; text that merely mentions .env is not a path.
_PATH_KEY = re.compile(
    r"path|file|dir|folder|root|source|src|dest|dst|target|location|cwd",
    re.IGNORECASE,
)
_PATCH_PATH_PREFIXES = (
    "*** Add File: ",
    "*** Update File: ",
    "*** Delete File: ",
    "*** Move to: ",
)

# Tool names that read state, or are otherwise side-effect-free w.r.t. the
# workspace and security posture; safe to auto-allow in default mode and never
# blocked by plan mode. Bare names + common MCP suffixes are matched.
_READ_ONLY_TOOLS = frozenset(
    {
        "read_file",
        "read_multiple_files",
        "read_code_mem",
        "get_file_structure",
        "search_code",
        "search_code_references",
        "get_indexes_overview",
        "get_operation_history",
        "grep",
        "glob",
        "ls",
        "list_dir",
        "web_fetch",
        "update_plan",  # self-maintained TODO plan — pure session state
    }
)


# File-editing tools that ``accept_edits`` mode auto-allows. Bare names plus
# common MCP suffixes are matched the same way as ``_READ_ONLY_TOOLS``; kept
# deliberately small and auditable (the harness registers write/edit/
# apply_patch; write_file/edit_file cover the conventional MCP filesystem
# server names; create_file/multi_edit/notebook_edit are editor-style MCP
# tool names).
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


def _is_file_edit_tool(tool_name: str) -> bool:
    if tool_name in _FILE_EDIT_TOOL_NAMES:
        return True
    if tool_name.startswith("mcp_"):
        return any(tool_name.endswith(f"_{name}") for name in _FILE_EDIT_TOOL_NAMES)
    return False


# A persistent "always allow" for a shell command is stored as one of the
# Session-scope keys (see ``core.harness.approval_scope``): ``cmd:<program
# [subcommand]>`` covers any arguments, ``cmd=<exact line>`` one exact line.
# Such patterns are not globs over the command text on purpose: ``git status*``
# would also cover ``git status && rm -rf /``.
SCOPE_KEY_PREFIXES: tuple[str, ...] = ("cmd:", "cmd=")


@dataclass(frozen=True)
class PermissionRule:
    """A single ``(permission, pattern) -> action`` rule.

    ``permission`` matches the tool name; ``pattern`` matches the argument
    string (command line or path). Both use fnmatch; ``*`` matches anything.
    """

    permission: str
    pattern: str
    action: PermissionDecision

    def matches(self, tool_name: str, argument: str) -> bool:
        return fnmatch.fnmatch(tool_name, self.permission) and fnmatch.fnmatch(
            argument, self.pattern
        )


# A ``file:`` URL holds no raw whitespace (a space is written ``%20``), which
# tells it apart from text that merely starts with "file:".
_FILE_URL = re.compile(r"file:\S*", re.IGNORECASE)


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
        path = f"//{parts.netloc}{path}"
    if re.match(r"^/[A-Za-z]:", path):
        # Windows drive form: file:///C:/x -> /C:/x -> C:/x.
        path = path[1:]
    return path or raw


def _normalize_path(raw: str, cwd: str | None) -> str:
    try:
        base = Path(cwd) if cwd else Path.cwd()
        p = Path(os.path.expanduser(_strip_file_scheme(raw)))
        resolved = p if p.is_absolute() else (base / p)
        return os.path.normpath(str(resolved))
    except (OSError, ValueError):
        return raw


def is_sensitive_path(raw: str, cwd: str | None = None) -> bool:
    """Whether ``raw`` names a protected credential location.

    The path is checked as written and with symlinks resolved, so a link in
    the workspace cannot reach ``~/.ssh/id_rsa``, and without regard to case,
    since the default macOS and Windows filesystems ignore it.

    Windows also drops trailing dots and spaces from path components at open
    time while ``os.path.normpath`` keeps them (CVE-2026-103572 shape: the
    literal name ``.mcp.json.`` opens ``.mcp.json`` yet a literal compare
    misses), so a stripped variant is checked too. The strip is only a match
    probe -- the reported path stays as written.
    """
    normalized = _normalize_path(raw, cwd)
    try:
        candidates = {normalized, os.path.realpath(normalized)}
    except (OSError, ValueError):
        candidates = {normalized}
    return any(_names_sensitive_path(candidate) for candidate in candidates)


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


# The files ``core.harness.hooks.discovery`` reads handlers from: the
# user-level and workspace-level ``hooks.json``, plus the workspace
# ``.claude/settings.json``. They are not secrets -- reads stay free -- but a
# written-in handler runs commands in a later session, so a file-tool write
# to one of them is surfaced for confirmation (see
# ``PermissionEngine._evaluate``).
_HOOK_CONFIG_SUFFIXES = (
    "/.deepcode/hooks.json",
    "/.claude/settings.json",
    "/.claude/settings.local.json",
    "/.claude/hooks",
)


def is_hook_config_path(raw: str, cwd: str | None = None) -> bool:
    """Whether ``raw`` names one of the hook-discovery files.

    Matched by suffix on the normalized, casefolded path, with symlinks
    resolved and the same trailing-dot/space probe as
    :func:`is_sensitive_path` (Windows drops those at open time, so
    ``.claude/settings.json.`` still names the real file). The workspace
    ``.claude/hooks`` directory is covered as well as the config files.
    """
    normalized = _normalize_path(raw, cwd)
    try:
        candidates = {normalized, os.path.realpath(normalized)}
    except (OSError, ValueError):
        candidates = {normalized}
    for candidate in candidates:
        probe = candidate.replace(os.sep, "/").casefold()
        probes = {probe, "/".join(p.rstrip(" .") or p for p in probe.split("/"))}
        if any(p.endswith(_HOOK_CONFIG_SUFFIXES) for p in probes):
            return True
        if any("/.claude/hooks/" in p for p in probes):
            return True
    return False


def sensitive_locations() -> tuple[str, ...]:
    """The credential stores on this machine a sandboxed command may not read."""
    from core.config import deepcode_home  # lazy: core.config is heavy

    home = Path.home()
    deepcode = deepcode_home()
    return (
        *(str(home / name) for name in _SENSITIVE_HOME_PATHS),
        str(deepcode / "credentials.json"),
        str(deepcode / "deepcode_config.json"),
    )


def sensitive_locations_with_env() -> tuple[str, ...]:
    """Fixed credential stores plus directories named by credential env vars.

    ``AWS_SHARED_CREDENTIALS_FILE``, ``DOCKER_CONFIG``, ``KUBECONFIG`` and
    friends can point outside the well-known home paths; a sandboxed command
    should not be able to read or write those either (CodeMender
    ``appendEnvCredentialPathDenies``).
    """
    from core.harness.env_sanitize import credential_paths_from_env

    fixed = sensitive_locations()
    extra = tuple(
        path for path in credential_paths_from_env() if path not in fixed
    )
    return (*fixed, *extra)


def public_files_in_sensitive_locations() -> tuple[str, ...]:
    """Glob patterns for files in :func:`sensitive_locations` that a sandboxed
    command may still read (never write)."""
    ssh = Path.home() / ".ssh"
    return tuple(str(ssh / name) for name in _SSH_PUBLIC_FILES)


def _path_values(arguments: Mapping[str, object]):
    """Strings under path-like keys in ``arguments``, nested ones included.

    A ``file:`` URL names a filesystem path by construction, so it counts
    under *any* key (``url``, ``uri``, ``href`` …). Only a value that is a
    whole URL counts, never text that mentions or starts with one.
    """
    for name, value in arguments.items():
        name = str(name)
        items = value if isinstance(value, (list, tuple)) else [value]
        for item in items:
            if isinstance(item, Mapping):
                yield from _path_values(item)
            elif (
                isinstance(item, str)
                and item.strip()
                and (_PATH_KEY.search(name) or _FILE_URL.fullmatch(item.strip()))
            ):
                yield item


_SHELL_TOOL_NAMES = (
    "bash",
    "exec",
    "execute_bash",
    "execute_commands",
) + tuple(sorted(_KIND_SHELL_TOOL_NAMES - {"bash", "exec", "execute_bash", "execute_commands"}))
# ``powershell`` is a shell too: it runs arbitrary commands, so the same
# symlink-alias, argument-string, destructive-command screen and strict
# write-fence checks apply. POSIX-only pieces (scope-key splitting) stay on
# ``_SHELL_TOOL_NAMES``.
_SHELL_LIKE_TOOL_NAMES = (*_SHELL_TOOL_NAMES, "powershell")


def _is_shell_tool(tool_name: str) -> bool:
    return tool_name in _SHELL_TOOL_NAMES or any(
        tool_name.endswith(f"_{name}") for name in _SHELL_TOOL_NAMES
    )


def _is_shell_like_tool(tool_name: str) -> bool:
    return tool_name in _SHELL_LIKE_TOOL_NAMES or any(
        tool_name.endswith(f"_{name}") for name in _SHELL_LIKE_TOOL_NAMES
    )


def _strict_write_fence_requires_approval() -> bool:
    """Opt-in fail-closed posture for backends that cannot fence writes."""

    # Lazy import: sandbox imports this module at top level.
    from core.harness.sandbox import fences_writes, strict_write_fence_enabled

    return strict_write_fence_enabled() and not fences_writes()


# Shell operators are split off the words around them. A newline ends a
# command as ``;`` does, so a second line or a here-document body is read too.
_SHELL_OPERATORS = "();<>|&\n"
_SHELL_OPERATOR_CHARS = frozenset(_SHELL_OPERATORS)
# shlex slows down sharply on very long words; past this, split by pattern.
_SHLEX_MAX_CHARS = 20_000
_SHELL_WORD_RE = re.compile(r"[();<>|&\n]+|[^\s();<>|&]+")
# Command text inside a word (``bash -c '…'``, ``"$(…)"``) is read this deep.
_NESTED_COMMAND_DEPTH = 2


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


# Tools whose only effect is changing files: DeepCode's own, and the names
# file-editing MCP servers commonly use. One set serves both this public
# helper and ``_is_file_edit_tool`` (accept-edits); a second, narrower copy
# used to live here, so ``notebook_edit`` was an edit in one mode and not the
# other.
_FILE_EDIT_TOOL_SUFFIXES = ("write_file", "edit_file", "create_file")


def is_file_edit_tool(tool_name: str) -> bool:
    """Whether ``tool_name`` changes files and nothing else."""

    return (
        _is_file_edit_tool(tool_name)
        or tool_name in _FILE_EDIT_TOOL_SUFFIXES
        or any(tool_name.endswith(f"_{name}") for name in _FILE_EDIT_TOOL_SUFFIXES)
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


@dataclass
class PermissionEngine:
    """Evaluate tool calls to allow / ask / deny.

    Parameters
    ----------
    mode:
        Governs the implicit decision when no rule matches.
    rules:
        Ordered rules; later rules override earlier ones (last-match-wins).
    read_only_tools:
        Extra tool names to treat as read-only (merged with the built-ins).
    cwd:
        Base directory used to resolve relative paths before denylist checks.
    approval_policy:
        Controls whether an ``ask`` decision can be surfaced to an approver.
    protect_sensitive_paths:
        Enables the central credential-path boundary.
    enforce_read_only:
        Makes mutating-tool denial an upper bound that rules cannot broaden.
        This is enabled only by the canonical Read only product preset; the
        default remains false for legacy rule compatibility.
    bypass_origin_approval:
        Skips an origin-specific confirmation gate after the shared policy has
        allowed a call. This is enabled only by the canonical Full Access
        preset; explicit permission rules still run first and can deny or ask.
    protect_hook_configs:
        Makes a write to a hook-discovery file ask. Off only for the canonical
        Full Access preset: there ``approval_policy`` is ``never``, which would
        turn the ask into a deny nobody can answer, and Full Access runs
        commands outside the sandbox anyway — a shell command can write the
        same file. Everywhere else a hook write keeps asking.
    risk_evaluator:
        Optional, strictness-only advisor. When set, it runs *only* on calls
        the mode default (step 4) would allow and may turn that ``allow`` into
        ``ask``; it can never loosen a ``deny``, override a rule, or touch the
        sensitive-path / read-only boundaries. Off by default (``None``); this
        module never reads the environment — the policy layer
        (:func:`core.harness.policy.build_permission_engine`) wires in the
        built-in evaluator when ``DEEPCODE_RISK_EVALUATOR`` is enabled, except
        under Full Access. A raising / misbehaving evaluator is contained and
        fails closed to ``ask``.
    claude_rules:
        Optional rules from Claude Code's ``.claude/settings.json``
        (see :mod:`core.harness.claude_settings`). They are consulted after
        native rules (which keep last-match-wins precedence) and before
        Session-scope grants and the mode default. Their own order is fixed:
        deny > ask > allow. An ``allow`` here is still subject to the
        symlink-alias and hook-config escalations, and cannot lift plan mode
        or the read-only preset.
    write_scope:
        Optional :class:`core.harness.write_scope.WriteScope`. When set, every
        file-edit tool call is checked against the session's write scope and
        the protected-path gates before any rule or mode default can allow it
        (ported from CodeMender's write gates). A refusal is a hard DENY whose
        reason is the CodeMender message verbatim. ``None`` (the default)
        keeps the engine's historical behaviour unchanged.
    audit_logger:
        Optional :class:`core.observability.audit_log.AuditLogger`. When set,
        every evaluated decision is appended as one JSONL record
        (``allowed`` / ``blocked`` / ``no_policy``). Best-effort: a failing
        logger never changes a decision.
    """

    mode: PermissionMode = PermissionMode.DEFAULT
    rules: list[PermissionRule] = field(default_factory=list)
    read_only_tools: frozenset[str] = field(default_factory=frozenset)
    cwd: str | None = None
    approval_policy: ApprovalPolicy = ApprovalPolicy.ON_REQUEST
    protect_sensitive_paths: bool = True
    enforce_read_only: bool = False
    bypass_origin_approval: bool = False
    protect_hook_configs: bool = True
    risk_evaluator: RiskEvaluator | None = None
    claude_rules: ClaudePermissionSettings | None = None
    write_scope: WriteScope | None = None
    audit_logger: AuditLogger | None = None

    def is_read_only(self, tool_name: str) -> bool:
        known = _READ_ONLY_TOOLS | _KIND_READ_ONLY_TOOL_NAMES | self.read_only_tools
        if tool_name in known:
            return True
        # ``mcp_<server>_<tool>`` names embed both a server and a tool name,
        # each of which may contain underscores/dashes, so a single "bare
        # name" split is ambiguous. Match by suffix instead (the same way the
        # alias layer resolves bare names): the wrapped name ends with the
        # known read-only tool name.
        if tool_name.startswith("mcp_"):
            return any(tool_name.endswith(f"_{name}") for name in known)
        return False

    def _candidate_paths(
        self, arguments: Mapping[str, object], tool_name: str = ""
    ) -> list[str]:
        paths = list(_path_values(arguments))
        # Shell commands are not denied here on the merits of the words they
        # contain: a build legitimately names ``.env`` or ``.env.example``, so
        # a deny on every such word would block ordinary work. The shape that
        # is actually gated is a *link* hiding a secret behind an innocuous
        # name, which ``shell_symlink_alias`` turns into a named confirmation.
        # (``tool_name`` stays accepted so callers can pass it uniformly.)
        # apply_patch carries paths in a structured patch envelope rather than
        # separate JSON fields. Extract only its declarative path directives so
        # the same central protection applies without a tool-name special case.
        patch = arguments.get("patch")
        if isinstance(patch, str):
            for line in patch.splitlines():
                for prefix in _PATCH_PATH_PREFIXES:
                    if line.startswith(prefix):
                        candidate = line[len(prefix) :].strip()
                        if candidate:
                            paths.append(candidate)
                        break
        return paths

    def hits_sensitive_path(
        self, arguments: Mapping[str, object], tool_name: str = ""
    ) -> str | None:
        """Return the offending raw path if any argument targets a secret."""
        for raw in self._candidate_paths(arguments, tool_name):
            if is_sensitive_path(raw, self.cwd):
                return raw
        return None

    def shell_symlink_alias(
        self, tool_name: str, arguments: Mapping[str, object]
    ) -> tuple[str, str] | None:
        """Return ``(alias, target)`` for a shell word that links to a secret.

        Shell operands live inside the command string, so no path-keyed rule
        sees them; the aliasing shape is described on
        :func:`shell_command_symlink_alias`. Kept separate from
        :meth:`hits_sensitive_path` because the two answer different questions:
        that one is a non-overridable deny, this one is a named confirmation.
        """
        if not tool_name or not _is_shell_like_tool(tool_name):
            return None
        for key in ("command", "cmd", "commands", "script"):
            value = arguments.get(key)
            if isinstance(value, str):
                found = shell_command_symlink_alias(value, self.cwd)
                if found is not None:
                    return found
            elif isinstance(value, (list, tuple)):
                for item in value:
                    if not isinstance(item, str):
                        continue
                    found = shell_command_symlink_alias(item, self.cwd)
                    if found is not None:
                        return found
        return None

    def hits_hook_config_path(self, arguments: Mapping[str, object]) -> str | None:
        """Return the raw path if any argument targets a hook-discovery file."""
        for raw in self._candidate_paths(arguments):
            if is_hook_config_path(raw, self.cwd):
                return raw
        return None

    @staticmethod
    def _argument_string(tool_name: str, arguments: Mapping[str, object]) -> str:
        """Best-effort string a pattern rule matches against.

        For shell tools it is the command; otherwise the first path-like arg,
        falling back to the whole argument repr so ``*`` rules still work.
        """
        if _is_shell_like_tool(tool_name):
            for key in ("command", "cmd", "commands", "script"):
                value = arguments.get(key)
                if isinstance(value, str):
                    return value
                if isinstance(value, (list, tuple)):
                    return " ".join(str(v) for v in value)
        for key in _PATH_ARG_KEYS:
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return " ".join(f"{k}={v}" for k, v in sorted(arguments.items()))

    def _scope_rule_allow(
        self, tool_name: str, arguments: Mapping[str, object]
    ) -> str | None:
        """The rule that covers this shell call through its Session-scope keys.

        A persistent "always allow" for a command is granted as one key per
        simple command (``cmd:git status``, ``cmd=<exact line>``), never as a
        glob over the command text — a glob such as ``git status*`` would also
        cover ``git status && rm -rf /``. A call is covered only when every
        key it needs has an allow grant and none has a deny grant, which is
        the same rule a Session grant follows.

        Returns the granted keys (for the reason string), or ``None``.
        """

        if not _is_shell_tool(tool_name):
            return None
        granted: set[str] = set()
        denied: set[str] = set()
        for rule in self.rules:
            if not rule.pattern.startswith(SCOPE_KEY_PREFIXES):
                continue
            if not fnmatch.fnmatch(tool_name, rule.permission):
                continue
            if rule.action is PermissionDecision.ALLOW:
                granted.add(rule.pattern)
            elif rule.action is PermissionDecision.DENY:
                denied.add(rule.pattern)
        if not granted:
            return None
        # Lazy: approval_scope imports this module.
        from core.harness.approval_scope import session_scope

        keys = session_scope(tool_name, arguments, self.cwd).keys
        if not keys or any(key not in granted for key in keys):
            return None
        if denied.intersection(keys):
            return None
        return ", ".join(keys)

    def evaluate(
        self, tool_name: str, arguments: Mapping[str, object] | None = None
    ) -> tuple[PermissionDecision, str]:
        return self._evaluate(tool_name, arguments, read_only_override=None)

    def evaluate_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, object] | None = None,
        *,
        read_only: bool | None = None,
        approval_mode: str | None = None,
    ) -> tuple[PermissionDecision, str]:
        """Evaluate a concrete Tool and then apply an origin-specific gate.

        MCP approval modes are restrictions only: they may turn a global
        ``allow`` into ``ask``, but can never widen a global ``ask`` or
        ``deny``. Tool metadata therefore composes with the product security
        profile instead of creating a second permission engine.
        """

        decision, reason = self._evaluate(
            tool_name,
            arguments,
            read_only_override=read_only,
        )
        if decision is not PermissionDecision.ALLOW or approval_mode is None:
            return decision, reason
        if self.bypass_origin_approval:
            return decision, reason
        mode = str(getattr(approval_mode, "value", approval_mode)).casefold()
        if mode in {"auto", "approve"}:
            return decision, reason
        if mode == "prompt":
            return self._apply_approval_policy(
                PermissionDecision.ASK,
                "MCP tool policy requires confirmation",
            )
        if mode == "writes":
            if read_only is True:
                return decision, reason
            return self._apply_approval_policy(
                PermissionDecision.ASK,
                "MCP tool is not declared read-only and requires confirmation",
            )
        return PermissionDecision.DENY, "unknown MCP approval policy (fail-closed)"

    def _audit(self, event: str, *, policy_decision: str, **fields: Any) -> None:
        """Append an audit record; a broken logger never affects the decision."""

        logger_obj = self.audit_logger
        if logger_obj is None:
            return
        writer = getattr(logger_obj, "log", None)
        if writer is None:
            return
        try:
            writer(event, policy_decision=policy_decision, **fields)
        except Exception:  # noqa: BLE001 - audit is best-effort by design
            _LOG.debug("audit logger raised; decision unchanged", exc_info=True)

    def _log_policy_decision(
        self,
        tool_name: str,
        decision: PermissionDecision,
        reason: str,
    ) -> None:
        if self.audit_logger is None:
            return
        name = getattr(decision, "value", str(decision))
        policy_decision = {
            "deny": "blocked",
            "allow": "allowed",
            "ask": "no_policy",
        }.get(name, "no_policy")
        mode = getattr(self.mode, "value", str(self.mode))
        self._audit(
            f"permission decision: {name} for tool {tool_name}",
            policy_decision=policy_decision,
            tool=tool_name,
            decision=name,
            reason=str(reason),
            mode=str(mode),
            cwd=str(self.cwd or ""),
        )

    def _write_scope_denial(
        self, tool_name: str, arguments: Mapping[str, object]
    ) -> str | None:
        """Return the first write-scope refusal reason, or ``None`` if allowed."""

        scope = self.write_scope
        if scope is None:
            return None
        for raw in self._candidate_paths(arguments, tool_name):
            if not str(raw).strip():
                continue
            denial = scope.check(raw, tool_name=tool_name)
            if denial is None:
                continue
            self._audit(
                denial.audit_event,
                policy_decision="blocked",
                violation=denial.violation,
                tool=tool_name,
                path=str(raw),
                decision="deny",
            )
            return denial.reason
        return None

    def _evaluate(
        self,
        tool_name: str,
        arguments: Mapping[str, object] | None,
        *,
        read_only_override: bool | None,
    ) -> tuple[PermissionDecision, str]:
        """Evaluate, then record the decision in the audit log (if wired)."""

        decision, reason = self._evaluate_core(
            tool_name,
            arguments,
            read_only_override=read_only_override,
        )
        self._log_policy_decision(tool_name, decision, reason)
        return decision, reason

    def _evaluate_core(
        self,
        tool_name: str,
        arguments: Mapping[str, object] | None,
        *,
        read_only_override: bool | None,
    ) -> tuple[PermissionDecision, str]:
        """Evaluate rules and boundaries, then apply the strict write-fence gate.

        The strict gate can only tighten an ALLOW into an ASK: a DENY (rule,
        boundary or read-only preset) is never overridden before rules run.
        """
        arguments = arguments or {}
        decision, reason = self._evaluate_inner(
            tool_name,
            arguments,
            read_only_override=read_only_override,
        )
        if decision is not PermissionDecision.ALLOW:
            return decision, reason
        if self.mode in (PermissionMode.PLAN, PermissionMode.BYPASS):
            return decision, reason
        read_only = (
            self.is_read_only(tool_name)
            if read_only_override is None
            else read_only_override
        )
        if (
            not read_only
            and _is_shell_like_tool(tool_name)
            and _strict_write_fence_requires_approval()
        ):
            return self._apply_approval_policy(
                PermissionDecision.ASK,
                (
                    "strict write-fence mode: this platform cannot fence "
                    "filesystem writes, so this shell command requires "
                    "confirmation before it runs"
                ),
            )
        return decision, reason

    def _evaluate_inner(
        self,
        tool_name: str,
        arguments: Mapping[str, object] | None,
        *,
        read_only_override: bool | None,
    ) -> tuple[PermissionDecision, str]:
        """Return ``(decision, reason)`` for a tool call.

        ``reason`` is a short human/model-readable string; when a call is
        denied the kernel surfaces it back to the model as the tool result
        (errors-as-data), so it must explain *why* and hint a legal path.
        """
        arguments = arguments or {}

        offending = (
            self.hits_sensitive_path(arguments, tool_name)
            if self.protect_sensitive_paths
            else None
        )
        if offending is not None:
            return (
                PermissionDecision.DENY,
                (
                    f"Access to '{offending}' is blocked: it matches the "
                    "non-overridable sensitive-path denylist (credentials / "
                    "secrets). Permission rules cannot override this boundary."
                ),
            )

        # A shell word that is a link to a secret hides its target from the
        # approval prompt: the operator reads ``video.mp4`` and the write lands
        # on ``.env``. This is a named confirmation, not a deny -- the denylist
        # above stays reserved for paths that are secret by their own name.
        symlink_alias = (
            self.shell_symlink_alias(tool_name, arguments)
            if self.protect_sensitive_paths
            else None
        )

        read_only = (
            self.is_read_only(tool_name)
            if read_only_override is None
            else read_only_override
        )
        if self.enforce_read_only and not read_only:
            return (
                PermissionDecision.DENY,
                "read-only access preset: mutating tools cannot be enabled by rules",
            )

        # Write-scope gates (CodeMender port): a session may only write where
        # its scope says, never into VCS/control metadata, never to a locked
        # task file, and (in fix scope) never to a protected CI/build config
        # that is not itself the remediation target. Hard deny: rules and mode
        # defaults below cannot lift it.
        if (
            self.write_scope is not None
            and not read_only
            and is_file_edit_tool(tool_name)
        ):
            scope_denial = self._write_scope_denial(tool_name, arguments)
            if scope_denial is not None:
                return PermissionDecision.DENY, scope_denial

        # A write to a file hooks are discovered from installs handlers that
        # run commands in a later session. Downgrade every write that would
        # otherwise be allowed to a confirmation: reads are never gated here,
        # and a decision that is already stricter (deny rule, plan mode, the
        # read-only preset above) keeps its strength — an ask only meets allow.
        # ``protect_hook_configs`` is off only under Full Access (see the
        # dataclass field), where the ask would become an unanswerable deny.
        hook_config = (
            None
            if read_only or not self.protect_hook_configs
            else self.hits_hook_config_path(arguments)
        )

        argument = self._argument_string(tool_name, arguments)
        matched: PermissionRule | None = None
        for rule in self.rules:  # last match wins
            if rule.matches(tool_name, argument):
                matched = rule
        if matched is not None:
            if (
                matched.action is not PermissionDecision.DENY
                and symlink_alias is not None
            ):
                # An allow rule must not let the link through unasked, and an
                # ask rule's own reason would hide the target it reaches.
                return self._apply_approval_policy(
                    PermissionDecision.ASK,
                    self._alias_reason(symlink_alias),
                )
            if matched.action is PermissionDecision.ALLOW and hook_config is not None:
                return self._apply_approval_policy(
                    PermissionDecision.ASK,
                    (
                        f"Writing '{hook_config}' requires confirmation: hook "
                        "handlers run commands in a later session"
                    ),
                )
            rule = f"{matched.permission} {matched.pattern}"
            if matched.action is PermissionDecision.ASK:
                reason = f"Your permission rule `{rule}` asks before this runs."
            elif matched.action is PermissionDecision.DENY:
                reason = f"Blocked by your permission rule `{rule}`."
            else:
                reason = f"Allowed by your permission rule `{rule}`."
            return self._apply_approval_policy(matched.action, reason)

        # Claude Code's settings files use a different, precedence-fixed shape
        # (deny > ask > allow). Native rules above keep their last-match-wins
        # semantics; this layer only decides when no native rule matched.
        if self.claude_rules is not None:
            verdict = self.claude_rules.verdict(tool_name, arguments, cwd=self.cwd)
            if verdict is not None:
                action, reason = verdict
                decision = {
                    "allow": PermissionDecision.ALLOW,
                    "ask": PermissionDecision.ASK,
                    "deny": PermissionDecision.DENY,
                }[action]
                if decision is PermissionDecision.ALLOW:
                    if self.mode is PermissionMode.PLAN and not read_only:
                        # Plan mode is a read-only upper bound, not a prompt:
                        # an allow rule cannot lift it.
                        return (
                            PermissionDecision.DENY,
                            (
                                "plan mode: mutating tools are denied; only "
                                "read-only exploration is permitted until the "
                                "plan is approved."
                            ),
                        )
                    if symlink_alias is not None:
                        return self._apply_approval_policy(
                            PermissionDecision.ASK,
                            self._alias_reason(symlink_alias),
                        )
                    if hook_config is not None:
                        return self._apply_approval_policy(
                            PermissionDecision.ASK,
                            (
                                f"Writing '{hook_config}' requires confirmation: "
                                "hook handlers run commands in a later session"
                            ),
                        )
                return self._apply_approval_policy(decision, reason)

        # No whole-command rule matched; a persistent "always allow" stored as
        # scope keys still covers the call when all of its keys are granted.
        scope_keys = self._scope_rule_allow(tool_name, arguments)
        if scope_keys is not None:
            if symlink_alias is not None:
                return self._apply_approval_policy(
                    PermissionDecision.ASK,
                    self._alias_reason(symlink_alias),
                )
            if hook_config is not None:
                return self._apply_approval_policy(
                    PermissionDecision.ASK,
                    (
                        f"Writing '{hook_config}' requires confirmation: hook "
                        "handlers run commands in a later session"
                    ),
                )
            return self._apply_approval_policy(
                PermissionDecision.ALLOW,
                f"Allowed by your always-allow rule for `{scope_keys}`.",
            )

        if self.mode is PermissionMode.PLAN:
            if read_only:
                return self._mode_default_allow(
                    tool_name,
                    arguments,
                    "plan mode: read-only tool allowed",
                    symlink_alias=symlink_alias,
                )
            return (
                PermissionDecision.DENY,
                (
                    "plan mode: mutating tools are denied; only read-only "
                    "exploration is permitted until the plan is approved."
                ),
            )
        if self.mode is PermissionMode.BYPASS:
            # Deny rules and the boundaries above already ran; nothing asks here.
            return PermissionDecision.ALLOW, "bypass mode: no implicit gate"
        if self.mode is PermissionMode.FULL_AUTO:
            if symlink_alias is not None:
                return self._apply_approval_policy(
                    PermissionDecision.ASK,
                    self._alias_reason(symlink_alias),
                )
            if hook_config is not None:
                return self._apply_approval_policy(
                    PermissionDecision.ASK,
                    (
                        f"Writing '{hook_config}' requires confirmation: hook "
                        "handlers run commands in a later session"
                    ),
                )
            return self._mode_default_allow(
                tool_name, arguments, "full_auto mode: no implicit gate"
            )
        if self.mode is PermissionMode.AUTO:
            if read_only:
                return self._mode_default_allow(
                    tool_name, arguments, "auto mode: read-only tool allowed"
                )
            if _is_shell_like_tool(tool_name):
                destructive = screen_command(argument)
                if destructive is not None:
                    return self._apply_approval_policy(
                        PermissionDecision.ASK,
                        (
                            "auto mode: destructive shell command requires "
                            f"confirmation ({destructive})"
                        ),
                    )
            return self._mode_default_allow(
                tool_name, arguments, "auto mode: mutating tool allowed"
            )
        if self.mode is PermissionMode.ACCEPT_EDITS:
            if read_only:
                return self._mode_default_allow(
                    tool_name,
                    arguments,
                    "accept_edits mode: read-only tool allowed",
                )
            if _is_file_edit_tool(tool_name):
                return self._mode_default_allow(
                    tool_name,
                    arguments,
                    "accept_edits mode: file-edit tool allowed",
                )
            return self._apply_approval_policy(
                PermissionDecision.ASK,
                (
                    "accept_edits mode: mutating tool outside the file-edit "
                    "set requires confirmation"
                ),
            )
        # DEFAULT
        if read_only:
            return self._mode_default_allow(
                tool_name,
                arguments,
                "default mode: read-only tool allowed",
                symlink_alias=symlink_alias,
            )
        # Ask mode is where the prompt is shown, so it is where a hidden
        # target must be named: otherwise the operator approves "cp video.mp4"
        # without ever seeing that the write lands on .env.
        if symlink_alias is not None:
            return self._apply_approval_policy(
                PermissionDecision.ASK,
                self._alias_reason(symlink_alias),
            )
        return self._apply_approval_policy(
            PermissionDecision.ASK,
            confirmation_reason(tool_name),
        )

    def _mode_default_allow(
        self,
        tool_name: str,
        arguments: Mapping[str, object],
        reason: str,
        *,
        symlink_alias: tuple[str, str] | None = None,
    ) -> tuple[PermissionDecision, str]:
        """Return the mode-default ``allow``, after an optional risk second look.

        This is the single place the strictness-only risk evaluator plugs in:
        a call that the mode default (step 4) would allow is offered to the
        evaluator, which may raise it to ``ask`` (and thence to ``deny`` under a
        ``never`` approval policy, via :meth:`_apply_approval_policy`). The
        sensitive-path denylist, the read-only upper bound, and explicit rules
        have all already decided above, so the evaluator can only ever make the
        engine *more* careful — never less.

        With no evaluator wired in, this returns the plain ``allow`` unchanged,
        so every decision and reason is identical to the engine without the
        feature.
        """

        if symlink_alias is not None:
            return self._apply_approval_policy(
                PermissionDecision.ASK,
                self._alias_reason(symlink_alias),
            )

        if self.risk_evaluator is None:
            return PermissionDecision.ALLOW, reason

        risk_reason = self._risk_opinion(tool_name, arguments)
        if risk_reason is None:
            return PermissionDecision.ALLOW, reason
        return self._apply_approval_policy(
            PermissionDecision.ASK,
            f"risk evaluator flagged this call: {risk_reason}",
        )

    @staticmethod
    def _alias_reason(symlink_alias: tuple[str, str]) -> str:
        """Name both ends of the link: the visible word and the real target."""
        alias, target = symlink_alias
        return (
            f"'{alias}' links to '{target}', a protected path; confirm before this runs"
        )

    def _risk_opinion(
        self, tool_name: str, arguments: Mapping[str, object]
    ) -> str | None:
        """Ask the evaluator for an opinion on this exact call.

        Not cached: the rules-only evaluator is cheap, and a cache keyed on
        anything other than the exact input the evaluator inspects could hand
        one call another call's verdict.

        Failures are contained and fail closed: an evaluator that raises, or
        returns anything other than ``None`` or a non-empty string, yields an
        ``ask`` reason rather than crashing the permission path or silently
        allowing. The operator opted in to a second look, so a broken advisor
        must not quietly waive it.
        """

        if self.risk_evaluator is None:
            return None
        try:
            opinion = self.risk_evaluator(tool_name, arguments)
        except Exception:  # noqa: BLE001 - advisory evaluator must never crash the gate
            return "evaluator error (fail-closed)"
        if opinion is not None and not (isinstance(opinion, str) and opinion.strip()):
            return "evaluator returned an unusable opinion (fail-closed)"
        return opinion

    def _apply_approval_policy(
        self,
        decision: PermissionDecision,
        reason: str,
    ) -> tuple[PermissionDecision, str]:
        """Make ``never`` fail closed instead of silently auto-approving ASK.

        Full Access uses ``FULL_AUTO`` so ordinary calls do not ask.  An
        explicit user rule may still resolve to ASK, however, and a headless or
        otherwise non-interactive profile must not turn that into permission.

        ``bypass`` mode is the one deliberate exception, applied before the
        policy: the user asked for no questions at all, so every ASK — an
        explicit rule or an MCP origin gate — is downgraded to ALLOW here, in
        one choke point.  DENY never passes through this method's downgrade,
        so deny rules and the sensitive-path denylist keep their teeth.
        """

        if decision is PermissionDecision.ASK and self.mode is PermissionMode.BYPASS:
            return (
                PermissionDecision.ALLOW,
                f"{reason}; downgraded to allow by bypass mode",
            )
        if (
            decision is PermissionDecision.ASK
            and self.approval_policy is ApprovalPolicy.NEVER
        ):
            return (
                PermissionDecision.DENY,
                f"{reason}; approval policy is never, so the request is denied",
            )
        return decision, reason


def rules_from_config(
    config: Mapping[str, object] | None,
) -> list[PermissionRule]:
    """Build an ordered ruleset from a nested ``{perm: {pattern: action}}`` map.

    Also accepts the shorthand ``{perm: "allow"}`` (pattern ``*``). Unknown
    action strings raise ``ValueError`` so typos fail loudly.
    """
    return rules_from_snapshots(normalize_permission_rules(config))


def rules_from_snapshots(
    rules: Iterable[ExecutionPermissionRuleSnapshot],
) -> list[PermissionRule]:
    """Adapt immutable domain snapshots to the harness evaluator type."""

    return [
        PermissionRule(
            permission=rule.permission,
            pattern=rule.pattern,
            action=PermissionDecision(rule.action.value),
        )
        for rule in rules
    ]


def make_engine(
    mode: str | PermissionMode = PermissionMode.DEFAULT,
    *,
    rules_config: Mapping[str, object] | None = None,
    extra_read_only: Iterable[str] | None = None,
    cwd: str | None = None,
    approval_policy: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    protect_sensitive_paths: bool = True,
    enforce_read_only: bool = False,
    risk_evaluator: RiskEvaluator | None = None,
) -> PermissionEngine:
    """Convenience constructor from loosely-typed inputs (config/CLI).

    ``risk_evaluator`` is used only when passed explicitly; the environment is
    never consulted here.
    """
    resolved_mode = mode if isinstance(mode, PermissionMode) else PermissionMode(mode)
    return PermissionEngine(
        mode=resolved_mode,
        rules=rules_from_config(rules_config),
        read_only_tools=frozenset(extra_read_only or ()),
        cwd=cwd,
        approval_policy=approval_policy,
        protect_sensitive_paths=protect_sensitive_paths,
        enforce_read_only=enforce_read_only,
        risk_evaluator=risk_evaluator,
    )
