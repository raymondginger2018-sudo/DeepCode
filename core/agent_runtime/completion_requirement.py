"""Completion-requirement contract for agent runs (from xai-org/grok-build).

An agent definition can declare that a tool MUST be called before its turn
may end (Grok Build's ``completionRequirement`` frontmatter): e.g. a worker
agent that has to signal ``complete_task``. Prompt text alone is unreliable,
so the runner enforces it at the turn-end seam: if the tool was not called
during the run, the requirement injects its reminder as a user message and
keeps the turn going, backing off exponentially between attempts
(``baseDelayMs * 2**attempt``, capped at ``maxDelayMs``). After
``maxRetries`` reminders it gives up loudly instead of trapping the run.

Pure data + arithmetic; the runner owns the loop and the clock.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

DEFAULT_MAX_RETRIES = 5
DEFAULT_BASE_DELAY_MS = 5_000
DEFAULT_MAX_DELAY_MS = 60_000


@dataclass(frozen=True)
class CompletionRecovery:
    """Backoff between reminders when the required tool is still missing."""

    max_retries: int = DEFAULT_MAX_RETRIES
    base_delay_ms: int = DEFAULT_BASE_DELAY_MS
    max_delay_ms: int = DEFAULT_MAX_DELAY_MS

    def delay_seconds(self, attempt: int) -> float:
        """Delay before reminder number ``attempt`` (0-based)."""
        if self.base_delay_ms <= 0:
            return 0.0
        exponent = max(0, int(attempt))
        delay_ms = min(self.base_delay_ms * (2**exponent), self.max_delay_ms)
        return max(0.0, delay_ms / 1000.0)


@dataclass(frozen=True)
class CompletionRequirement:
    """A tool that must be called before the run is allowed to finish."""

    tool: str
    reminder: str = ""
    recovery: CompletionRecovery = field(default_factory=CompletionRecovery)

    def satisfied(self, used_tool_names: Iterable[str]) -> bool:
        """Whether ``tool`` was called during the run."""
        return self.tool in {str(name) for name in used_tool_names}

    def reminder_text(self) -> str:
        if self.reminder.strip():
            return self.reminder.strip()
        return (
            f"You stopped without calling `{self.tool}`. "
            f"Call `{self.tool}` before ending the turn."
        )


def _positive_int(value: Any, name: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"completionRequirement.{name} must be an integer")
    number = int(value)
    if number != value or (number < 0 if allow_zero else number <= 0):
        minimum = "0" if allow_zero else "1"
        raise ValueError(f"completionRequirement.{name} must be >= {minimum}")
    return number


def parse_completion_requirement(raw: Any) -> CompletionRequirement | None:
    """Parse a definition's ``completionRequirement`` block.

    Accepts camelCase (Grok Build's frontmatter dialect) and snake_case keys.
    Returns ``None`` for ``None``/an empty mapping; raises ``ValueError`` or
    ``TypeError`` for a malformed block so a typo fails at definition load,
    not silently.
    """
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise TypeError("'completionRequirement' must be a mapping")
    if not raw:
        return None
    tool = raw.get("tool")
    if not isinstance(tool, str) or not tool.strip():
        raise ValueError("completionRequirement.tool is required and must be a string")
    reminder = raw.get("reminder", "")
    if reminder is None:
        reminder = ""
    if not isinstance(reminder, str):
        raise TypeError("completionRequirement.reminder must be a string")
    recovery_raw = raw.get("recovery") or {}
    if not isinstance(recovery_raw, Mapping):
        raise TypeError("completionRequirement.recovery must be a mapping")
    recovery = CompletionRecovery(
        max_retries=_positive_int(
            recovery_raw.get(
                "maxRetries", recovery_raw.get("max_retries", DEFAULT_MAX_RETRIES)
            ),
            "recovery.maxRetries",
            allow_zero=True,
        ),
        base_delay_ms=_positive_int(
            recovery_raw.get(
                "baseDelayMs", recovery_raw.get("base_delay_ms", DEFAULT_BASE_DELAY_MS)
            ),
            "recovery.baseDelayMs",
            allow_zero=True,
        ),
        max_delay_ms=_positive_int(
            recovery_raw.get(
                "maxDelayMs", recovery_raw.get("max_delay_ms", DEFAULT_MAX_DELAY_MS)
            ),
            "recovery.maxDelayMs",
            allow_zero=True,
        ),
    )
    return CompletionRequirement(
        tool=tool.strip(), reminder=reminder, recovery=recovery
    )


__all__ = [
    "DEFAULT_BASE_DELAY_MS",
    "DEFAULT_MAX_DELAY_MS",
    "DEFAULT_MAX_RETRIES",
    "CompletionRecovery",
    "CompletionRequirement",
    "parse_completion_requirement",
]
