"""Shared constants/types for renderer and its split modules."""

from __future__ import annotations

from __future__ import annotations
import re
from dataclasses import dataclass, field
from time import monotonic
from rich.cells import cell_len
from rich.console import Console
from rich.markup import escape
from rich.text import Text
from cli.transcript import TranscriptMode
from cli.tui import animation, theme
from cli.tui.markdown_stream import MarkdownStream
from cli.tui.text import compact_count as _compact_count
from cli.tui.text import (
    effort_label,
    fit_head,
    fit_tail,
    terminal_text,
    workspace_path,
    wrap_text,
)
from core.events.protocol import RESULT_ELISION, Event
from core.reasoning import ReasoningAvailability, ReasoningChannel


_ELBOW_MIN_CELLS = 24


_STOP_REASON_TEXT = {
    "token_budget": "the Goal's budget (tokens or time) is used up",
    "no_progress": "the agent's recent tool calls kept bringing nothing new",
}


def _elapsed_label(seconds: float) -> str:
    """``1.4s`` · ``18s`` · ``2m 05s`` — one wall-clock reading."""
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{round(seconds)}s"
    minutes, remainder = divmod(round(seconds), 60)
    return f"{minutes}m {remainder:02d}s"
