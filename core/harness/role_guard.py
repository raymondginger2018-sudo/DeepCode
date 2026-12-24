"""Role-scoped shell guard for delegated scan / verification sub-agents.

Design patterns re-implemented for DEEPCODE after studying Anthropic's Claude
Security plugin (proprietary; ideas only, no text/code copied):

* verifier / reader / redactor roles are read-only: no interpreters, no
  install or download commands, no mutating shell commands;
* other scan agents may use interpreters but must not kill processes, install
  or download things, or override global git configuration;
* bounty finder/verifier/reporter agents are working lanes that legitimately need
  HTTP probes (curl) and read-only interpreters (python3 -c) to reproduce
  findings, so they may use those; they still must not install tools,
  download-to-shell, kill processes, or override global git config;
* the main (lead) agent is never restricted by this guard.

The module is pure: ``evaluate_tool_call`` is deterministic and unit-testable
without spawning a hook process.  ``.deepcode/hooks/role_guard.py`` is the thin
stdin/stdout hook adapter; it is a no-op whenever no agent role is present.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

LEAD_ROLES = frozenset({"", "main", "lead", "orchestrator", "claude-security"})
READ_ONLY_ROLE_HINTS: tuple[str, ...] = (
    "verif",
    "scan-redactor",
    "scan-loader",
    "security-reader",
    "security-reviewer",
)
SCAN_ROLE_HINTS: tuple[str, ...] = ("scan-", "scan_", "attack-surface", "security-audit", "bounty-finder", "mantis-audit")
# Bounty finder/verifier/reporter lanes need live HTTP probes and read-only python
# assertions to reproduce evidence; they are a distinct class from generic
# read-only redactors so their documented workflow is not blocked.
BOUNTY_ROLES: frozenset[str] = frozenset(
    {"bounty-finder", "bounty-verifier", "bounty-reporter"}
)
SHELL_TOOL_NAMES = frozenset(
    {
        "bash",
        "shell",
        "sh",
        "terminal",
        "run_command",
        "execute",
        "exec",
        "powershell",
        "run_steps",
    }
)
# Process-stop tools bypass the shell-command regexes above; restricted roles
# must not terminate background shells/process trees either.
KILL_TOOL_NAMES = frozenset({"bash_kill", "task_stop"})
# File-mutating tools: restricted roles may edit only artifact directories
# (read-only roles never edit through these tools).
WRITE_TOOL_NAMES = frozenset(
    {
        "write",
        "edit",
        "apply_patch",
        "multi_edit",
        "multiedit",
        "notebook_edit",
        "notebookedit",
        "hashline_edit",
        "hashlineedit",
        "write_file",
        "edit_file",
        "create_file",
    }
)
_MUTATING_EXECUTABLES = frozenset(
    {
        "rm",
        "rmdir",
        "mv",
        "cp",
        "chmod",
        "chown",
        "chgrp",
        "truncate",
        "shred",
        "dd",
        "touch",
        "mkdir",
        "tee",
        "patch",
    }
)
_GIT_MUTATING = re.compile(
    r"\bgit\b[^;&|\n]*\b(?:commit|push|checkout|reset|clean|rebase|merge|apply|stash|rm|mv|tag)\b",
    re.IGNORECASE,
)
_PATCH_HEADER = re.compile(
    r"^\*\*\*\s+(?:Add File|Update File|Delete File|Move to):\s*(.+?)\s*$",
    re.MULTILINE,
)
_SHELL_TOKEN = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
_WRITE_PATH_KEYS = ("file_path", "path", "filename", "file", "target")

# Note: this module is a textual defense-in-depth layer, not an OS sandbox.
# Arbitrary interpreter execution (intentionally allowed for bounty lanes and
# scan agents that need repro assertions) can still perform I/O; enforce
# network/filesystem isolation at the DEEPCODE sandbox/permission layer.
_INTERPRETERS = frozenset(
    {
        "python",
        "python3",
        "python2",
        "py",
        "node",
        "nodejs",
        "deno",
        "bun",
        "perl",
        "ruby",
        "php",
        "powershell",
        "pwsh",
        "cmd",
        "iex",
        "lua",
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "csh",
        "tcsh",
        "fish",
        "ash",
    }
)
_DOWNLOAD_INSTALL = (
    re.compile(r"\b(?:pip|pip3|pipx|uv)\s+(?:install|add|sync)\b"),
    re.compile(r"\b(?:npm|pnpm|yarn|bun)\s+(?:install|add|i|ci)\b"),
    re.compile(r"\b(?:apt|apt-get|dnf|yum|apk|brew|choco|winget|scoop|gem|cargo|go|conda|mamba)\s+(?:install|add|get)\b"),
    re.compile(r"\b(?:Invoke-WebRequest|Invoke-RestMethod|Start-BitsTransfer)\b", re.IGNORECASE),
    re.compile(r"\b(?:git\s+clone|scp|rsync|nc|ncat|netcat|ssh)\b"),
    re.compile(r"\b(?:iwr|irm)\s+https?://", re.IGNORECASE),
)
_NETWORK_FETCH = re.compile(r"\b(?:curl|wget)\b", re.IGNORECASE)
_PIPE_TO_SHELL = re.compile(
    r"\|\s*(?:(?:sudo|env|command|xargs|nohup|nice|timeout|stdbuf|taskset|ionice)\s+(?:-[^\s]+\s+)*)?"
    r"(?:[^\s|;&]*[/\\])?(?:(?:ba|z|k|da|fi|c|tc|pw)?sh|python[0-9.]*|node|nodejs|deno|bun|perl|ruby|php|powershell|pwsh|cmd|iex)\b",
    re.IGNORECASE,
)
_COMMAND_SUBSTITUTION = re.compile(r"\$\(|`|<\(|>\(")
_FETCH_OUTPUT = re.compile(r"(?:^|\s)(?:-o|--output|-O)\s+(\S+)")
_REDIRECT_OUTPUT = re.compile(r"(?<![0-9&])(?:>>?|2>>?)\s*(\S+)")
_GIT_GLOBAL_CONFIG = re.compile(r"\bgit\b[^;&|\n]*\bconfig\b[^;&|\n]*(?:--global|--system|safe\.directory)", re.IGNORECASE)
_KILL_COMMANDS = re.compile(r"\b(?:kill|pkill|killall|taskkill|Stop-Process)\b", re.IGNORECASE)
_MUTATING = (
    re.compile(r"\b(?:rm|rmdir|mv|cp|chmod|chown|chgrp|truncate|shred|mkfs|dd)\b"),
    re.compile(r"\b(?:touch|mkdir)\b"),
    re.compile(r"\bsed\s+-i\b"),
    re.compile(r"\bgit\s+(?:commit|push|checkout|reset|clean|rebase|merge|apply|stash|rm|mv|tag)\b"),
    re.compile(r"\b(?:tee|patch)\b"),
    re.compile(r">\s*[^&|\s]"),
)
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_WRAPPERS_WITH_VALUE = frozenset(
    {"sudo", "env", "timeout", "nice", "nohup", "command", "exec", "stdbuf", "xargs", "taskset", "ionice"}
)
_WRAPPER_VALUE_FLAGS = frozenset({"-u", "-g", "-C", "-n", "-k", "-s", "-c", "-p", "--user", "--group", "--signal", "--kill-after"})
_SEGMENT_SPLIT = re.compile(r"(?:&&|\|\||[;|\n]|(?<![&<>])&(?![&>]))")
_PIPE_SPLIT = re.compile(r"(?<!\|)\|(?!\|)")
_READ_ONLY_SHELL_META = re.compile(r"[;&|\n]")
_EXECUTABLE_SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1")
_READ_ONLY_EXECUTABLES = frozenset(
    {
        "rg",
        "grep",
        "egrep",
        "fgrep",
        "ag",
        "ack",
        "ls",
        "dir",
        "cat",
        "head",
        "tail",
        "wc",
        "sort",
        "uniq",
        "cut",
        "tr",
        "nl",
        "stat",
        "file",
        "pwd",
        "echo",
        "printf",
        "which",
        "where",
        "whoami",
        "id",
        "date",
        "uname",
        "hostname",
        "basename",
        "dirname",
        "realpath",
        "readlink",
        "jq",
        "yq",
        "xxd",
        "hexdump",
        "strings",
        "findstr",
        "tree",
        "du",
        "df",
        "test",
        "true",
        "false",
        "git",
        "find",
    }
)
_GIT_READ_ONLY_SUBCOMMANDS = frozenset(
    {
        "status",
        "log",
        "diff",
        "show",
        "blame",
        "grep",
        "ls-files",
        "ls-tree",
        "rev-parse",
        "describe",
        "show-ref",
        "cat-file",
        "merge-base",
        "shortlog",
        "whatchanged",
        "diff-tree",
        "diff-files",
        "diff-index",
        "check-ignore",
        "check-attr",
        "for-each-ref",
        "symbolic-ref",
        "name-rev",
    }
)
_FIND_MUTATING_FLAGS = frozenset(
    {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
)


def classify_role(role: str, agent_type: str = "") -> str:
    """Return ``lead`` / ``read_only`` / ``scan_agent`` / ``other``.

    Only security scan / verification roles are governed; ordinary coding
    sub-agents (coder, architect, researcher …) classify as ``other`` and the
    guard leaves them alone.
    """

    value = str(role or "").strip().lower()
    kind = str(agent_type or "").strip().lower()
    if kind == "main" or value in LEAD_ROLES:
        return "lead"
    if value in BOUNTY_ROLES:
        return "bounty_agent"
    if any(hint in value for hint in READ_ONLY_ROLE_HINTS):
        return "read_only"
    if any(hint in value for hint in SCAN_ROLE_HINTS):
        return "scan_agent"
    return "other"


def command_segments(command: str) -> list[str]:
    return [seg.strip() for seg in _SEGMENT_SPLIT.split(str(command or "")) if seg.strip()]


def first_executable(segment: str) -> str:
    """Extract the real program name, skipping env assignments and wrappers."""

    tokens = segment.strip().split()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _ENV_ASSIGNMENT.match(token):
            index += 1
            continue
        name = token.strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
        for suffix in _EXECUTABLE_SUFFIXES:
            if name.endswith(suffix) and len(name) > len(suffix):
                name = name[: -len(suffix)]
                break
        if name in _WRAPPERS_WITH_VALUE:
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                flag = tokens[index].split("=", 1)[0]
                index += 1
                if flag in _WRAPPER_VALUE_FLAGS and index < len(tokens):
                    index += 1
            continue
        return name
    return ""


_COMMAND_KEYS = ("command", "cmd", "script", "code", "input")
_ARG_METADATA_KEYS = frozenset(
    {"description", "label", "metadata", "timeout", "run_in_background", "shell_id", "task_id", "kind"}
)


def _mapping_commands(data: Mapping[str, Any]) -> tuple[list[str], bool]:
    commands: list[str] = []
    found = False
    for key in _COMMAND_KEYS:
        if key not in data:
            continue
        found = True
        value = data.get(key)
        if isinstance(value, str):
            if value.strip():
                commands.append(value)
        elif value is not None:
            return [], False
    if not found:
        args = data.get("args")
        if isinstance(args, (list, tuple)):
            found = True
            text = " ".join(str(a) for a in args if a is not None)
            if text.strip():
                commands.append(text)
    if not found:
        # Hosts using a vendor-specific shell key: inspect every string value
        # rather than silently returning allow for an unparsed command.
        for key, value in data.items():
            if str(key) in _ARG_METADATA_KEYS:
                continue
            if isinstance(value, str) and value.strip():
                commands.append(value)
                found = True
    return commands, found


def _extract_commands(tool_input: Any) -> tuple[list[str], bool]:
    """Return ``(commands, extractable)``; False means fail closed."""

    if isinstance(tool_input, Mapping):
        if "steps" in tool_input:
            steps = tool_input.get("steps")
            if not isinstance(steps, (list, tuple)):
                return [], False
            commands: list[str] = []
            for step in steps:
                if isinstance(step, str):
                    if step.strip():
                        commands.append(step)
                elif isinstance(step, Mapping):
                    sub, ok = _mapping_commands(step)
                    if not ok or not sub:
                        return [], False
                    commands.extend(sub)
                else:
                    return [], False
            return commands, True
        return _mapping_commands(tool_input)
    if isinstance(tool_input, str):
        return ([tool_input] if tool_input.strip() else []), True
    return [], False


def _command_text(tool_input: Any) -> str:
    commands, _ok = _extract_commands(tool_input)
    return "\n".join(commands)


def _command_texts(tool_input: Any) -> list[str]:
    commands, _ok = _extract_commands(tool_input)
    return commands


def _pipe_executes_interpreter(command: str) -> bool:
    parts = _PIPE_SPLIT.split(str(command or ""))
    for part in parts[1:]:
        if first_executable(part.strip()) in _INTERPRETERS:
            return True
    return False


def _fetch_escape(command: str) -> str | None:
    """Detect a network fetch chained into shell/chmod/executed download in one command."""

    if not _NETWORK_FETCH.search(command):
        return None
    segments = command_segments(command)
    for segment in segments:
        executable = first_executable(segment)
        if executable in _INTERPRETERS or executable == "chmod":
            return f"fetch combined with executable/chmod ({executable!r})"
    targets: set[str] = set()
    for pattern in (_FETCH_OUTPUT, _REDIRECT_OUTPUT):
        for match in pattern.finditer(command):
            target = match.group(1).strip("'\"")
            if target and target not in {"&1", "&2", "/dev/null", "nul"}:
                targets.add(target)
    if targets:
        names = {
            t.replace("\\", "/").rsplit("/", 1)[-1]
            for t in targets
            if t.replace("\\", "/").rsplit("/", 1)[-1]
        }
        for segment in segments:
            if _NETWORK_FETCH.search(segment):
                continue
            for token in segment.split():
                raw = token.strip("'\"")
                norm = raw.replace("\\", "/")
                if raw in targets or norm in targets or norm.rsplit("/", 1)[-1] in names:
                    return f"fetch output executed ({raw})"
    return None


def _git_is_read_only(segment: str) -> bool:
    tokens = segment.split()
    for index, token in enumerate(tokens):
        if token.strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower() != "git":
            continue
        cursor = index + 1
        while cursor < len(tokens):
            token = tokens[cursor]
            if not token.startswith("-"):
                return token.lower() in _GIT_READ_ONLY_SUBCOMMANDS
            if token in {"-C", "--git-dir", "--work-tree", "-c", "--namespace"}:
                cursor += 1
            elif "=" in token:
                pass
            elif token in {"--version", "--help", "-h"}:
                return True
            cursor += 1
        return False
    return False


def _split_segment(segment: str) -> tuple[str, list[str]]:
    """Return ``(executable, args)`` for one shell segment, skipping wrappers."""

    tokens = [tok.strip("'\"") for tok in _SHELL_TOKEN.findall(str(segment or ""))]
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _ENV_ASSIGNMENT.match(token):
            index += 1
            continue
        name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
        for suffix in _EXECUTABLE_SUFFIXES:
            if name.endswith(suffix) and len(name) > len(suffix):
                name = name[: -len(suffix)]
                break
        if name in _WRAPPERS_WITH_VALUE:
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                flag = tokens[index].split("=", 1)[0]
                index += 1
                if flag in _WRAPPER_VALUE_FLAGS and index < len(tokens):
                    index += 1
            continue
        return name, tokens[index + 1 :]
    return "", []


def artifact_roots(cwd: str = "") -> tuple[Path, ...]:
    """Directories delegated bounty agents may write to (evidence/artifacts)."""

    roots: list[Path] = []
    env_root = os.environ.get("BOUNTY_ROOT", "").strip()
    if env_root:
        configured = Path(os.path.expanduser(env_root))
        roots.append(configured)
        parent = configured.parent
        if parent.name.lower() == "bounty":
            roots.append(parent)
    else:
        roots.append(Path(__file__).resolve().parents[2] / "bounty")
    if cwd:
        roots.append(Path(os.path.expanduser(cwd)) / "bounty")
    roots.append(Path(tempfile.gettempdir()))
    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            resolved = root
        key = os.path.normcase(str(resolved))
        if key not in seen:
            seen.add(key)
            unique.append(resolved)
    return tuple(unique)


def _path_allowed(raw: str, cwd: str) -> bool:
    value = str(raw or "").strip().strip("'\"")
    if not value or value in {"-", "/dev/null", "nul", "NUL", "&1", "&2"}:
        return True
    if value.startswith("$") or "%" in value:
        return False
    candidate = Path(os.path.expanduser(value))
    if not candidate.is_absolute():
        base = Path(cwd) if cwd else Path.cwd()
        candidate = base / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate
    key = os.path.normcase(str(resolved))
    for root in artifact_roots(cwd):
        prefix = os.path.normcase(str(root)).rstrip("\\/")
        if key == prefix or key.startswith(prefix + os.sep):
            return True
    return False


def _write_targets(tool_name: str, tool_input: Any) -> tuple[list[str], bool]:
    """Return ``(paths, extractable)`` for a file-mutating tool call."""

    if not isinstance(tool_input, Mapping):
        return [], False
    if tool_name in {"apply_patch", "multi_edit", "multiedit"}:
        patch = tool_input.get("patch", tool_input.get("input", ""))
        if not isinstance(patch, str) or not patch.strip():
            return [], False
        paths = [match.strip() for match in _PATCH_HEADER.findall(patch)]
        return paths, bool(paths)
    for key in _WRITE_PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return [value], True
    return [], False


def _redirection_targets(command: str) -> list[str]:
    targets: list[str] = []
    for pattern in (_FETCH_OUTPUT, _REDIRECT_OUTPUT):
        for match in pattern.finditer(command):
            target = match.group(1).strip("'\"")
            if target and target not in {"&1", "&2", "/dev/null", "nul", "NUL"}:
                targets.append(target)
    return targets


def _sed_targets(args: list[str]) -> list[str]:
    targets: list[str] = []
    skip_next = False
    expression_seen = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in {"-e", "-f"}:
            skip_next = True
            expression_seen = True
            continue
        if arg.startswith("-"):
            continue
        if not expression_seen:
            expression_seen = True
            continue
        targets.append(arg)
    return targets


def _bounty_mutation_violation(command: str, cwd: str) -> str | None:
    if _GIT_MUTATING.search(command):
        return "bounty agents must not mutate source repositories with git"
    for target in _redirection_targets(command):
        if not _path_allowed(target, cwd):
            return f"shell redirection outside artifact roots: {target}"
    for segment in command_segments(command):
        executable, args = _split_segment(segment)
        if not executable:
            continue
        if executable == "sed":
            in_place = any(
                arg == "-i" or arg.startswith("-i") or arg.startswith("--in-place")
                for arg in args
            )
            if in_place:
                paths = _sed_targets(args)
                if not paths:
                    return "sed in-place edit has no verifiable target"
                for path in paths:
                    if not _path_allowed(path, cwd):
                        return f"sed in-place edit outside artifact roots: {path}"
            continue
        if executable not in _MUTATING_EXECUTABLES:
            continue
        if executable == "patch":
            return "patch command is not allowed for delegated bounty agents"
        if executable == "dd":
            for arg in args:
                if arg.startswith("of="):
                    path = arg.split("=", 1)[1]
                    if not _path_allowed(path, cwd):
                        return f"dd output outside artifact roots: {path}"
            continue
        values = [arg for arg in args if not arg.startswith("-")]
        if executable in {"chmod", "chown", "chgrp"} and values:
            values = values[1:]
        if not values:
            if executable in {"rm", "rmdir", "mv", "cp", "touch", "mkdir", "tee", "truncate"}:
                return f"{executable} has no verifiable path target"
            continue
        for value in values:
            if not _path_allowed(value, cwd):
                return f"{executable} target outside artifact roots: {value}"
    return None


def _evaluate_command(command: str, *, kind: str, role: str, cwd: str = "") -> dict[str, Any]:
    if _GIT_GLOBAL_CONFIG.search(command):
        return {
            "decision": "deny",
            "rule": "git_global_config",
            "reason": "delegated agents must not change global/system git configuration or safe.directory",
            "role_class": kind,
        }
    if _KILL_COMMANDS.search(command):
        return {
            "decision": "deny",
            "rule": "kill_process",
            "reason": "delegated agents must not kill processes",
            "role_class": kind,
        }
    if _COMMAND_SUBSTITUTION.search(command):
        return {
            "decision": "deny",
            "rule": "command_substitution",
            "reason": "delegated agents must not use shell command substitution/process substitution",
            "role_class": kind,
        }
    if kind == "bounty_agent" and (
        _PIPE_TO_SHELL.search(command) or _pipe_executes_interpreter(command)
    ):
        return {
            "decision": "deny",
            "rule": "pipe_to_shell",
            "reason": "delegated bounty agents must not pipe network responses into a shell or interpreter",
            "role_class": kind,
        }
    if kind == "bounty_agent":
        escape = _fetch_escape(command)
        if escape is not None:
            return {
                "decision": "deny",
                "rule": "download_to_shell",
                "reason": f"delegated bounty agents must not download-to-shell: {escape}",
                "role_class": kind,
            }
        violation = _bounty_mutation_violation(command, cwd)
        if violation is not None:
            return {
                "decision": "deny",
                "rule": "mutation_outside_artifact_root",
                "reason": violation,
                "role_class": kind,
            }
    if kind != "bounty_agent" and _NETWORK_FETCH.search(command):
        return {
            "decision": "deny",
            "rule": "install_or_download",
            "reason": "delegated scan agents must not install or download anything",
            "role_class": kind,
        }
    for pattern in _DOWNLOAD_INSTALL:
        if pattern.search(command):
            return {
                "decision": "deny",
                "rule": "install_or_download",
                "reason": "delegated scan agents must not install or download anything",
                "role_class": kind,
            }
    if kind == "read_only":
        if _READ_ONLY_SHELL_META.search(command):
            return {
                "decision": "deny",
                "rule": "shell_metacharacters_in_read_only_role",
                "reason": f"read-only role {role!r} must not use shell metacharacters/pipelines",
                "role_class": kind,
            }
        segments = command_segments(command)
        for segment in segments:
            executable = first_executable(segment)
            if executable in _INTERPRETERS:
                return {
                    "decision": "deny",
                    "rule": "interpreter_in_read_only_role",
                    "reason": f"read-only role {role!r} must not run interpreter {executable!r}",
                    "role_class": kind,
                }
        for pattern in _MUTATING:
            if pattern.search(command):
                return {
                    "decision": "deny",
                    "rule": "mutation_in_read_only_role",
                    "reason": f"read-only role {role!r} must not run a mutating shell command",
                    "role_class": kind,
                }
        for segment in segments:
            executable = first_executable(segment)
            if not executable:
                continue
            if executable not in _READ_ONLY_EXECUTABLES:
                return {
                    "decision": "deny",
                    "rule": "read_only_command_not_allowed",
                    "reason": f"read-only role {role!r} may not run {executable!r}",
                    "role_class": kind,
                }
            if executable == "git" and not _git_is_read_only(segment):
                return {
                    "decision": "deny",
                    "rule": "read_only_git_subcommand",
                    "reason": f"read-only role {role!r} may only run read-only git subcommands",
                    "role_class": kind,
                }
            if executable == "find" and any(
                token in _FIND_MUTATING_FLAGS for token in segment.split()
            ):
                return {
                    "decision": "deny",
                    "rule": "mutation_in_read_only_role",
                    "reason": f"read-only role {role!r} must not run find with mutating action",
                    "role_class": kind,
                }
    return {"decision": "allow", "rule": "", "reason": "", "role_class": kind}


def evaluate_tool_call(
    tool_name: str,
    tool_input: Any,
    *,
    role: str = "",
    agent_type: str = "",
    cwd: str = "",
) -> dict[str, Any]:
    """Decide allow/deny for one tool call from a delegated agent's role."""

    kind = classify_role(role, agent_type)
    if kind in {"lead", "other"}:
        return {"decision": "allow", "rule": "", "reason": "", "role_class": kind}
    name = str(tool_name or "").strip().lower()
    if name in KILL_TOOL_NAMES:
        return {
            "decision": "deny",
            "rule": "kill_process",
            "reason": "delegated agents must not kill background processes",
            "role_class": kind,
        }
    if name in WRITE_TOOL_NAMES:
        if kind == "read_only":
            return {
                "decision": "deny",
                "rule": "write_in_read_only_role",
                "reason": f"read-only role {role!r} must not modify files",
                "role_class": kind,
            }
        if kind == "bounty_agent":
            targets, ok = _write_targets(name, tool_input)
            if not ok or not targets:
                return {
                    "decision": "deny",
                    "rule": "mutation_outside_artifact_root",
                    "reason": "file-mutating tool call has no verifiable artifact target",
                    "role_class": kind,
                }
            for target in targets:
                if not _path_allowed(target, cwd):
                    return {
                        "decision": "deny",
                        "rule": "mutation_outside_artifact_root",
                        "reason": f"write outside bounty artifact roots: {target}",
                        "role_class": kind,
                    }
        return {"decision": "allow", "rule": "", "reason": "", "role_class": kind}
    if name not in SHELL_TOOL_NAMES:
        return {"decision": "allow", "rule": "", "reason": "", "role_class": kind}

    commands, extractable = _extract_commands(tool_input)
    if not extractable:
        return {
            "decision": "deny",
            "rule": "unparsable_shell_input",
            "reason": "delegated shell tool call has no extractable command; failing closed",
            "role_class": kind,
        }
    if not commands:
        return {"decision": "allow", "rule": "", "reason": "", "role_class": kind}

    for command in commands:
        verdict = _evaluate_command(command, kind=kind, role=role, cwd=cwd)
        if verdict["decision"] == "deny":
            return verdict
    return {"decision": "allow", "rule": "", "reason": "", "role_class": kind}


__all__ = [
    "BOUNTY_ROLES",
    "KILL_TOOL_NAMES",
    "WRITE_TOOL_NAMES",
    "artifact_roots",
    "LEAD_ROLES",
    "READ_ONLY_ROLE_HINTS",
    "SCAN_ROLE_HINTS",
    "SHELL_TOOL_NAMES",
    "classify_role",
    "command_segments",
    "evaluate_tool_call",
    "first_executable",
]
