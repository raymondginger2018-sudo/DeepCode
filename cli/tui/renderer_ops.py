"""Event renderer — turns the SQ/EQ stream into terminal output.

Strictly a *consumer* of :data:`core.events.protocol.EventMsg` (§3
event-sourcing first: the UI never reaches into the kernel). One renderer
instance lives for the whole REPL; its only state is what streaming
reconciliation needs.

Rendering model (Claude Code semantics, dsh grammar):

- ``agent_message_delta`` — each completed line is rendered as Markdown at
  its newline (a code block line by line, a table once its last row is in;
  see :mod:`cli.tui.markdown_stream`). The unfinished line is previewed
  above the status line until then.
- ``tool_started`` — a bullet card ``● Label subject``.
- ``tool_completed`` — an elbow line under the card: ``⎿ ✓`` / ``⎿ ✗``.
- ``plan_updated`` — the plan tool's checklist, one line per step.
- ``agent_message`` — the authoritative final text. If its content already
  streamed as deltas it is not reprinted; otherwise (streaming off, or a
  provider that doesn't stream) it renders as markdown.
- ``task_complete`` / ``error`` — meta lines, plus the turn's own footer
  (wall time and token usage, dsh's settled-turn metrics).

Two dsh rules shape what a line says. **A row is one line**: the collapsed
form never wraps, so every field is cut to a cell budget and the end that
carries the meaning is the end that survives. **The failure is the
summary**: a settled error shows its first error line, not a generic mark.
"""

from __future__ import annotations

from .renderer_common import (
    _ELBOW_MIN_CELLS,
    _STOP_REASON_TEXT,
    _elapsed_label,
)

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


class EventRendererOps:
    def _on_plan_updated(self, msg) -> None:
        """The plan tool's checklist — dsh's todo row, one line per step.

        Without this the plan tool was invisible in the TUI: the model kept
        a checklist the user could not see.
        """
        steps = tuple(getattr(msg, "plan", ()) or ())
        signature = tuple(
            (str(step.step), getattr(step.status, "value", str(step.status)))
            for step in steps
        )
        # The plan tool's own call is settled by this card, whether or not
        # the checklist itself changed.
        for call in self._tool_calls.values():
            if call.kind == "plan":
                call.superseded = True
        if signature == self._plan_signature:
            return
        self._plan_signature = signature
        if not signature or self.transcript_mode is TranscriptMode.SUMMARY:
            return
        self._begin_block()
        done = sum(1 for _step, status in signature if status == "completed")
        self.console.print(
            f"[{theme.TOOL_RUNNING_STYLE}]{theme.TOOL_BULLET}[/] "
            f"[bold]{theme.PLAN_LABEL}[/] "
            f"[{theme.META_STYLE}]{done}/{len(signature)}[/]",
            highlight=False,
        )
        indent = " " * (cell_len(theme.TOOL_RESULT_ELBOW) + 1)
        budget = max(_ELBOW_MIN_CELLS, self.console.width - cell_len(indent) - 3)
        for index, (step, status) in enumerate(signature):
            if status == "completed":
                glyph, style = theme.PLAN_STEP_DONE, theme.META_STYLE
            elif status == "in_progress":
                glyph, style = theme.PLAN_STEP_ACTIVE, theme.PLAN_ACTIVE_STYLE
            else:
                glyph, style = theme.PLAN_STEP_PENDING, theme.META_STYLE
            lead = f"{theme.TOOL_RESULT_ELBOW} " if index == 0 else indent
            self.console.print(
                f"{lead}[{style}]{glyph} {escape(fit_head(step, budget))}[/]",
                highlight=False,
            )
        self._gap_pending = True


    def _on_error(self, msg) -> None:
        self._close_line()
        # Providers surface one failure through several events (assistant
        # message, error, task_complete). If this exact text is already on
        # screen as the turn's message, repeating it is noise — the
        # "turn ended: error" meta line still closes the story.
        text = (msg.message or "").strip()
        if text and text in {self._final_text_shown.strip(), self._streamed.strip()}:
            return
        # The message is content: an error containing "[/]" used to CRASH
        # the markup parser here.
        if msg.warning:
            self.console.print(f"[{theme.WARNING}]warning:[/] {escape(msg.message)}")
            return
        self.console.print(f"[{theme.ERROR_STYLE}]error:[/] {escape(msg.message)}")


    def _turn_footer(self) -> str:
        """dsh's settled-turn metrics, from events the kernel already emits.

        Wall time and provider token counts only — no throughput: the turn's
        clock includes tool execution, so tokens-per-second computed over it
        would be a made-up number wearing a real one's clothes.
        """
        parts: list[str] = []
        if self._stats.started_at:
            parts.append(_elapsed_label(max(0.0, monotonic() - self._stats.started_at)))
        if self._stats.input_tokens:
            parts.append(f"{_compact_count(self._stats.input_tokens)} in")
        if self._stats.output_tokens:
            parts.append(f"{_compact_count(self._stats.output_tokens)} out")
        # Time alone is what any stopwatch shows; the footer earns its line
        # once the provider actually reported usage.
        return " · ".join(parts) if self._stats.usage else ""


    def _on_task_complete(self, msg) -> None:
        self._close_line()
        if msg.stop_reason != "completed":
            reason = _STOP_REASON_TEXT.get(str(msg.stop_reason), str(msg.stop_reason))
            self.console.print(f"[{theme.META_STYLE}]· Turn ended: {escape(reason)}[/]")
        if self.transcript_mode is not TranscriptMode.SUMMARY:
            footer = self._turn_footer()
            if footer:
                self.console.print(
                    f"[{theme.META_STYLE}]· {footer}[/]", highlight=False
                )
        self._streamed = ""
        self._active_reasoning_id = None
        self._tool_calls.clear()
        self._turn_active = False
        self._streaming_message = False
        self._segment_mode = None
        self._completed_message_mode = None
        self._approvals.clear()
