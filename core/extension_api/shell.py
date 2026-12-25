"""Structured shell execution with an explicitly dangerous escape hatch.

Mirrors Burp's ``ShellUtils`` split: ``execute`` runs a parsed argv list with
no shell expansion and structured options; ``dangerously_execute`` takes a
raw shell string and says so in its name so callers and reviewers cannot miss
it. Behaviour on timeout, stderr and non-zero exit is configured per call
instead of hard-coded.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from core.agent_runtime.processes import hidden_console_kwargs


class StderrBehavior(StrEnum):
    CAPTURE = "capture"
    MERGE = "merge"
    DISCARD = "discard"


class ExitCodeBehavior(StrEnum):
    RETURN = "return"
    RAISE_ON_NONZERO = "raise_on_nonzero"


class TimeoutBehavior(StrEnum):
    KILL_AND_RETURN = "kill_and_return"
    RAISE = "raise"


class ShellExecutionError(RuntimeError):
    """Base failure for shell execution helpers."""


class ShellTimeoutError(ShellExecutionError):
    def __init__(self, result: ExecuteResult) -> None:
        self.result = result
        super().__init__(f"command timed out after {result.timeout_s}s")


class ShellNonZeroExitError(ShellExecutionError):
    def __init__(self, result: ExecuteResult) -> None:
        self.result = result
        super().__init__(
            f"command exited with code {result.returncode}: {' '.join(result.command)}"
        )


@dataclass(frozen=True, slots=True)
class ExecuteOptions:
    cwd: str | None = None
    timeout_s: float | None = 30.0
    env: Mapping[str, str] | None = None
    stderr_behavior: StderrBehavior = StderrBehavior.CAPTURE
    exit_code_behavior: ExitCodeBehavior = ExitCodeBehavior.RETURN
    timeout_behavior: TimeoutBehavior = TimeoutBehavior.KILL_AND_RETURN
    max_output_bytes: int = 1_000_000

    def __post_init__(self) -> None:
        if self.timeout_s is not None and self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive or None")
        if self.max_output_bytes < 1:
            raise ValueError("max_output_bytes must be >= 1")


@dataclass(frozen=True, slots=True)
class ExecuteResult:
    command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration_ms: float
    timed_out: bool = False
    truncated: bool = False
    timeout_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": list(self.command),
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": round(self.duration_ms, 3),
            "timed_out": self.timed_out,
            "truncated": self.truncated,
        }


def _truncate(text: str, limit_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= limit_bytes:
        return text, False
    clipped = encoded[:limit_bytes].decode("utf-8", "ignore")
    return clipped, True


class ShellExecutor:
    """Run commands with structured behaviour options."""

    def __init__(self, default_options: ExecuteOptions | None = None) -> None:
        self.default_options = default_options or ExecuteOptions()

    def _build_env(self, overlay: Mapping[str, str] | None) -> dict[str, str] | None:
        if overlay is None:
            return None
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in overlay.items()})
        return env

    def _run(
        self,
        argv: Sequence[str],
        *,
        options: ExecuteOptions,
        shell: bool,
        raw_command: str | None = None,
    ) -> ExecuteResult:
        if not argv or any(not isinstance(part, str) or part == "" for part in argv):
            raise ValueError(
                "command must be a non-empty sequence of non-empty strings"
            )
        command_tuple = (raw_command,) if raw_command is not None else tuple(argv)
        stderr_target: Any
        if options.stderr_behavior is StderrBehavior.MERGE:
            stderr_target = subprocess.STDOUT
        elif options.stderr_behavior is StderrBehavior.DISCARD:
            stderr_target = subprocess.DEVNULL
        else:
            stderr_target = subprocess.PIPE
        started = time.perf_counter()
        proc = subprocess.Popen(
            argv if not shell else raw_command,
            shell=shell,
            cwd=options.cwd,
            env=self._build_env(options.env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr_target,
            text=True,
            encoding="utf-8",
            errors="replace",
            **hidden_console_kwargs(),
        )
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=options.timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            stdout, stderr = proc.communicate()
        duration_ms = (time.perf_counter() - started) * 1000
        stdout = stdout or ""
        stderr = "" if stderr is None else stderr
        out_trunc, out_flag = _truncate(stdout, options.max_output_bytes)
        err_trunc, err_flag = _truncate(stderr, options.max_output_bytes)
        result = ExecuteResult(
            command=command_tuple,
            returncode=int(proc.returncode if proc.returncode is not None else -9),
            stdout=out_trunc,
            stderr=err_trunc,
            duration_ms=duration_ms,
            timed_out=timed_out,
            truncated=out_flag or err_flag,
            timeout_s=options.timeout_s,
        )
        if timed_out and options.timeout_behavior is TimeoutBehavior.RAISE:
            raise ShellTimeoutError(result)
        if (
            not timed_out
            and result.returncode != 0
            and options.exit_code_behavior is ExitCodeBehavior.RAISE_ON_NONZERO
        ):
            raise ShellNonZeroExitError(result)
        return result

    def execute(
        self,
        *args: str,
        options: ExecuteOptions | None = None,
        cwd: str | None = None,
        timeout_s: float | None = None,
    ) -> ExecuteResult:
        """Run an argv list without a shell (no globbing/expansion/injection)."""
        opts = options or self.default_options
        if cwd is not None or timeout_s is not None:
            opts = ExecuteOptions(
                cwd=cwd if cwd is not None else opts.cwd,
                timeout_s=timeout_s if timeout_s is not None else opts.timeout_s,
                env=opts.env,
                stderr_behavior=opts.stderr_behavior,
                exit_code_behavior=opts.exit_code_behavior,
                timeout_behavior=opts.timeout_behavior,
                max_output_bytes=opts.max_output_bytes,
            )
        return self._run(list(args), options=opts, shell=False)

    def dangerously_execute(
        self, command: str, *, options: ExecuteOptions | None = None
    ) -> ExecuteResult:
        """Run a raw command string through the system shell.

        The name is deliberately alarming: shell metacharacters in ``command``
        are interpreted. Prefer :meth:`execute` wherever argv is known.
        """
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty string")
        opts = options or self.default_options
        return self._run([command], options=opts, shell=True, raw_command=command)


__all__ = [
    "ExecuteOptions",
    "ExecuteResult",
    "ExitCodeBehavior",
    "ShellExecutionError",
    "ShellExecutor",
    "ShellNonZeroExitError",
    "ShellTimeoutError",
    "StderrBehavior",
    "TimeoutBehavior",
]
