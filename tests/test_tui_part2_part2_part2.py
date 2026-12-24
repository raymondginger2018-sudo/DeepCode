"""Offline tests for the interactive TUI (piped mode, scripted provider).

The TUI's InputReader falls back to plain stdin when not a TTY, so the whole
REPL is drivable by monkeypatched stdin — no pty needed. The provider is
scripted (no network); session persistence goes to a tmp store via
DEEPCODE_SESSIONS_DIR.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import re
import sys
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, ClassVar
import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text
import cli.tui.app as tui_app
from cli.execution_options import parse_context_window
from cli.transcript import TranscriptMode
from cli.tui import animation, theme
from cli.tui import text as text_fitting
from cli.tui.input import InputInterrupted, InputReader, expand_file_refs
from cli.tui.renderer import EventRenderer
from cli.tui.text import short_path
from core import agent_setup
from core.events import (
    AgentMessage,
    AgentMessageCompleted,
    AgentMessageDelta,
    AgentReasoningCompleted,
    AgentReasoningDelta,
    AgentReasoningStarted,
    Event,
    ModelUsageRecorded,
    PlanStep,
    PlanStepStatus,
    PlanUpdated,
    TaskComplete,
    ToolActivity,
    ToolActivityKind,
    ToolCompleted,
    ToolStarted,
    TurnStarted,
)
from core.providers.base import LLMResponse, ToolCallRequest
from core.reasoning import ReasoningAvailability, ReasoningChannel


def test_status_footer_shows_model_effort_access_context_and_hints():
    from types import SimpleNamespace

    from core.domain.execution_security import ExecutionAccessPreset

    app = object.__new__(tui_app.TuiApp)
    app.console = Console(file=io.StringIO(), color_system=None, width=200)
    app.renderer = EventRenderer(app.console)
    app.renderer.last_input_tokens = 12400
    app.model = "gpt-x"
    app._requested_reasoning_effort = "high"
    app._pending_access = None
    app._requested_context_window = 128000
    app.thread_client = SimpleNamespace(
        access_preset_override=ExecutionAccessPreset.READ_ONLY
    )

    text = "".join(fragment for _style, fragment in app._status_fragments())

    # The renderer's line plus a second toolbar line of Session facts.
    assert "Transcript:" in text and "\n" in text
    for expected in (
        "gpt-x",
        "effort High",
        "plan",
        "12.4k/128k",
        "Enter send",
        "@ files",
    ):
        assert expected in text


def test_status_footer_drops_hints_before_state_on_a_narrow_terminal():
    from types import SimpleNamespace

    from core.domain.execution_security import ExecutionAccessPreset

    app = object.__new__(tui_app.TuiApp)
    app.console = Console(file=io.StringIO(), color_system=None, width=60)
    app.renderer = EventRenderer(app.console)
    app.model = "gpt-x"
    app._requested_reasoning_effort = "high"
    app._pending_access = None
    app._requested_context_window = 128000
    app.thread_client = SimpleNamespace(
        access_preset_override=ExecutionAccessPreset.READ_ONLY
    )

    footer = "".join(fragment for _style, fragment in app._footer_fragments())

    assert "gpt-x" in footer and "plan" in footer
    # Hints go from the right until the line fits; state survives.
    assert "Ctrl+O detail" not in footer
    assert cell_len(footer.strip()) <= 60


def test_shift_tab_cycle_never_escalates_to_full_access():
    from core.domain.execution_security import ExecutionAccessPreset

    assert tui_app._next_access_preset(None) is ExecutionAccessPreset.READ_ONLY
    assert (
        tui_app._next_access_preset(ExecutionAccessPreset.ASK)
        is ExecutionAccessPreset.READ_ONLY
    )
    assert (
        tui_app._next_access_preset(ExecutionAccessPreset.READ_ONLY)
        is ExecutionAccessPreset.ASK
    )
    assert (
        tui_app._next_access_preset(ExecutionAccessPreset.FULL_ACCESS)
        is ExecutionAccessPreset.ASK
    )


def test_cycle_access_commits_without_a_running_loop():
    from types import SimpleNamespace

    from core.domain.execution_security import ExecutionAccessPreset

    calls = []
    refreshes = []
    app = object.__new__(tui_app.TuiApp)
    app._pending_access = None
    app.thread_client = SimpleNamespace(
        access_preset_override=ExecutionAccessPreset.ASK,
        set_access_preset=calls.append,
    )
    app.reader = SimpleNamespace(refresh=lambda: refreshes.append(1))

    app.cycle_access()

    assert calls == [ExecutionAccessPreset.READ_ONLY]
    assert app._pending_access is None
    assert refreshes == [1]


def test_commit_access_serializes_and_refreshes_the_prompt():
    from types import SimpleNamespace

    from core.domain.execution_security import ExecutionAccessPreset

    calls = []
    refreshes = []
    app = object.__new__(tui_app.TuiApp)
    app._access_lock = None
    app._pending_access = ExecutionAccessPreset.READ_ONLY
    app.thread_client = SimpleNamespace(set_access_preset=calls.append)
    app.reader = SimpleNamespace(refresh=lambda: refreshes.append(1))

    asyncio.run(app._commit_access(ExecutionAccessPreset.READ_ONLY))

    assert calls == [ExecutionAccessPreset.READ_ONLY]
    assert app._pending_access is None
    assert refreshes == [1]
