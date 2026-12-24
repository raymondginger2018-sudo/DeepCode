"""PowerShell tool for Windows workspaces.

DEEPCODE's shell tool speaks bash. On Windows that means Git Bash, which is a
good fit for POSIX scripts but the wrong host for the cmdlets Windows users
actually reach for (`Get-ChildItem`, `Select-String`, `robocopy`) and for
paths written `C:\\...`.

This tool runs a script with the host PowerShell, without going through bash:

* ``pwsh`` (PowerShell 7) is preferred, then ``powershell.exe`` (5.1)
* the script travels as ``-EncodedCommand`` (base64 UTF-16LE), so neither the
  sandbox launcher's command line nor PowerShell's own quote handling can
  reinterpret it
* the workspace is the working directory; the command goes through the same
  ``build_exec_command`` path as bash, so whichever backend is active wraps
  both shells (the Job Object keeps process-tree isolation and the egress
  proxy; ``sandbox-user`` adds the real NTFS write fence). The description is
  generated from ``fences_writes()`` so it states the truth per backend. In a
  read-only workspace it asks the same path for a write fence, so it works
  wherever bash does and refuses with an explicit error where no backend can
  enforce read-only.
* output is capped like the bash tool's, and the process tree is terminated on
  timeout or cancellation

Exit codes are interpreted through :mod:`powershell_semantics`: a native
cmdlet exits 0 whether or not it found anything, while ``grep``/``rg``/
``findstr`` use 1 for "no match" and ``robocopy`` packs 0-7 as success.
"""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
from typing import Any

from core.agent_runtime.processes import (
    start_process_group,
    terminate_process_tree,
)
from core.agent_runtime.tools.base import Tool, ToolResult, tool_parameters
from core.harness.command_guard import screen_all
from core.harness.env_sanitize import child_env
from core.harness.sandbox import build_exec_command, fences_writes
from core.harness.tools.powershell_semantics import describe_exit

_MAX_OUTPUT_CHARS = 30_000
_DEFAULT_TIMEOUT_S = 120.0
_MAX_TIMEOUT_S = 600.0
_AUTO = object()


def host_shell() -> tuple[str, ...] | None:
    """The PowerShell argv prefix, or ``None`` when no host is installed.

    ``pwsh`` first: it is the same language on every OS and has the operators
    (``&&``, ``||``, ternary) 5.1 lacks. ``powershell.exe`` is the Windows
    fallback that is always present there.
    """

    for candidate in ("pwsh", "powershell"):
        executable = shutil.which(candidate)
        if executable:
            return (
                executable,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
            )
    return None


def encode_script(script: str) -> str:
    """Base64 UTF-16LE, the form both PowerShell editions accept."""

    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def script_argv(shell: tuple[str, ...], script: str) -> list[str]:
    """The argv for ``shell`` running ``script``.

    The host prefix ends in ``-Command``; replace it with ``-EncodedCommand``
    so the script is one opaque token. That matters under the Windows Job
    Object launcher, which rebuilds a command line with ``list2cmdline``:
    PowerShell's own quote rules are not the C runtime's, so a script holding
    quotes could otherwise arrive altered. A caller-supplied prefix without
    ``-Command`` keeps its last-argument convention.
    """

    prefix = list(shell)
    if prefix and prefix[-1].lower() == "-command":
        return [*prefix[:-1], "-EncodedCommand", encode_script(script)]
    return [*prefix, script]


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The PowerShell script to run.",
            },
            "timeout": {
                "type": "number",
                "description": (
                    f"Timeout in seconds (default {int(_DEFAULT_TIMEOUT_S)}, "
                    f"max {int(_MAX_TIMEOUT_S)})."
                ),
            },
        },
        "required": ["command"],
    }
)
class PowerShellTool(Tool):
    """Run a PowerShell command in the workspace."""

    def __init__(
        self,
        workspace: str,
        *,
        shell: tuple[str, ...] | None | object = _AUTO,
        read_only_workspace: bool = False,
        sandbox_enabled: bool | None = None,
    ) -> None:
        self._workspace = str(workspace)
        self._shell = host_shell() if shell is _AUTO else shell
        self._read_only_workspace = read_only_workspace
        self._sandbox_enabled = sandbox_enabled

    @property
    def name(self) -> str:
        return "powershell"

    @property
    def description(self) -> str:
        if self._shell and os.path.basename(self._shell[0]).lower().startswith("pwsh"):
            edition = (
                "PowerShell 7 (pwsh): `&&`/`||`, ternary and null-coalescing work."
            )
        else:
            edition = (
                "Windows PowerShell 5.1: `&&`/`||` are a parser error (use "
                "`A; if ($?) { B }`), and do not redirect a native exe's "
                "stderr with `2>&1`."
            )
        if self._read_only_workspace:
            if fences_writes():
                posture = (
                    "The workspace is read-only and there is no network: "
                    "writes are fenced to the workspace."
                )
            else:
                posture = (
                    "The workspace is read-only, but this platform has no "
                    "sandbox that can fence writes, so commands are refused "
                    "and nothing runs."
                )
        elif self._sandbox_enabled is False:
            posture = (
                "The command sandbox is disabled by the current Full Access "
                "profile, so it runs unwrapped and can write outside the "
                "workspace."
            )
        elif fences_writes():
            posture = (
                "It runs inside the command sandbox: writes are fenced to the "
                "workspace and egress follows the sandbox policy."
            )
        else:
            posture = (
                "It runs under the command sandbox for process-tree isolation "
                "and egress policy, but this platform does NOT fence filesystem "
                "writes: it can write outside the workspace."
            )
        return (
            "Run a PowerShell script in the workspace and return its output. "
            f"{edition} Native cmdlets exit 0 regardless of results; grep/rg/"
            "findstr exit 1 on no match and robocopy uses 0-7 for success, "
            f"which this tool accounts for. {posture} Prefer the bash tool for "
            "POSIX scripts."
        )

    async def execute(self, **kwargs: Any) -> Any:
        command = str(kwargs.get("command") or "")
        if not command.strip():
            return "Error: command is required."
        if self._shell is None:
            return (
                "Error: PowerShell is not installed (looked for pwsh and "
                "powershell). Use the bash tool instead."
            )
        try:
            timeout = float(kwargs.get("timeout") or _DEFAULT_TIMEOUT_S)
        except (TypeError, ValueError):
            timeout = _DEFAULT_TIMEOUT_S
        timeout = max(1.0, min(timeout, _MAX_TIMEOUT_S))

        # Same pre-execution policy screen as the bash tool: destructive
        # cmdlet/argv patterns (Remove-Item, Format-Volume, ...) are blocked
        # unless the operator explicitly consents through the permission layer.
        screened = screen_all(command, workspace=self._workspace)
        if screened:
            return (
                f"Error: command blocked by policy screen ({screened}). "
                "Do not retry the command unchanged. Use a narrower command or ask the user. "
                "If a DEEPCODE_* variable is named above, only the operator can set it in "
                "DeepCode's environment; adding it to the command has no effect."
            )

        try:
            wrapped = build_exec_command(
                argv=script_argv(self._shell, command),
                workspace=self._workspace,
                enabled=self._sandbox_enabled,
                read_only=self._read_only_workspace,
                allow_network=False if self._read_only_workspace else None,
            )
        except OSError as exc:
            return f"Error: could not prepare the PowerShell command: {exc}"

        try:
            try:
                process = await start_process_group(
                    *wrapped.argv,
                    cwd=self._workspace,
                    # Same policy as bash: DeepCode's own model keys and Python
                    # environment stay out; the sandbox's egress proxy merges
                    # last.
                    env=child_env(dict(wrapped.extra_env)),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
            except OSError as exc:
                return f"Error: could not start PowerShell: {exc}"

            try:
                output, _ = await asyncio.wait_for(
                    process.communicate(), timeout=timeout
                )
            except asyncio.TimeoutError:
                await terminate_process_tree(process)
                return f"Error: PowerShell command timed out after {timeout:g}s."
            except asyncio.CancelledError:
                await terminate_process_tree(process)
                raise
        finally:
            wrapped.cleanup()

        text = (output or b"").decode("utf-8", errors="replace")
        exit_code = process.returncode or 0
        verdict = describe_exit(command, exit_code)
        truncated = len(text) > _MAX_OUTPUT_CHARS
        if truncated:
            text = (
                text[:_MAX_OUTPUT_CHARS]
                + f"\n... (output truncated at {_MAX_OUTPUT_CHARS} characters)"
            )
        header = f"exit {exit_code}"
        if verdict.message:
            header = f"{header} ({verdict.message})"
        body = f"{header}\n{text}" if text else header
        return ToolResult(
            body,
            is_error=verdict.is_error,
            metadata={"exit_code": exit_code, "truncated": truncated},
        )


__all__ = ["PowerShellTool", "host_shell"]
