"""Context guards: truncation attribution and anti-stall turn detection.

Borrowed from Mantis ``truncation.py`` and ``graph_loader.py``:

* every harness-imposed cut says so, names the budget, and tells the model how
  to recover, so "end of output" is never mistaken for "end of file";
* an agent that ends a turn without tool calls (or writes tool syntax as text)
  gets one bounded re-arm;
* repeated identical file reads trigger a different-tool hint.
"""

from __future__ import annotations

import re

TRUNCATION_MARKER_PREFIX = "[DEEPCODE TRUNCATION:"
DEFAULT_ADVICE = (
    "re-read with a narrower line range, a search (grep/glob), or a narrower command"
)

PSEUDO_TOOL_CALL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bcall:[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+\s*\{"),
    re.compile(r"<\s*tool_call\b", re.IGNORECASE),
    re.compile(r"<\s*function\s*=", re.IGNORECASE),
    re.compile(r"<\s*minimax:tool_call\b", re.IGNORECASE),
    re.compile(r"```\s*tool_call\b", re.IGNORECASE),
)

ABORT_GUARD_MIN_TOOL_CALLS = 8
ABORT_GUARD_MAX_REARMS = 2
ABORT_GUARD_PROMPT = (
    "Your previous reply ended the run without doing the work. "
    "Tool calls must go through the function-calling interface -- writing one "
    "out as text, like 'call:api:read_file{...}', does nothing. "
    "Continue the task with real tool calls."
)

READ_FILE_REPEAT_THRESHOLD = 3


def truncate_with_attribution(
    text: str,
    limit: int,
    *,
    what: str = "tool output",
    advice: str | None = None,
) -> str:
    """Cut ``text`` to ``limit`` chars and append a self-describing marker."""

    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    advice_text = advice or "narrow the range or search"
    marker = (
        f"\n{TRUNCATION_MARKER_PREFIX} {what} cut by the harness, "
        f"not the target's. Recovery: {advice_text}]"
    )
    if len(marker) >= limit:
        return marker[:limit]
    return text[: limit - len(marker)] + marker


def bound_fenced_text(
    body: str,
    limit: int,
    *,
    fence_start: str,
    fence_end: str,
    what: str = "tool output",
    advice: str | None = None,
) -> str:
    """Bound a fenced block while keeping the closer inside the budget.

    The steering marker stays after the closing fence so it is not mistaken
    for target content.
    """

    if limit <= 0:
        return ""
    full = f"{fence_start}\n{body}\n{fence_end}"
    if len(full) <= limit:
        return full
    trailer = (
        f"{TRUNCATION_MARKER_PREFIX} {what} cut by the harness. "
        f"This cut is the harness's, not the target's. "
        f"Recovery: {advice or DEFAULT_ADVICE}]"
    )
    # Reserve the closing fence and a short trailer outside the fence first.
    short_trailer = f"\n{TRUNCATION_MARKER_PREFIX} {what} cut by the harness. This cut is the harness's, not the target's.]"
    fixed = len(fence_start) + len(fence_end) + len(short_trailer) + 3
    body_limit = max(0, limit - fixed)
    if body_limit <= 0:
        return (f"{fence_start}{fence_end}\n{trailer}")[:limit]
    return (
        f"{fence_start}\n{body[:body_limit]}\n{fence_end}{short_trailer}"
    )[:limit]


def is_truncated(text: str) -> bool:
    return TRUNCATION_MARKER_PREFIX in (text or "")


def detect_pseudo_tool_call(text: str) -> bool:
    """True when a reply encodes a tool call as prose instead of calling it."""

    if not text:
        return False
    return any(pattern.search(text) for pattern in PSEUDO_TOOL_CALL_PATTERNS)


def should_rearm(
    tool_calls: int,
    reply_text: str,
    rearms_used: int,
    *,
    min_tool_calls: int = ABORT_GUARD_MIN_TOOL_CALLS,
    max_rearms: int = ABORT_GUARD_MAX_REARMS,
) -> bool:
    """Decide whether to re-arm a turn that stopped without work."""

    if rearms_used >= max_rearms:
        return False
    if detect_pseudo_tool_call(reply_text):
        return True
    return tool_calls < min_tool_calls


def repeat_read_hint(
    count: int,
    path: str,
    *,
    threshold: int = READ_FILE_REPEAT_THRESHOLD,
) -> str | None:
    """Return a different-tool hint when the same file was read too often."""

    if count < threshold:
        return None
    return (
        f"You have read {path} {count} times. Use find_symbol, "
        "get_function_boundary, or a narrower line range instead of re-reading."
    )
