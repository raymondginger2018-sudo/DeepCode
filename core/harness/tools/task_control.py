"""Deprecated task-vocabulary aliases for background shells.

``bash_output`` and ``bash_kill`` are the primary interfaces. These tools
accept the old task-oriented names (and the deprecated ``shell_id`` field) so
existing sessions and callers keep working, but they are hidden from
model-facing schemas and remain callable only by exact name.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from core.agent_runtime.tools.base import Tool, ToolResult, tool_parameters
from core.harness.tools.background import BackgroundShells

_MAX_TIMEOUT_MS = 600_000
_DEFAULT_TIMEOUT_MS = 30_000


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "The background shell task id.",
            },
            "shell_id": {
                "type": "string",
                "description": "Deprecated alias for task_id.",
            },
            "block": {
                "type": "boolean",
                "description": (
                    "Wait for completion (default true). False returns the "
                    "current status immediately."
                ),
            },
            "timeout": {
                "type": "integer",
                "description": (
                    f"Max wait in milliseconds (default {_DEFAULT_TIMEOUT_MS}, "
                    f"max {_MAX_TIMEOUT_MS})."
                ),
            },
        },
        "required": [],
    }
)
class TaskOutputTool(Tool):
    """Read the output of a background shell task."""

    def __init__(self, shells: BackgroundShells) -> None:
        self._shells = shells

    @property
    def name(self) -> str:
        return "task_output"

    @property
    def hidden(self) -> bool:
        return True

    @property
    def description(self) -> str:
        return (
            "Read the output of a background shell task by id. Use after a "
            "bash command started in the background (or was promoted with "
            "Ctrl+B); by default it waits for the task to finish (up to the "
            "timeout), then returns status, exit code and captured output. "
            "For spawned sub-agents use wait_agent instead."
        )

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> ToolResult:
        task_id = str(kwargs.get("task_id") or kwargs.get("shell_id") or "").strip()
        if not task_id:
            return ToolResult("Error: task_id is required.", is_error=True)
        shell = self._shells.get(task_id)
        if shell is None:
            return ToolResult(
                f"No task found with ID: {task_id}",
                is_error=True,
            )
        block = kwargs.get("block", True)
        block = block if isinstance(block, bool) else True
        try:
            timeout_ms = int(kwargs.get("timeout") or _DEFAULT_TIMEOUT_MS)
        except (TypeError, ValueError):
            timeout_ms = _DEFAULT_TIMEOUT_MS
        timeout_ms = max(0, min(timeout_ms, _MAX_TIMEOUT_MS))

        chunks: list[str] = []
        timed_out = False
        if block and shell.running:
            deadline = time.monotonic() + timeout_ms / 1000
            while shell.running:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                # read_output blocks up to wait_seconds, returning as soon as
                # output arrives or the shell exits; no second sleep loop.
                text, _filtered = await self._shells.read_output(
                    shell, wait_seconds=max(0.0, remaining)
                )
                if text:
                    chunks.append(text)
            timed_out = shell.running
        text, _filtered = await self._shells.read_output(shell)
        if text:
            chunks.append(text)

        status = "running" if shell.running else f"exited (code {shell.exit_code})"
        payload = {
            "task_id": task_id,
            "status": status,
            "retrieval_status": "timeout" if timed_out else "success",
            "exit_code": shell.exit_code,
            "output": "".join(chunks),
        }
        return ToolResult(
            json.dumps(payload, ensure_ascii=False),
            metadata=payload,
        )


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "The background shell task id.",
            },
            "shell_id": {
                "type": "string",
                "description": "Deprecated alias for task_id.",
            },
        },
        "required": [],
    }
)
class TaskStopTool(Tool):
    """Stop a running background shell task."""

    def __init__(self, shells: BackgroundShells) -> None:
        self._shells = shells

    @property
    def name(self) -> str:
        return "task_stop"

    @property
    def hidden(self) -> bool:
        return True

    @property
    def description(self) -> str:
        return (
            "Stop a running background shell task by id (task_id; shell_id is "
            "accepted as a deprecated alias). Use when a background command is "
            "hung, no longer needed, or must release its resources; returns the "
            "final status. This stops shell tasks only — sub-agents use "
            "interrupt_agent."
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        task_id = str(kwargs.get("task_id") or kwargs.get("shell_id") or "").strip()
        if not task_id:
            return ToolResult("Error: task_id is required.", is_error=True)
        shell = self._shells.get(task_id)
        if shell is None:
            return ToolResult(
                f"No task found with ID: {task_id}",
                is_error=True,
            )
        await self._shells.kill(shell)
        return ToolResult(
            f"Stopped task {task_id}.",
            metadata={"task_id": task_id, "exit_code": shell.exit_code},
        )


__all__ = ["TaskOutputTool", "TaskStopTool"]
