"""Native bash tool (P2).

Runs a shell command inside the P1 workspace sandbox (reusing
``core.harness.sandbox.build_exec_command`` — no duplicated sandbox logic).
Large output is capped and spilled to a temp file with an inline preview, so
a chatty command never blows the context. A small declarative preflight
refuses known-interactive scaffolds that would otherwise hang the agent.

``screen_all`` (:mod:`core.harness.command_guard`) runs before the command
reaches the shell. The destructive-command screen is always on. With
``DEEPCODE_COMMAND_SCREEN=strict`` it also refuses remote scripts piped into an
interpreter, installs from unknown package indexes and one-edit package names,
which matters when the command text may not be the model's own (an
intermediary between us and the provider can rewrite a tool call on its way
back). The child never receives DeepCode's own model keys, so a plain ``env``
cannot copy them into the transcript; with ``DEEPCODE_BASH_SCRUB_ENV=1`` it gets
a credential-scrubbed environment (:mod:`core.harness.env_sanitize`). The
strict screens and the scrub are opt-in because everyday work (``curl | sh``
installers, package mirrors, ``gh``/``aws`` reading tokens from the
environment) would otherwise break for every user.

None of this is the security boundary. The sandbox is.
"""

from __future__ import annotations

import asyncio
import codecs
import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from core.agent_runtime.helpers import head_tail_preview
from core.agent_runtime.processes import (
    start_process_group,
    terminate_process_tree,
)
from core.agent_runtime.tools.base import Tool, ToolResult, tool_parameters
from core.harness.command_guard import python_isolation_hint, screen_all
from core.harness.env_sanitize import child_env
from core.harness.sandbox import build_exec_command, fences_writes
from core.harness.tools.background import get_background_shells

# Tools that only do something where ``bash`` is offered. A ``code`` program is
# a process of its own: it can open files and start commands whatever tool
# functions it is handed. ``run_steps`` runs commands, and the other two read
# and stop background commands that only ``bash`` can start.
NEEDS_BASH = frozenset({"code", "run_steps", "bash_output", "bash_kill"})


def follow_bash(names: tuple[str, ...]) -> tuple[str, ...] | None:
    """Drop the ``NEEDS_BASH`` tools from a tool list that has no ``bash``.

    A narrowing filter in the AgentRunSpec contract (``None`` means
    unchanged). It runs last in a Session's chain, so it holds however
    ``bash`` was left out: a preset's ``disallowed-tools`` or ``tools`` list,
    a Skill's ``allowed-tools``, a sub-agent's tool list.
    """
    if "bash" in names or NEEDS_BASH.isdisjoint(names):
        return None
    return tuple(name for name in names if name not in NEEDS_BASH)

_MAX_OUTPUT_CHARS = 30_000
_DEFAULT_TIMEOUT = 120

# Declarative preflight: (needle in command, required non-interactive flag,
# hint). Interactive scaffolds hang forever waiting on stdin; refuse fast with
# a fix instead of timing out. Add a case = add a row (no scattered ifs).
_INTERACTIVE_SCAFFOLDS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("create-next-app", ("--yes", "-y"), "pass --yes"),
    ("npm init", ("--yes", "-y"), "use `npm init -y`"),
    ("npm create", ("--yes", "-y"), "pass --yes"),
    ("yarn create", ("--yes", "-y"), "pass --yes"),
    ("create-react-app", ("--template",), "specify --template to avoid prompts"),
    ("vue create", ("--default", "-d"), "use `vue create -d`"),
)


async def _pump_stdout(
    proc: asyncio.subprocess.Process, chunks: list[str], handle: Any
) -> None:
    """Read merged stdout/stderr incrementally, notifying the live observer."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    stream = proc.stdout
    if stream is None:
        return
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        text = decoder.decode(chunk)
        if text:
            chunks.append(text)
            if handle is not None:
                handle.output(text)
    tail = decoder.decode(b"", final=True)
    if tail:
        chunks.append(tail)
        if handle is not None:
            handle.output(tail)


async def _wait_for_exit(
    proc: asyncio.subprocess.Process,
    reader: asyncio.Task[None],
    handle: Any,
    timeout: float,
) -> str:
    """Wait for the process to exit, the deadline, or a Ctrl+B promotion.

    Returns ``"exit"``, ``"timeout"`` or ``"background"``. stdout EOF is not
    an exit: a command can close or redirect stdout (``exec >build.log``, a
    daemon) and keep running, so we wait on ``proc.wait()`` and keep the
    reader pumping independently. With an observer the deadline is mutable:
    extending it sets ``handle.wake`` and this loop recomputes the remaining
    time instead of timing out.
    """
    exit_waiter = asyncio.ensure_future(proc.wait())
    try:
        if handle is None:
            done, _ = await asyncio.wait({exit_waiter}, timeout=timeout)
            return "exit" if exit_waiter in done else "timeout"
        while not exit_waiter.done():
            if getattr(handle, "background_requested", False):
                return "background"
            remaining = handle.remaining_seconds()
            if remaining <= 0:
                return "timeout"
            waiter = asyncio.ensure_future(handle.wake.wait())
            background = getattr(handle, "background_event", None)
            bg_waiter = (
                asyncio.ensure_future(background.wait())
                if background is not None
                else None
            )
            try:
                waiters = {exit_waiter, waiter}
                if bg_waiter is not None:
                    waiters.add(bg_waiter)
                done, _ = await asyncio.wait(
                    waiters,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                waiter.cancel()
                with suppress(asyncio.CancelledError):
                    await waiter
                if bg_waiter is not None:
                    bg_waiter.cancel()
                    with suppress(asyncio.CancelledError):
                        await bg_waiter
            if exit_waiter in done:
                return "exit"
            if bg_waiter is not None and bg_waiter in done:
                return "background"
            if waiter in done:
                handle.wake.clear()
        return "exit"
    finally:
        if not exit_waiter.done():
            exit_waiter.cancel()
            with suppress(asyncio.CancelledError):
                await exit_waiter


def _preflight(command: str) -> str | None:
    lowered = command.lower()
    for needle, flags, hint in _INTERACTIVE_SCAFFOLDS:
        if needle in lowered and not any(f in lowered for f in flags):
            return (
                f"Refusing to run an interactive scaffold ('{needle}') that would "
                f"hang waiting for input. Re-run non-interactively: {hint}."
            )
    return None


# Manifest files worth reading for declared dependency names. Parsing is
# deliberately shallow: we only need names to compare against, and a missed
# name only costs us a weaker typosquat check — it never blocks anything.
_REQUIREMENT_LINE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_PYPROJECT_DEP = re.compile(r"[\"']([A-Za-z0-9][A-Za-z0-9._-]*)")
_MAX_MANIFEST_BYTES = 200_000


def _declared_packages(workspace: str) -> frozenset[str]:
    """Dependency names declared by the workspace, best effort.

    Used to spot a package that is one edit away from something the project
    already depends on. Reading the real manifest beats any built-in list: the
    confusable that matters is the one *this* project would plausibly install.
    """

    names: set[str] = set()
    root = Path(workspace)

    for candidate in sorted(root.glob("requirements*.txt"))[:5]:
        text = _read_manifest(candidate)
        for line in text.splitlines():
            line = line.split("#", 1)[0]
            match = _REQUIREMENT_LINE.match(line)
            if match:
                names.add(match.group(1))

    text = _read_manifest(root / "package.json")
    if text:
        try:
            import json

            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            for key in ("dependencies", "devDependencies"):
                block = payload.get(key)
                if isinstance(block, dict):
                    names.update(str(name) for name in block)

    text = _read_manifest(root / "pyproject.toml")
    if text:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith(("dependencies", '"', "'", "[")) or "=" in stripped:
                match = _PYPROJECT_DEP.search(line)
                if match:
                    names.add(match.group(1))

    return frozenset(name for name in names if name)


def _read_manifest(path: Path) -> str:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_MANIFEST_BYTES:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "The bash command to run."},
            "timeout": {
                "type": "integer",
                "description": f"Timeout in seconds (default {_DEFAULT_TIMEOUT}).",
            },
            "run_in_background": {
                "type": "boolean",
                "description": (
                    "Start the command as a background shell and return its "
                    "shell_id immediately instead of waiting. Use bash_output to "
                    "read its output and bash_kill to stop it. Use it for dev "
                    "servers, watchers, and long builds."
                ),
            },
        },
        "required": ["command"],
    }
)
class BashTool(Tool):
    """Run a bash command in the sandboxed workspace and return its output."""

    def __init__(
        self,
        workspace: str,
        *,
        sandbox_enabled: bool | None = None,
        read_only_workspace: bool = False,
        process_observer: Any | None = None,
        background_shells: Any | None = None,
    ):
        """``read_only_workspace``: commands may read the workspace but never
        write it, and get no network. Only offer such a tool where
        ``fences_writes()`` holds. ``background_shells`` is the workspace's
        registry for ``run_in_background`` shells; looked up lazily when
        omitted."""
        self._workspace = str(workspace)
        self._sandbox_enabled = sandbox_enabled
        self._read_only_workspace = read_only_workspace
        self._process_observer = process_observer
        self._background_shells = background_shells
        self._declared_packages: frozenset[str] | None = None

    def _known_packages(self) -> frozenset[str]:
        """Declared dependency names, read once per tool instance."""

        if self._declared_packages is None:
            self._declared_packages = _declared_packages(self._workspace)
        return self._declared_packages

    @property
    def name(self) -> str:
        return "bash"

    @property
    def cancels_siblings_on_error(self) -> bool:
        # A shell batch usually encodes a dependency chain; a failed command
        # makes the rest of the batch pointless, and leaving the subprocesses
        # running wastes the user's machine.
        return True

    @property
    def description(self) -> str:
        if self._read_only_workspace:
            if not fences_writes():
                return (
                    "Run a bash command in a read-only workspace. This "
                    "platform has no sandbox that can fence writes, so "
                    "commands are refused and nothing runs; use read, grep "
                    "and glob to inspect files."
                )
            return (
                "Run a bash command to inspect the workspace. The workspace is "
                "read-only and there is no network: commands can read it, run "
                "tests and write to the temporary directory, but cannot change "
                "it. Large output is truncated with the full output saved to a "
                "file."
            )
        if self._sandbox_enabled is False:
            return (
                "Run a bash command with the command sandbox disabled by the "
                "current Full Access profile. Prefer non-interactive flags; "
                "large output is truncated with the full output saved to a file. "
                "Set run_in_background to start servers or watchers without "
                "waiting; read them with bash_output and stop them with "
                "bash_kill."
            )
        if not fences_writes():
            # Windows' Job Object backend isolates the process tree but does
            # not confine writes; saying otherwise invites the model to treat
            # the workspace as a boundary it can rely on.
            return (
                "Run a bash command in the workspace (command sandbox active, "
                "but this platform does NOT fence filesystem writes: a command "
                "can modify files outside the workspace). Prefer non-interactive "
                "flags; large output is truncated with the full output saved to "
                "a file. Set run_in_background to start servers or watchers "
                "without waiting; read them with bash_output and stop them with "
                "bash_kill. For two or more known commands in sequence, use "
                "run_steps instead of multiple bash calls."
            )
        return (
            "Run a bash command in the workspace (sandboxed: writes are fenced "
            "to the workspace). Prefer non-interactive flags; large output is "
            "truncated with the full output saved to a file. Set "
            "run_in_background to start servers or watchers without waiting; "
            "read them with bash_output and stop them with bash_kill. For two "
            "or more known commands in sequence, use run_steps instead of "
            "multiple bash calls."
        )

    async def _promote_to_background(
        self,
        *,
        command: str,
        proc: asyncio.subprocess.Process,
        wrapped: Any,
        reader: asyncio.Task[None],
        chunks: list[str],
        handle: Any,
    ) -> tuple[Any | None, str | None]:
        """Hand a live foreground process to the background registry.

        Ctrl+B calls this from the tool loop: the foreground reader is
        stopped, output consumed so far is written to the shell log, and the
        registry takes ownership of the still-running process. Returns
        ``(shell, None)`` on success or ``(None, error)`` after terminating
        the process when the hand-off fails.
        """

        reader.cancel()
        with suppress(asyncio.CancelledError):
            await reader
        shells = self._background_shells or get_background_shells(self._workspace)
        try:
            shell = await shells.adopt(
                command=command,
                process=proc,
                wrapped=wrapped,
                prefix="".join(chunks),
            )
        except (OSError, RuntimeError) as exc:
            await terminate_process_tree(proc)
            try:
                wrapped.cleanup()
            except Exception:  # noqa: BLE001 - best effort on the failure path
                pass
            if handle is not None:
                handle.finish(None, timed_out=True)
            return None, f"Error: could not move command to the background: {exc}"
        if handle is not None:
            handle.finish(None, timed_out=False)
        return shell, None

    async def _start_background(self, command: str, wrapped: Any) -> Any:
        """Hand ``wrapped`` to the workspace registry and return its shell id.

        The registry owns ``wrapped`` from here: it runs ``cleanup`` when the
        process exits, so the foreground ``finally`` must not see it.
        """
        if self._read_only_workspace:
            wrapped.cleanup()
            return "Error: a read-only workspace cannot run background shells."
        shells = self._background_shells or get_background_shells(self._workspace)
        try:
            shell = await shells.start(
                command=command,
                argv=list(wrapped.argv),
                cwd=self._workspace,
                # The registry keeps ``wrapped`` (and with it the Windows
                # egress proxy) alive until the background process exits.
                env=child_env(dict(wrapped.extra_env)),
                wrapped=wrapped,
            )
        except asyncio.CancelledError:
            wrapped.cleanup()
            raise
        except (OSError, RuntimeError) as exc:
            wrapped.cleanup()
            return f"Error: could not start background shell: {exc}"
        return ToolResult(
            f"Started background shell {shell.id} (pid {shell.process.pid}).\n"
            f"Log: {shell.log_path}\n"
            f'Read new output with bash_output(shell_id="{shell.id}"); '
            f'stop it with bash_kill(shell_id="{shell.id}").',
            metadata={"shell_id": shell.id, "pid": shell.process.pid},
        )

    async def execute(self, **kwargs: Any) -> Any:
        command = kwargs.get("command", "")
        timeout = int(kwargs.get("timeout") or _DEFAULT_TIMEOUT)
        if not command.strip():
            return "Error: empty command."

        refusal = _preflight(command)
        if refusal:
            return f"Error: {refusal}"

        # Destructive argv is always refused; under DEEPCODE_COMMAND_SCREEN=strict
        # so are remote scripts piped into an interpreter, installs from unknown
        # indexes and one-edit package names (see command_guard.screen_all).
        # ``workspace`` enables the working-directory shadow screen: a Python
        # started here imports same-named files from its cwd before the stdlib,
        # and that chain never leaves the workspace, so the write fence cannot
        # see it (see command_guard.screen_cwd_shadow).
        screened = screen_all(
            command,
            workspace=self._workspace,
            known_packages=self._known_packages(),
        )
        if screened:
            return (
                f"Error: command blocked by policy screen ({screened}). "
                "Do not retry the command unchanged. Use a narrower command or ask the user. "
                "If a DEEPCODE_* variable is named above, only the operator can set it in "
                "DeepCode's environment; adding it to the command has no effect."
            )

        try:
            wrapped = build_exec_command(
                command=command,
                workspace=self._workspace,
                enabled=self._sandbox_enabled,
                read_only=self._read_only_workspace,
                # Read-only also means no remote side effects. Otherwise leave
                # it to the sandbox default so DEEPCODE_SANDBOX_NO_NETWORK (and
                # the Windows egress proxy) actually applies to bash.
                allow_network=False if self._read_only_workspace else None,
            )
        except OSError as exc:  # no bash to run it in (Windows without Git)
            return f"Error: could not run command: {exc}"
        if kwargs.get("run_in_background"):
            return await self._start_background(command, wrapped)
        try:
            proc = await start_process_group(
                *wrapped.argv,
                cwd=self._workspace,
                # Never DeepCode's own model keys or PYTHONPATH; with
                # DEEPCODE_BASH_SCRUB_ENV=1 no credential-shaped variable
                # either (see env_sanitize.child_env). The sandbox's own
                # variables (the Windows egress proxy) merge last.
                env=child_env(
                    {
                        # A read-only run cannot write bytecode beside the source.
                        **(
                            {"PYTHONDONTWRITEBYTECODE": "1"}
                            if self._read_only_workspace
                            else {}
                        ),
                        **wrapped.extra_env,
                    }
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            handle = None
            if self._process_observer is not None:
                try:
                    handle = self._process_observer(proc.pid, command, float(timeout))
                except Exception:  # noqa: BLE001 - observation is best effort
                    handle = None
            chunks: list[str] = []
            reader = asyncio.create_task(_pump_stdout(proc, chunks, handle))
            timed_out = False
            try:
                outcome = await _wait_for_exit(proc, reader, handle, float(timeout))
                if outcome == "background":
                    shell, error = await self._promote_to_background(
                        command=command,
                        proc=proc,
                        wrapped=wrapped,
                        reader=reader,
                        chunks=chunks,
                        handle=handle,
                    )
                    # The registry owns ``wrapped`` from here; the outer
                    # ``finally`` must not clean it up a second time.
                    wrapped = None
                    if error is not None:
                        return error
                    assert shell is not None
                    return ToolResult(
                        f"Command running in background with ID {shell.id}.\n"
                        f"Log: {shell.log_path}\n"
                        f'Read new output with bash_output(shell_id="{shell.id}"); '
                        f'stop it with bash_kill(shell_id="{shell.id}").',
                        metadata={"shell_id": shell.id, "pid": shell.process.pid},
                    )
                timed_out = outcome == "timeout"
                if timed_out:
                    await terminate_process_tree(proc)
                try:
                    await asyncio.wait_for(asyncio.shield(reader), timeout=5)
                except asyncio.TimeoutError:
                    reader.cancel()
                    with suppress(asyncio.CancelledError):
                        await reader
                try:
                    rc = (
                        await asyncio.wait_for(proc.wait(), timeout=5)
                        if proc.returncode is None
                        else proc.returncode
                    )
                except asyncio.TimeoutError:
                    rc = None
            except asyncio.CancelledError:
                reader.cancel()
                await terminate_process_tree(proc)
                if handle is not None:
                    handle.finish(None, timed_out=True)
                raise
            if timed_out:
                if rc is None:
                    # terminate_process_tree may have missed a straggler;
                    # make sure nothing outlives the tool call.
                    await terminate_process_tree(proc)
                if handle is not None:
                    handle.finish(None, timed_out=True)
                return f"Error: command timed out after {timeout}s: {command}"
            if rc is None:
                # Explicit rc-None handling instead of an assert: the
                # process may have outlived its stdout pipe or refused to
                # reap. Terminate the whole tree and report an error.
                await terminate_process_tree(proc)
                if handle is not None:
                    handle.finish(None, timed_out=True)
                return ToolResult(
                    "Error: command exited without a status; process tree "
                    f"terminated: {command}",
                    is_error=True,
                    metadata={"exit_code": None},
                )
            if handle is not None:
                handle.finish(int(rc), timed_out=False)
            out = "".join(chunks).encode("utf-8", errors="replace")
        except OSError as exc:
            return f"Error: could not run command: {exc}"
        finally:
            if wrapped is not None:
                wrapped.cleanup()

        text = out.decode("utf-8", errors="replace")
        header = f"[exit {rc}]" if rc else ""
        # Advisory only: never changes the exit code and never blocks the call.
        hint = python_isolation_hint(command, self._workspace)
        if hint:
            text = f"{hint}\n\n{text}"
        if len(text) <= _MAX_OUTPUT_CHARS:
            content = f"{header}\n{text}".strip() if header else text
            return ToolResult(
                content,
                is_error=rc != 0,
                metadata={"exit_code": rc},
            )

        # Spill full output to a file; return a bounded preview + the path.
        fd, path = tempfile.mkstemp(prefix="deepcode-bash-", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        preview = head_tail_preview(text, _MAX_OUTPUT_CHARS)
        content = (
            f"{header}\n...output truncated ({len(text)} chars). "
            f"Full output saved to: {path}\n\n{preview}"
        ).strip()
        return ToolResult(
            content,
            is_error=rc != 0,
            metadata={"exit_code": rc},
        )
