"""Shared constants/types for control and its split modules."""

from __future__ import annotations

from __future__ import annotations
import asyncio
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from loguru import logger
from core.agent_runtime.injections import SubagentMessage, TurnInputSink
from core.harness.agents.journal import AgentJournal
from core.harness.permissions import PermissionMode


NATIVE_BACKEND = "native"
_IDLE = "idle"
_RUNNING = "running"


DEFAULT_NATIVE_MAX_ITERATIONS = 50


@dataclass
class SubAgent:
    id: str
    task: str
    isolate: bool = True
    backend: str = NATIVE_BACKEND
    # Optional per-child composition (native backend only): an extra
    # system-prompt section, a narrowing tool allowlist, and an object-rooted
    # JSON Schema the child must satisfy through the forced capture tool.
    persona: str | None = None
    tool_names: tuple[str, ...] | None = None
    disallowed_tools: tuple[str, ...] = ()
    model: str | None = None
    reasoning_effort: str | None = None
    # Subagent frontmatter ``autoCompactWindow`` (2.1.353): overrides the
    # inherited auto-compact window for this child.
    auto_compact_window: int | str | None = None
    # Grok Build ``completionRequirement``: the sub-agent must call this tool
    # before its turn can end; the runner enforces it with bounded reminders.
    completion_requirement: Any | None = None
    max_iterations: int | None = None
    permission_mode: str | None = None
    output_schema: dict | None = field(default=None, repr=False)
    role: str = ""
    # Role-defined required skills / MCP servers (validated at spawn).
    skills: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    required_mcp_servers: tuple[str, ...] = ()
    # When False, isolated work is committed to the worker's branch and left
    # unmerged for the parent to review/merge manually.
    auto_merge: bool = True
    base_dirty_at_spawn: bool = False
    last_active_at: float = field(default_factory=time.monotonic)
    # Native children reuse one AgentSession across turns (hooks fire once per
    # child, not per turn); closed on interruption/failure/teardown.
    session: Any = field(default=None, repr=False)
    status: str = _RUNNING
    result: str = ""
    seed_history: list = field(default_factory=list, repr=False)
    inbox: list[tuple[str, str]] = field(
        default_factory=list,
        repr=False,
    )  # (message id, parent payload)
    inbox_sequence: int = 0
    dedup_key: str = ""  # stable key so a re-worded re-spawn is caught
    handle: asyncio.Task | None = field(default=None, repr=False)
    # Conversational state (native backend): the current turn's inner task —
    # the soft-interrupt target — and the queue an idle child parks on until
    # the parent sends a follow-up.
    turn_task: asyncio.Task | None = field(default=None, repr=False)
    wake: asyncio.Queue = field(default_factory=asyncio.Queue, repr=False)
    completed_turns: int = 0
    # Set whenever the child settles (a turn finished, it parked idle, or it
    # reached a terminal state); cleared when a new turn starts. The waiting
    # primitive for "this child has something new" now that a conversational
    # child's task handle outlives every individual turn.
    settled: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    @property
    def running(self) -> bool:
        return self.status == _RUNNING

    @property
    def idle(self) -> bool:
        return self.status == _IDLE

