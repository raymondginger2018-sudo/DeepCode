"""Shared runner value types and the PreCompact checkpoint builder.

Extracted from :mod:`core.agent_runtime.runner` (2026-09-06) to shrink the
agent-loop module.  ``runner.py`` re-exports these names, so existing
importers (``AgentRunner``, ``AgentRunResult``, ``AgentRunSpec``,
``_build_precompact_checkpoint``) are unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

UNSET = object()

# PreCompact checkpoint re-injection (bounded, provider-safe). A PreCompact
# hook may attach ``additional_contexts`` that must survive a successful
# compaction so the post-compaction model can restore working context. The
# re-injection is a plain ``role: user`` message (provider-agnostic) carrying a
# clearly delimited prefix, with hard limits per context and in total — a
# runaway hook can never blow the post-compaction window back open.
_PRECOMPACT_CHECKPOINT_PREFIX = "[PreCompact checkpoint]"
_PRECOMPACT_CONTEXT_LIMIT = 2000  # chars per additional context
_PRECOMPACT_TOTAL_LIMIT = 8000  # chars for the whole checkpoint block


def _build_precompact_checkpoint(
    contexts: list[str],
    *,
    total_limit: int = _PRECOMPACT_TOTAL_LIMIT,
) -> str | None:
    """Bounded, delimited representation of PreCompact hook context.

    Each context is stripped, truncated to ``_PRECOMPACT_CONTEXT_LIMIT`` chars
    and the combined block capped at ``_PRECOMPACT_TOTAL_LIMIT``. Returns
    ``None`` when nothing survives (empty input or all contexts blank).
    """
    prefix = _PRECOMPACT_CHECKPOINT_PREFIX + "\n"
    total_limit = min(max(total_limit, 0), _PRECOMPACT_TOTAL_LIMIT)
    content_limit = total_limit - len(prefix)
    if not contexts or content_limit <= 0:
        return None
    parts: list[str] = []
    used = 0
    for ctx in contexts:
        text = (ctx or "").strip()
        if not text:
            continue
        text = text[:_PRECOMPACT_CONTEXT_LIMIT]
        room = content_limit - used
        if room <= 0:
            break
        parts.append(text[:room])
        used += min(len(text), room) + 1  # +1 for the newline separator
    if not parts:
        return None
    return prefix + "\n".join(parts)


@dataclass(slots=True)
class _SamplingLimit:
    """Optional caller-selected sampling limit.

    Normal agent turns are unbounded and stop on model completion,
    cancellation, or runtime failure. Tests and explicit CLI overrides may
    still set a positive limit without spreading ``None`` checks throughout
    the execution loop.
    """

    maximum: int | None
    remaining: int | None = field(init=False)

    def __post_init__(self) -> None:
        if self.maximum is not None and self.maximum < 1:
            raise ValueError("max_iterations must be positive when provided")
        self.remaining = self.maximum

    @property
    def exhausted(self) -> bool:
        return self.remaining == 0

    def consume(self) -> None:
        if self.remaining is not None:
            self.remaining -= 1

    def reset(self) -> None:
        self.remaining = self.maximum


@dataclass(slots=True)
class AgentRunResult:
    """Outcome of a shared agent execution."""

    final_content: str | None
    messages: list[dict[str, Any]]
    tools_used: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    stop_reason: str = "completed"
    error: str | None = None
    tool_events: list[dict[str, str]] = field(default_factory=list)
    had_injections: bool = False
    # R4 (bench_protocol.classify_failure): transient | refusal | fatal.
    # Empty unless the run ended on a model error.
    failure_class: str = ""
    # R2 failure_router: next-step route for that error (re_read_context /
    # new_strategy / reanalyze_root_cause / retry_same / stop); empty otherwise.
    failure_route: str = ""
