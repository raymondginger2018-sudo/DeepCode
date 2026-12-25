"""Deferred cleanup scripts with a strict marker-terminated format.

Burp's launcher writes a temporary command script (header lines, a
``no_reboot_deletion`` marker, then ``EOSMARKER``) and executes it with
``CreateProcessW`` for cleanup work that cannot happen while the process is
alive. DEEPCODE adopts the marker format and removes the obvious footguns:

* scripts are **validated before execution** — header, ``EOSMARKER``
  terminator, entries, no embedded NUL/newline in paths, no body lines after
  the terminator;
* entries are rendered as explicit argv lists, never as an interpolated
  shell string, so execution defaults to ``shell=False``;
* execution is dry-runnable and returns a structured receipt (argv, exit
  code, deleted/remaining paths) so failures are visible and testable.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from core.agent_runtime.processes import hidden_console_kwargs

HEADER_PREFIX = "# deepcode-cleanup v1"
NO_REBOOT_MARKER = "no_reboot_deletion"
REBOOT_MARKER = "reboot_deletion"
EOS_MARKER = "EOSMARKER"
_ALLOWED_ACTIONS = frozenset({"delete", "rmdir"})


class CleanupError(ValueError):
    """A cleanup script is malformed or an entry is unsafe."""


class CleanupAction(StrEnum):
    DELETE = "delete"
    RMDIR = "rmdir"


@dataclass(frozen=True, slots=True)
class CleanupEntry:
    action: CleanupAction
    path: str

    def __post_init__(self) -> None:
        if not isinstance(self.action, CleanupAction):
            raise CleanupError(f"unknown cleanup action: {self.action!r}")
        value = str(self.path)
        if not value or "\x00" in value or "\n" in value or "\r" in value:
            raise CleanupError(f"invalid cleanup path: {self.path!r}")
        if value.strip() != value:
            raise CleanupError("cleanup path must not have leading/trailing whitespace")
        object.__setattr__(self, "path", value)

    def render(self) -> str:
        return f"{self.action.value}\t{self.path}"

    @classmethod
    def parse(cls, line: str) -> CleanupEntry:
        action, sep, path = line.partition("\t")
        if not sep or action not in _ALLOWED_ACTIONS:
            raise CleanupError(f"malformed cleanup entry: {line!r}")
        return cls(CleanupAction(action), path)


@dataclass(frozen=True, slots=True)
class CleanupScript:
    """A validated deferred-cleanup script."""

    entries: tuple[CleanupEntry, ...] = ()
    no_reboot_deletion: bool = True
    header: str = HEADER_PREFIX
    extra_headers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.header.startswith("#"):
            raise CleanupError("header must start with '#'")
        for line in self.extra_headers:
            if not line.startswith("#") or "\n" in line or "\r" in line:
                raise CleanupError(f"invalid extra header line: {line!r}")

    def render(self) -> str:
        lines: list[str] = [self.header, *self.extra_headers]
        lines.append(NO_REBOOT_MARKER if self.no_reboot_deletion else REBOOT_MARKER)
        lines.append("")
        lines.extend(entry.render() for entry in self.entries)
        lines.append("")
        lines.append(EOS_MARKER)
        return "\n".join(lines) + "\n"

    @classmethod
    def parse(cls, text: str) -> CleanupScript:
        if not text.endswith("\n"):
            raise CleanupError("cleanup script must end with a newline")
        lines = text.split("\n")[:-1]
        if not lines or not lines[0].startswith("#"):
            raise CleanupError("cleanup script is missing its header")
        header = lines[0]
        if not header.startswith(HEADER_PREFIX):
            raise CleanupError(
                f"unsupported cleanup header {header!r}; expected {HEADER_PREFIX!r}"
            )
        if EOS_MARKER not in lines:
            raise CleanupError(f"cleanup script is missing the {EOS_MARKER} terminator")
        eos = lines.index(EOS_MARKER)
        if eos != len(lines) - 1:
            raise CleanupError("cleanup script has content after EOSMARKER")
        if sum(1 for line in lines if line == EOS_MARKER) != 1:
            raise CleanupError("cleanup script contains multiple EOSMARKER lines")
        body = lines[1:eos]
        extra_headers: list[str] = []
        idx = 0
        while idx < len(body) and body[idx].startswith("#"):
            extra_headers.append(body[idx])
            idx += 1
        if idx >= len(body):
            raise CleanupError("cleanup script is missing a reboot marker")
        marker = body[idx]
        if marker not in (NO_REBOOT_MARKER, REBOOT_MARKER):
            raise CleanupError(f"unknown reboot marker: {marker!r}")
        no_reboot = marker == NO_REBOOT_MARKER
        idx += 1
        entries: list[CleanupEntry] = []
        for line in body[idx:]:
            if not line:
                continue
            entries.append(CleanupEntry.parse(line))
        return cls(
            entries=tuple(entries),
            no_reboot_deletion=no_reboot,
            header=header,
            extra_headers=tuple(extra_headers),
        )

    def write_temp_file(self, directory: str | os.PathLike[str] | None = None) -> Path:
        base = Path(directory) if directory else Path(tempfile.gettempdir())
        base.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(
            prefix="deepcode-cleanup-", suffix=".txt", dir=str(base)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(self.render())
        except BaseException:
            try:
                os.unlink(name)
            except OSError:
                pass
            raise
        return Path(name)


@dataclass(frozen=True, slots=True)
class CleanupReceipt:
    argv: tuple[str, ...]
    returncode: int | None
    executed: bool
    script_path: str = ""
    remaining: tuple[str, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "argv": list(self.argv),
            "returncode": self.returncode,
            "executed": self.executed,
            "script_path": self.script_path,
            "remaining": list(self.remaining),
            "detail": self.detail,
        }


ProcessRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def _default_runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    # stdin=DEVNULL: never inherit a possibly invalid/closed parent stdin handle
    # (CreateProcess fails with ERROR_INVALID_HANDLE under some test harnesses).
    return subprocess.run(
        list(argv),
        shell=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        **hidden_console_kwargs(),
    )


class CleanupExecutor:
    """Render → validate → write temp file → execute (or dry-run)."""

    def __init__(
        self,
        runner: ProcessRunner | None = None,
        *,
        python_executable: str = "",
        workdir: str | os.PathLike[str] | None = None,
    ) -> None:
        self._runner = runner or _default_runner
        self._python = python_executable or sys.executable
        self._workdir = Path(workdir) if workdir else None

    def execute(
        self,
        script: CleanupScript,
        *,
        dry_run: bool = False,
        keep_script: bool = False,
    ) -> CleanupReceipt:
        if not isinstance(script, CleanupScript):
            raise TypeError("execute expects a CleanupScript")
        # Round-trip through parse() so an in-memory script is held to the
        # same invariants as one loaded from disk.
        validated = CleanupScript.parse(script.render())
        temp = validated.write_temp_file(self._workdir)
        argv = (self._python, "-c", _HELPER, str(temp))
        if dry_run:
            if not keep_script:
                temp.unlink(missing_ok=True)
            return CleanupReceipt(
                argv=argv,
                returncode=None,
                executed=False,
                script_path="" if not keep_script else str(temp),
                detail="dry-run: nothing was deleted",
            )
        try:
            result = self._runner(list(argv))
            rc = result.returncode if result is not None else None
        finally:
            if not keep_script:
                temp.unlink(missing_ok=True)
        remaining = tuple(
            str(e.path) for e in validated.entries if os.path.lexists(e.path)
        )
        detail = ""
        if rc not in (0, None):
            detail = "cleanup process returned non-zero"
        return CleanupReceipt(
            argv=argv,
            returncode=rc,
            executed=True,
            script_path=str(temp) if keep_script else "",
            remaining=remaining,
            detail=detail,
        )


# Tiny stdlib-only interpreter executed in a child process (shell=False).
_HELPER = r"""
import os, sys
path = sys.argv[1]
lines = open(path, encoding='utf-8').read().split('\n')
if lines[0] != '# deepcode-cleanup v1' or lines[-2] != 'EOSMARKER':
    print('bad script', file=sys.stderr); raise SystemExit(3)
for line in lines:
    if not line or line.startswith('#') or line in ('EOSMARKER', 'no_reboot_deletion', 'reboot_deletion', ''):
        continue
    action, sep, target = line.partition('\t')
    if not sep or action not in ('delete', 'rmdir'):
        print('bad entry: ' + line, file=sys.stderr); raise SystemExit(4)
    try:
        if action == 'delete':
            os.unlink(target)
        else:
            os.rmdir(target)
    except FileNotFoundError:
        pass
"""


class DeferredCleanupQueue:
    """Collects paths during a run and flushes them as one script."""

    def __init__(self, *, no_reboot_deletion: bool = True) -> None:
        self._entries: list[CleanupEntry] = []
        self.no_reboot_deletion = no_reboot_deletion

    def delete(self, path: str | os.PathLike[str]) -> CleanupEntry:
        return self._add(CleanupAction.DELETE, path)

    def rmdir(self, path: str | os.PathLike[str]) -> CleanupEntry:
        return self._add(CleanupAction.RMDIR, path)

    def _add(self, action: CleanupAction, path: str | os.PathLike[str]) -> CleanupEntry:
        entry = CleanupEntry(action, os.fspath(path))
        if entry not in self._entries:
            self._entries.append(entry)
        return entry

    def entries(self) -> tuple[CleanupEntry, ...]:
        return tuple(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def to_script(self) -> CleanupScript:
        # Reverse creation order for rmdir/delete: children before parents when
        # paths were queued parent-first; stable for equal-depth paths.
        return CleanupScript(
            entries=tuple(reversed(self._entries)),
            no_reboot_deletion=self.no_reboot_deletion,
        )

    def flush(
        self, executor: CleanupExecutor | None = None, *, dry_run: bool = False
    ) -> CleanupReceipt:
        executor = executor or CleanupExecutor()
        receipt = executor.execute(self.to_script(), dry_run=dry_run)
        if not dry_run and receipt.returncode == 0:
            self._entries.clear()
        return receipt


def format_shell_preview(argv: Iterable[str]) -> str:
    """Human-readable preview only; execution never uses a shell string."""
    return " ".join(shlex.quote(str(part)) for part in argv)


__all__ = [
    "CleanupAction",
    "CleanupEntry",
    "CleanupError",
    "CleanupExecutor",
    "CleanupReceipt",
    "CleanupScript",
    "DeferredCleanupQueue",
    "EOS_MARKER",
    "HEADER_PREFIX",
    "NO_REBOOT_MARKER",
    "REBOOT_MARKER",
    "format_shell_preview",
]
