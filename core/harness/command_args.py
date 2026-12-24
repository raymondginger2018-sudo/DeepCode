"""Shell argv splitting helpers shared by command guard and policy."""

from __future__ import annotations

import re
import shlex

_CONTROL_CHARS = ";&|\n"


_OPERATOR_SPLIT = re.compile(r"(?:\|\||\||&&|&|;|\n)")


_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


_COMMAND_WRAPPERS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
    "nohup": frozenset(),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "command": frozenset(),
    "exec": frozenset({"-a"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    # GNU and BSD xargs; the rest of the line is the command run on the input.
    "xargs": frozenset(
        {
            "-n",
            "-I",
            "-L",
            "-P",
            "-d",
            "-s",
            "-E",
            "-a",
            "-J",
            "-R",
            "-S",
            "--max-args",
            "--max-procs",
            "--max-chars",
            "--delimiter",
            "--arg-file",
            "--process-slot-var",
        }
    ),
}


def _env_split_string(flag: str, rest: list[str]) -> str | None:
    """The string of ``env -S STRING`` (any spelling), taken from ``rest``."""

    if flag in ("-S", "--split-string"):
        return rest.pop(0) if rest else ""
    if flag.startswith("--split-string="):
        return flag.partition("=")[2]
    if flag.startswith("-S"):
        return flag[2:]
    return None


def _program(token: str) -> str:
    """The bare program name, without directory or Windows extension."""

    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        if name.endswith(suffix):
            name = name.removesuffix(suffix)
    return name


def _unwrap(tokens: list[str]) -> list[str]:
    """The command that environment assignments and wrappers end up running."""

    while tokens:
        if _ASSIGNMENT.match(tokens[0]):
            tokens = tokens[1:]
            continue
        program = _program(tokens[0])
        value_flags = _COMMAND_WRAPPERS.get(program)
        if value_flags is None:
            return tokens
        tokens = tokens[1:]
        while tokens and tokens[0].startswith("-"):
            flag = tokens.pop(0)
            if flag == "--":
                break
            split = _env_split_string(flag, tokens) if program == "env" else None
            if split is not None:
                # ``env -S`` splits its string into the arguments that follow.
                try:
                    tokens = shlex.split(split) + tokens
                except ValueError:
                    return []
            elif flag in value_flags and tokens:
                tokens.pop(0)
        if program == "timeout" and tokens:
            tokens = tokens[1:]  # the duration
    return tokens


def _command_argvs(command: str) -> list[list[str]]:
    """The argv of each simple command, split on unquoted control operators."""

    lexer = shlex.shlex(command, posix=True, punctuation_chars=_CONTROL_CHARS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        # Unbalanced quotes etc.: screen the pieces that still parse and
        # don't guess at the rest; the sandbox remains the boundary.
        pieces = []
        for raw in _OPERATOR_SPLIT.split(command):
            try:
                pieces.append(shlex.split(raw, comments=False, posix=True))
            except ValueError:
                continue
        return pieces
    commands: list[list[str]] = [[]]
    for token in tokens:
        if token and all(char in _CONTROL_CHARS for char in token):
            commands.append([])
        else:
            commands[-1].append(token)
    return commands
