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
  rules override earlier ones for each command or path. A call touching
  several commands or paths keeps the strictest decision.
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
  3. the user's own settings file       → DENY   (mutating tools, every
     preset: the file holds the rules below)
  4. explicit rule match (last-wins per command/path) → its action (bypass
     downgrades ask). A project's rules are matched apart from the user's,
     and the stricter of the two results applies.
  5. an optional site command policy, for shell tools: ``forbid`` → DENY,
     ``prompt`` → ASK where the steps above did not already ask or deny
  6. mode default on the six-rung ladder; where that default is ``allow``,
     an optional risk evaluator may raise it to ``ask`` (never the other way)
"""

from __future__ import annotations

from .permissions_common import (
    SCOPE_KEY_PREFIXES,
    SENSITIVE_PATH_PATTERNS,
    _FILE_URL,
    _NESTED_COMMAND_DEPTH,
    _SHELL_OPERATORS,
    _SHELL_OPERATOR_CHARS,
    _SHELL_WORD_RE,
    _SHLEX_MAX_CHARS,
    _names_sensitive_path,
    _shell_operands,
    _shell_words,
    _strip_file_scheme,
    is_shell_tool,
    shell_command_symlink_alias,
)

from .permissions_common import PermissionDecision, PermissionMode, PermissionRule, _is_file_edit_tool, _is_shell_like_tool, confirmation_reason, is_file_edit_tool, _FILE_EDIT_TOOL_NAMES, _FILE_EDIT_TOOL_SUFFIXES, _SHELL_LIKE_TOOL_NAMES, _is_shell_tool, _SHELL_TOOL_NAMES


import fnmatch
import logging
import os
import re
import shlex
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse

from core.domain.execution_security import (
    ApprovalPolicy,
    ExecutionPermissionRuleSnapshot,
    ExecutionPermissionRuleSource,
    normalize_permission_rules,
)
from core.harness.claude_permission_contract import ClaudePermissionSettings
from core.harness.command_guard import screen_command
from core.harness.exec_policy import FORBID, PROMPT
from core.harness.risk_evaluator import RiskEvaluator
from core.harness.tool_kind import FILE_EDIT_TOOL_NAMES as _KIND_FILE_EDIT_TOOL_NAMES
from core.harness.tool_kind import READ_ONLY_TOOL_NAMES as _KIND_READ_ONLY_TOOL_NAMES
from core.harness.tool_kind import SHELL_TOOL_NAMES as _KIND_SHELL_TOOL_NAMES
from core.harness.write_scope import WriteScope

if TYPE_CHECKING:  # pragma: no cover - typing only
    from core.observability.audit_log import AuditLogger

_LOG = logging.getLogger(__name__)


# What a site command policy decides for the argv words of one simple
# command: ``(FORBID, reason)``, ``(PROMPT, reason)`` or ``None`` (see
# :func:`core.harness.exec_policy.words_decision`).
CommandPolicy = Callable[[Sequence[str]], "tuple[str, str] | None"]




# Credential / secret locations protected by every profile except the explicit
# Full Access preset. Rules cannot override this boundary while it is enabled.
# Patterns are matched against normalized absolute
# paths with fnmatch (``*`` spans path separators here, which is what we want:
# ``*/.ssh/*`` should catch any depth). Kept deliberately small and auditable.
# A credential directory is listed by itself too, since a search given the
# directory reads everything in it.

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





# A persistent "always allow" for a shell command is stored as one of the
# Session-scope keys (see ``core.harness.approval_scope``): ``cmd:<program
# [subcommand]>`` covers any arguments, ``cmd=<exact line>`` one exact line.
# Such patterns are not globs over the command text on purpose: ``git status*``
# would also cover ``git status && rm -rf /``.




# A ``file:`` URL holds no raw whitespace (a space is written ``%20``), which
# tells it apart from text that merely starts with "file:".




def _normalize_path(raw: str, cwd: str | None) -> str:
    try:
        base = Path(cwd) if cwd else Path.cwd()
        p = Path(os.path.expanduser(_strip_file_scheme(raw)))
        resolved = p if p.is_absolute() else (base / p)
        return os.path.normpath(str(resolved))
    except (OSError, ValueError):
        return raw


def _path_rule_forms(raw: str, cwd: str | None) -> set[str]:
    """Lexical and symlink-resolved absolute spellings for a path rule probe."""
    try:
        expanded = os.path.expanduser(_strip_file_scheme(raw))
        base = cwd or os.getcwd()
        joined = expanded if os.path.isabs(expanded) else os.path.join(base, expanded)
        forms = {os.path.abspath(joined), os.path.realpath(joined)}
        return forms
    except (OSError, ValueError):
        return {raw}


def _path_rule_matches(pattern: str, raw: str, cwd: str | None) -> bool:
    """Compare relative rules below cwd, without matching cwd's own name."""
    try:
        expanded = os.path.expanduser(_strip_file_scheme(pattern))
        paths = _path_rule_forms(raw, cwd)
        if os.path.isabs(expanded):
            return any(
                fnmatch.fnmatch(path, rule)
                for path in paths
                for rule in _path_rule_forms(pattern, cwd)
            )
        base = os.path.abspath(cwd or os.getcwd())
        real_base = os.path.realpath(base)
        raw_path = os.path.expanduser(_strip_file_scheme(raw))
        absolute = os.path.abspath(
            raw_path if os.path.isabs(raw_path) else os.path.join(base, raw_path)
        )
        relative_paths = {
            os.path.relpath(absolute, base),
            os.path.relpath(os.path.realpath(absolute), real_base),
        }
        rules = {
            os.path.normpath(expanded),
            os.path.relpath(os.path.realpath(os.path.join(base, expanded)), real_base),
        }
        # A lexical spelling and a resolved alias may each match a relative
        # rule. Neither includes an unrelated directory in the cwd prefix.
        return any(
            fnmatch.fnmatch(path, rule) for path in relative_paths for rule in rules
        )
    except (OSError, ValueError):
        return fnmatch.fnmatch(raw, pattern)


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


# No path a system call accepts is this long once ``.`` and ``..`` are taken
# out of it. A longer string under a path-like key is text (a notebook cell,
# a file's content), and walking it would cost a file lookup per ``/``.
_PATH_MAX_CHARS = 8_192


def is_user_settings_path(raw: str, cwd: str | None = None) -> bool:
    """Whether ``raw`` names the user's own DeepCode settings file.

    The file holds the user's permission rules and default access, so a tool
    that could rewrite it could undo them for the next session.

    The answer goes by the file, not by how its path is spelled: two paths
    name one file when they lead to the same place on disk (through a link,
    another mount point of the volume, another case or Unicode form of a
    name), whether or not the file or its directory exists yet. A path inside
    the settings path counts too: while the file is absent, a folder made
    there would keep it from ever being written. ``raw`` is read both ways a
    tool may read it: as a path, and as a ``file:`` URL.
    """
    from core.config import home_config_path  # lazy: core.config is heavy

    def real(path: str) -> str:
        # Resolving an absolute path still reads the cwd on Windows; a deleted
        # working directory must not hide a path the caller named absolutely.
        try:
            return os.path.realpath(path)
        except OSError:
            return path

    try:
        settings_path = os.path.normpath(str(home_config_path()))
        # The path itself, and what it leads to when it is a link whose
        # target is not there yet.
        settings = {
            _file_identity(settings_path),
            _file_identity(real(settings_path)),
        }
        inside = tuple(
            {
                _file_name_key(spelling) + "/"
                for spelling in (settings_path, real(settings_path))
            }
        )
    except (OSError, ValueError, RuntimeError):
        return False
    for reading in {raw, _strip_file_scheme(raw)}:
        try:
            expanded = os.path.expanduser(reading)
            if os.path.isabs(expanded):
                joined = expanded
            else:
                # Only a relative path needs the working directory; without
                # one it cannot be placed, and an absolute path still can.
                joined = os.path.join(cwd or os.getcwd(), expanded)
            tidy = os.path.normpath(joined)
            if len(tidy) > _PATH_MAX_CHARS:
                continue
            # As the kernel resolves it, as a tool that tidies it first would,
            # and with links followed even when their target is not there yet.
            for spelling in {joined, tidy, real(joined)}:
                if _file_identity(spelling) in settings or _file_name_key(
                    spelling
                ).startswith(inside):
                    return True
        except (OSError, ValueError):
            continue
    return False


def _file_identity(path: str) -> tuple[object, ...]:
    """Something equal for two paths exactly when they name one file.

    The nearest part of the path that exists is known by its device and
    inode, which no spelling changes; the names after it, of a file or
    folders not there yet, are compared as the common filesystems compare
    names. Where a filesystem does not give its files inode numbers, the
    spelling of the whole path is all there is to go by.
    """
    missing: list[str] = []
    current = path
    while True:
        try:
            found = os.stat(current)
        except (OSError, ValueError):
            parent, name = os.path.split(current)
            if not name or parent == current:
                # Nothing of it exists, or it cannot be asked: its spelling.
                return ("unresolved", _file_name_key(path))
            missing.append(_file_name_key(name))
            current = parent
            continue
        if not found.st_ino:
            return ("unresolved", _file_name_key(os.path.realpath(path)))
        return (found.st_dev, found.st_ino, *reversed(missing))


def _file_name_key(name: str) -> str:
    """A name as the common filesystems compare it: without regard to case or
    Unicode form, without the trailing dots and spaces Windows drops, and on
    Windows without a stream suffix (``name::$DATA``)."""
    folded = unicodedata.normalize("NFC", name.replace(os.sep, "/")).casefold()
    if os.name == "nt":
        folded = "/".join(part.split(":", 1)[0] or part for part in folded.split("/"))
    return "/".join(part.rstrip(" .") or part for part in folded.split("/"))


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


# ``powershell`` is a shell too: it runs arbitrary commands, so the same
# symlink-alias, argument-string, destructive-command screen and strict
# write-fence checks apply. POSIX-only pieces (scope-key splitting) stay on
# ``_SHELL_TOOL_NAMES``.






def _strict_write_fence_requires_approval() -> bool:
    """Opt-in fail-closed posture for backends that cannot fence writes."""

    # Lazy import: sandbox imports this module at top level.
    import importlib

    sandbox = importlib.import_module("core.harness.sandbox")
    return sandbox.strict_write_fence_enabled() and not sandbox.fences_writes()


# Shell operators are split off the words around them. A newline ends a
# command as ``;`` does, so a second line or a here-document body is read too.
# shlex slows down sharply on very long words; past this, split by pattern.
# Command text inside a word (``bash -c '…'``, ``"$(…)"``) is read this deep.




# What stands in a command for a substitution taken out of it.
_SUBSTITUTION_MARK = "__substitution__"


def _mask_command_substitutions(command: str) -> tuple[str, list[str]]:
    """Keep executable substitutions, leaving single-quoted text literal."""
    masked: list[str] = []
    nested: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'" and index + 1 < len(command):
            masked.append(command[index : index + 2])
            index += 2
            continue
        if char in ("'", '"'):
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
        if quote != "'" and command.startswith("$(", index):
            start = index + 2
            level = 1
            inner_quote: str | None = None
            end = start
            while end < len(command) and level:
                current = command[end]
                if current == "\\" and inner_quote != "'":
                    end += 2
                    continue
                if current in ("'", '"'):
                    if inner_quote is None:
                        inner_quote = current
                    elif inner_quote == current:
                        inner_quote = None
                elif inner_quote is None:
                    if current == "(":
                        level += 1
                    elif current == ")":
                        level -= 1
                end += 1
            if level == 0:
                nested.append(command[start : end - 1])
                masked.append(_SUBSTITUTION_MARK)
                index = end
                continue
        if quote != "'" and char == "`":
            end = index + 1
            while end < len(command):
                if command[end] == "\\":
                    end += 2
                elif command[end] == "`":
                    break
                else:
                    end += 1
            if end < len(command):
                nested.append(command[index + 1 : end])
                masked.append(_SUBSTITUTION_MARK)
                index = end + 1
                continue
        masked.append(char)
        index += 1
    return "".join(masked), nested


def _shell_c_operand(tokens: list[str]) -> str | None:
    """Only shell options before a script operand may supply -c's command."""
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            break
        if token in ("--rcfile", "--init-file", "-o", "-O", "+o", "+O"):
            index += 2
            continue
        if token.startswith("--"):
            index += 1
            continue
        if token.startswith("-") and token != "-":
            if "c" in token[1:]:
                return tokens[index + 1] if index + 1 < len(tokens) else None
            index += 1
            continue
        break
    return None


def _command_rule_forms(command: str, depth: int = 0) -> list[set[str]]:
    """Return alternative spellings for each command that can run."""
    masked, substitutions = _mask_command_substitutions(command)
    words = _shell_words(masked)
    segments: list[list[str]] = []
    segment: list[str] = []
    for word in words:
        if (
            word
            and set(word) <= _SHELL_OPERATOR_CHARS
            and any(ch in ";|&()\n" for ch in word)
        ):
            if segment:
                segments.append(segment)
                segment = []
        else:
            segment.append(word)
    if segment:
        segments.append(segment)

    result: list[set[str]] = []
    for segment in segments:
        tokens = segment[:]
        while tokens:
            head = tokens[0]
            if head in (
                "!",
                "time",
                "if",
                "elif",
                "while",
                "until",
                "then",
                "do",
                "{",
                "}",
            ):
                tokens.pop(0)
                if head == "time" and tokens and tokens[0] == "-p":
                    tokens.pop(0)
            elif head in ("<", ">", "<<", ">>", "<<<", "<>", ">&", "<&"):
                tokens = tokens[2:]
            elif (
                len(tokens) > 2 and head.isdigit() and tokens[1].startswith(("<", ">"))
            ):
                tokens = tokens[3:]
            elif head == "env":
                tokens.pop(0)
                split_expansions = 0
                while tokens:
                    option = tokens[0]
                    if option == "--":
                        tokens.pop(0)
                        break
                    if (
                        option in ("-S", "--split-string")
                        and len(tokens) > 1
                        and split_expansions < 2
                    ):
                        split_expansions += 1
                        try:
                            tokens = shlex.split(tokens[1]) + tokens[2:]
                        except ValueError:
                            tokens = tokens[2:]
                    elif option in ("-S", "--split-string"):
                        tokens = tokens[2:]
                    elif option in ("-u", "-C", "--unset", "--chdir"):
                        tokens = tokens[2:]
                    elif option.startswith("-") or _ASSIGNMENT.fullmatch(option):
                        tokens.pop(0)
                    else:
                        break
            elif head == "command" and len(tokens) > 1 and tokens[1] in ("-v", "-V"):
                break  # Query only; the following word is not executed.
            elif head == "command":
                tokens.pop(0)
                if tokens and tokens[0] == "-p":
                    tokens.pop(0)
            elif head == "exec":
                tokens.pop(0)
                while tokens and tokens[0] in ("-c", "-l", "-a"):
                    flag = tokens.pop(0)
                    if flag == "-a" and tokens:
                        tokens.pop(0)
            elif head == "builtin" or _ASSIGNMENT.fullmatch(head):
                tokens.pop(0)
            else:
                break
        if not tokens:
            continue
        executable = tokens[0].replace("\\", "/").rsplit("/", 1)[-1]
        result.append({" ".join(tokens), " ".join([executable, *tokens[1:]])})
        if depth < _NESTED_COMMAND_DEPTH and executable in (
            "sh",
            "bash",
            "dash",
            "zsh",
        ):
            nested = _shell_c_operand(tokens)
            if nested is not None:
                result.extend(_command_rule_forms(nested, depth + 1))

    if len(segments) == 1 and result:
        result[0].add(command)
    if depth < _NESTED_COMMAND_DEPTH:
        for nested in substitutions:
            result.extend(_command_rule_forms(nested, depth + 1))
    return result or [{command}]


_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*=.*")









def command_policy_opinion(
    command_forms: Iterable[set[str]], policy: CommandPolicy
) -> tuple[str, str] | None:
    """The strictest thing a site policy says about the commands of a line.

    ``command_forms`` is what :func:`_command_rule_forms` gives: every command
    of the line, in each spelling a permission rule would match (with and
    without the program's folder), so ``cd build && terraform apply`` and
    ``/usr/bin/terraform apply`` are both seen as ``terraform apply``. The
    policy is handed each as words split at spaces: the forms are already
    unquoted, and splitting them by the shell's rules again would fail on an
    apostrophe in an argument. The policy reads them without the quote
    characters a line the shell's rules could not split still has on them
    (:func:`core.harness.exec_policy.command_words`). ``(FORBID, reason)`` for
    a forbidden command, ``(PROMPT, reason)`` for one the policy wants
    confirmed, else ``None``.

    Failures are contained and fail closed, like the risk evaluator: a policy
    that raises or answers with something else yields a ``PROMPT``.
    """

    ask: str | None = None
    for forms in command_forms:
        for form in sorted(forms):
            # A substitution glued to a word (``delete$(…)``) is whatever
            # it prints, which may be nothing: the word is read without it.
            words = tuple(word.split(_SUBSTITUTION_MARK, 1)[0] for word in form.split())
            try:
                opinion = policy(words)
                trimmed = _without_pattern_sign(words)
                if opinion is None and trimmed:
                    opinion = policy(trimmed)
            except Exception as exc:  # noqa: BLE001 - a site policy must never crash the gate
                opinion = (
                    PROMPT,
                    f"The command policy could not be asked ({type(exc).__name__}), "
                    "so this asks first.",
                )
            if opinion is None:
                continue
            if (
                not isinstance(opinion, tuple)
                or len(opinion) != 2
                or opinion[0] not in (FORBID, PROMPT)
                or not isinstance(opinion[1], str)
            ):
                opinion = (
                    PROMPT,
                    "The command policy gave an answer that cannot be used, "
                    "so this asks first.",
                )
            kind, why = opinion
            if kind == FORBID:
                return FORBID, why
            ask = ask or why
    return (PROMPT, ask) if ask is not None else None


def _without_pattern_sign(words: tuple[str, ...]) -> tuple[str, ...]:
    """``words`` with a ``@``, ``+`` or ``!`` taken off the end of the last one.

    ``delete@(…)`` is a file-name pattern where bash's extended patterns are
    on, and can reach the program as ``delete``. The parenthesis ended the
    command for the parser here, which leaves ``delete@`` as its last word.
    Nothing when the last word does not end that way.
    """

    if not words or words[-1][-1:] not in ("@", "+", "!"):
        return ()
    return (*words[:-1], words[-1][:-1])


def shell_command_policy_opinion(
    command: str, policy: CommandPolicy
) -> tuple[str, str] | None:
    """:func:`command_policy_opinion` for a shell command line."""

    return command_policy_opinion(_command_rule_forms(command), policy)


def evaluated_command(tool_name: str, arguments: Mapping[str, object]) -> str:
    """The text the engine reads as a shell call's command.

    For code that has to judge a call the way the engine did, such as the
    scope of an approval the engine asked for.
    """

    return PermissionEngine._argument_string(tool_name, arguments)


# Tools whose only effect is changing files: DeepCode's own, and the names
# file-editing MCP servers commonly use. One set serves both this public
# helper and ``_is_file_edit_tool`` (accept-edits); a second, narrower copy
# used to live here, so ``notebook_edit`` was an edit in one mode and not the
# other.






from .permissions_ops import PermissionEngineOps

@dataclass
class PermissionEngine(PermissionEngineOps):
    """Evaluate tool calls to allow / ask / deny.

    Parameters
    ----------
    mode:
        Governs the implicit decision when no rule matches.
    rules:
        Ordered rules; later rules override earlier ones (last-match-wins).
        Rules marked ``from_project`` are matched among themselves the same
        way, and the stricter of the two results applies: a project rule can
        turn the user's ``allow`` into ``ask`` or ``deny``, never the reverse.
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
    command_policy:
        Optional site policy for shell commands, asked about each command of
        a line. It can only make the decision stricter: ``forbid`` denies the
        call, and ``prompt`` turns an ``allow`` into ``ask`` (and so into a
        deny where nobody can be asked). Off by default (``None``); the
        policy layer wires in the operator's policy file when
        ``DEEPCODE_EXEC_POLICY`` names one. A policy that raises fails closed
        to ``ask``.
    risk_evaluator:
        Optional, strictness-only advisor. When set, it runs *only* on calls
        the mode default (step 6) would allow and may turn that ``allow`` into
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
    command_policy: CommandPolicy | None = None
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
        paths.extend(self._patch_paths(arguments))
        return paths

    @staticmethod
    def _patch_paths(arguments: Mapping[str, object]) -> list[str]:
        """The files an ``apply_patch`` payload names, read as its parser does.

        Lines end at a newline only (``core.harness.tools.patch.parse_patch``):
        ``str.splitlines`` would also cut at a form feed or a Unicode line
        separator, and lose a path written after one.
        """
        patch = arguments.get("patch")
        if not isinstance(patch, str):
            return []
        paths: list[str] = []
        for line in patch.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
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

    def hits_user_settings_path(self, arguments: Mapping[str, object]) -> str | None:
        """Return the raw path if a path argument names the user's settings file.

        This reads the arguments a tool declares as paths, so it stops a call
        before it runs and covers tools DeepCode did not write. DeepCode's own
        file tools ask again of the path they resolve
        (``core.harness.tools.files._settings_refusal``), which no spelling
        of an argument gets around.
        """
        for raw in self._candidate_paths(arguments):
            if is_user_settings_path(raw, self.cwd):
                return raw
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
            from_project=rule.source is ExecutionPermissionRuleSource.PROJECT,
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
    command_policy: CommandPolicy | None = None,
) -> PermissionEngine:
    """Convenience constructor from loosely-typed inputs (config/CLI).

    ``risk_evaluator`` and ``command_policy`` are used only when passed
    explicitly; the environment is never consulted here.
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
        command_policy=command_policy,
    )

