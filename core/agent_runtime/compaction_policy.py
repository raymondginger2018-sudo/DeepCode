"""When to rewrite the context: a boundary clock instead of a pressure gauge.

Today the only clock is pressure. ``runner._maybe_compact`` fires when the
estimated prompt crosses ``COMPACT_TRIGGER_FRACTION`` (0.85) of the budget, which
has one structural flaw: *the moment the window is nearly full is the worst
moment to summarise*. The writable history is at its largest (so the rewrite is
at its most expensive), and the compaction lands mid-subtask, so the summary has
to describe work that is still in flight — exactly the situation where a handoff
summary loses the thread.

SoL-Pi's Online Context Compact replaces the gauge with a clock: compact when a
**subtask boundary** closes, which is when the history contains a coherent,
completed unit of work that summarises cleanly. This module supplies the two
pieces that make that change safe to make:

``Subtask boundary``
    A typed signal (:class:`BoundarySignal`) derived from the agent's *own*
    declared structure — its ``update_plan`` plan — not from a heuristic guess
    about prose. A plan update that closes or advances a step is the agent
    saying "a unit of work just finished". The signal is statelessly derived
    and only counts as *fresh* for a couple of messages, which is what makes it
    a clock rather than a permanent licence to compact.

``Economic repayment``
    A boundary is a *permission*, never an obligation. Rewriting the history
    costs a summarisation round trip and invalidates the provider's prefix
    cache, so an early compaction must reclaim enough tokens, for enough
    remaining turns, to repay that cost. :class:`CompactionClock` refuses the
    rewrite unless the arithmetic works out.

The three assumptions in that arithmetic — ``remaining_turns``,
``cache_penalty_fraction`` and ``safety_margin`` — are explicit constructor
arguments with conservative defaults, not constants buried in the code, because
they are the numbers most likely to be wrong for a given provider. The paired
capability/efficiency ledger in :mod:`core.agent_runtime.harness_metrics` is how
they are meant to be validated rather than guessed at.

The pure-policy shape here is deliberate: refusal is a *returned decision with
reasons*, not a log line, so "why did it not compact" is always answerable.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from core.agent_runtime.compaction import COMPACT_TRIGGER_FRACTION

__all__ = [
    "PLAN_TOOL_NAME",
    "PLAN_TOOL_NAMES",
    "REPEAT_LOOP_KIND",
    "BoundarySignal",
    "CompactionClock",
    "CompactionDecision",
    "CompactionEconomics",
    "detect_boundary",
    "estimate_economics",
]

PLAN_TOOL_NAME = "update_plan"
# Kept in sync with core.events.protocol.PLAN_TOOL_NAMES; this module stays
# dependency-free (importing protocol here would cycle through core.config).
PLAN_TOOL_NAMES = frozenset({PLAN_TOOL_NAME, "plan"})

# Boundary kind for a measured repeat-call loop (``core.agent_runtime.repeat_guard``).
# The plan boundary is read out of the history; this one is declared by the harness,
# because a loop leaves no plan update behind. It is only ever a *fallback*: an
# agent's own plan describes its work better than an out-of-band signal does.
REPEAT_LOOP_KIND = "repeat_call_loop"

# Legacy markdown plan format (older histories and the ``plan`` alias used by
# some clients): ``- [x] done`` / ``- [ ] todo``. The real ``update_plan``
# tool contract is the structured list handled by ``_plan_counts_from_value``.
_PLAN_DONE_RE = re.compile(r"(?m)^\s*[-*]\s*\[[xX]\]")
_PLAN_TODO_RE = re.compile(r"(?m)^\s*[-*]\s*\[\s*\]")
_COMPLETED_STATUSES = frozenset(
    {"completed", "complete", "done", "finished", "closed", "resolved"}
)


# --------------------------------------------------------------------------
# The boundary signal
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BoundarySignal:
    """A subtask just closed, so the history is summarisable.

    ``strength`` expresses how confident the signal is, so a caller can require
    a stronger boundary than "the plan was rewritten". ``evidence`` is a human
    readable justification that reaches the logs unchanged.
    """

    kind: str
    evidence: str
    strength: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "evidence": self.evidence, "strength": self.strength}


_PLAN_COMPLETE = "plan_completed"
_PLAN_ADVANCED = "plan_step_completed"


def _plan_counts(plan: str) -> tuple[int, int]:
    return len(_PLAN_DONE_RE.findall(plan)), len(_PLAN_TODO_RE.findall(plan))


def _plan_counts_from_value(plan: Any) -> tuple[int, int] | None:
    """``(completed, total)`` for either accepted plan representation.

    The real tool contract is a list of ``{"step", "status"}`` objects; the
    markdown string is kept for older histories and the ``plan`` alias.
    """
    if isinstance(plan, str):
        completed, todo = _plan_counts(plan)
        return (completed, completed + todo) if (completed or todo) else None
    if isinstance(plan, list | tuple):
        completed = 0
        total = 0
        for item in plan:
            if not isinstance(item, Mapping):
                continue
            total += 1
            status = item.get("status")
            if (
                isinstance(status, str)
                and status.strip().lower() in _COMPLETED_STATUSES
            ):
                completed += 1
        if total:
            return completed, total
    return None


def _iter_plan_calls(
    messages: Sequence[Mapping[str, Any]],
) -> list[tuple[int, int]]:
    """``(completed, total)`` for every plan tool call, in order."""
    counts: list[tuple[int, int]] = []
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or ():
            if not isinstance(call, Mapping):
                continue
            function = call.get("function")
            if not isinstance(function, Mapping):
                continue
            name = str(function.get("name") or "").strip().lower()
            if name not in PLAN_TOOL_NAMES:
                continue
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    continue
            if not isinstance(arguments, Mapping):
                continue
            resolved = _plan_counts_from_value(arguments.get("plan"))
            if resolved is not None:
                counts.append(resolved)
    return counts


def detect_boundary(
    messages: Sequence[Mapping[str, Any]],
    *,
    freshness_messages: int = 4,
) -> BoundarySignal | None:
    """Return the currently-actionable subtask boundary, or ``None``.

    Stateless by design. The boundary is the newest ``update_plan`` call, and it
    only counts while that call is within the last ``freshness_messages``
    non-system messages — the clock's "tick". Progress is measured against the
    *previous* plan call in the same history, so a plan that is merely rewritten
    without closing anything is not a boundary.

    Returning ``None`` is the common case and is not a failure: most turns do
    not coincide with a completed subtask, and the pressure path remains the
    backstop.
    """
    relevant = [m for m in messages if m.get("role") != "system"]
    counts = _iter_plan_calls(relevant)
    if not counts:
        return None

    # Freshness: the plan call must be recent, otherwise we would act on a
    # boundary that has already been left behind.
    window = relevant[-freshness_messages:] if freshness_messages > 0 else []
    if not _iter_plan_calls(window):
        return None

    completed, total = counts[-1]
    if total > 0 and completed >= total:
        return BoundarySignal(
            _PLAN_COMPLETE,
            f"plan reports every step complete ({completed}/{total})",
            strength=1.0,
        )
    if len(counts) >= 2 and completed > counts[-2][0]:
        previous = counts[-2][0]
        return BoundarySignal(
            _PLAN_ADVANCED,
            f"plan advanced {previous} -> {completed}/{total} steps complete",
            strength=1.0,
        )
    return None


# --------------------------------------------------------------------------
# The economics
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CompactionEconomics:
    """The token arithmetic of one prospective rewrite.

    Every field is a number the caller measured or declared. The derived
    properties are the whole argument: ``reclaimed_tokens`` is what the rewrite
    frees *per turn*, so its value over the remaining horizon is what pays for
    the one-off rewrite.
    """

    prompt_tokens: int
    budget_tokens: int
    # Fraction of the prompt the summary is expected to remove. The default
    # mirrors the existing strategy's behaviour on a long tool-heavy history.
    expected_reduction: float = 0.5
    # What the summarisation round trip costs: the whole prompt is re-read as
    # input, plus a bounded summary on the output side.
    rewrite_tokens: int = 0
    # Tokens that would have been prefix-cache hits but now miss because the
    # prefix changed. Priced by the caller; see the clock's default fraction.
    cache_reset_tokens: int = 0
    remaining_turns: int = 3
    growth_per_turn: int = 0

    def __post_init__(self) -> None:
        if self.prompt_tokens < 0 or self.budget_tokens <= 0:
            raise ValueError("prompt_tokens must be >= 0 and budget_tokens > 0")
        if not 0.0 <= self.expected_reduction <= 1.0:
            raise ValueError("expected_reduction must be within [0, 1]")
        if self.rewrite_tokens < 0 or self.cache_reset_tokens < 0:
            raise ValueError("token costs must be non-negative")
        if self.remaining_turns < 0 or self.growth_per_turn < 0:
            raise ValueError("remaining_turns and growth_per_turn must be non-negative")

    @property
    def reclaimed_tokens(self) -> int:
        return int(self.prompt_tokens * self.expected_reduction)

    @property
    def cost_tokens(self) -> int:
        return self.rewrite_tokens + self.cache_reset_tokens

    @property
    def benefit_tokens(self) -> int:
        """Reclaim per turn, valued over the remaining horizon."""
        return self.reclaimed_tokens * self.remaining_turns

    @property
    def net_benefit_tokens(self) -> int:
        return self.benefit_tokens - self.cost_tokens

    @property
    def pressure_fraction(self) -> float:
        return self.prompt_tokens / self.budget_tokens

    @property
    def projected_pressure_fraction(self) -> float:
        """Pressure at the end of the horizon if nothing is done."""
        projected = self.prompt_tokens + self.growth_per_turn * self.remaining_turns
        return projected / self.budget_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "budget_tokens": self.budget_tokens,
            "pressure_fraction": round(self.pressure_fraction, 6),
            "projected_pressure_fraction": round(self.projected_pressure_fraction, 6),
            "expected_reduction": self.expected_reduction,
            "reclaimed_tokens": self.reclaimed_tokens,
            "rewrite_tokens": self.rewrite_tokens,
            "cache_reset_tokens": self.cache_reset_tokens,
            "benefit_tokens": self.benefit_tokens,
            "cost_tokens": self.cost_tokens,
            "net_benefit_tokens": self.net_benefit_tokens,
            "remaining_turns": self.remaining_turns,
            "growth_per_turn": self.growth_per_turn,
        }


def estimate_economics(
    *,
    prompt_tokens: int,
    budget_tokens: int,
    expected_reduction: float = 0.5,
    remaining_turns: int = 3,
    growth_per_turn: int = 0,
    summary_output_tokens: int = 1_024,
    cache_penalty_fraction: float = 0.25,
) -> CompactionEconomics:
    """Build economics from measurements, with the two derived costs explicit.

    * ``rewrite_tokens`` — the summarisation call replays the routed request as
      a genuine prefix and adds a prompt, so its input side is the whole prompt;
      its output side is a bounded summary.
    * ``cache_reset_tokens`` — the *next* real request sees a rewritten prefix
      and misses. The default prices a quarter of the freshly written prompt as
      previously-cacheable tokens. It is a declared assumption, not a
      measurement; set it to ``0.0`` to ignore cache effects entirely.
    """
    if not 0.0 <= cache_penalty_fraction <= 1.0:
        raise ValueError("cache_penalty_fraction must be within [0, 1]")
    rewritten_tokens = int(prompt_tokens * (1.0 - expected_reduction))
    return CompactionEconomics(
        prompt_tokens=prompt_tokens,
        budget_tokens=budget_tokens,
        expected_reduction=expected_reduction,
        rewrite_tokens=prompt_tokens + max(0, summary_output_tokens),
        cache_reset_tokens=int(rewritten_tokens * cache_penalty_fraction),
        remaining_turns=remaining_turns,
        growth_per_turn=growth_per_turn,
    )


# --------------------------------------------------------------------------
# The clock
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CompactionDecision:
    """Whether to rewrite the context now, and why.

    ``compact`` is the only thing a caller acts on; everything else exists so
    the decision is explainable and ledgerable. ``mechanism_activated`` is the
    ``M15`` flag: it is true only when the *boundary clock* caused the rewrite,
    never for a compaction the pre-existing pressure gauge would have done
    anyway — otherwise the clock would be credited with savings it did not make.
    """

    compact: bool
    reason: str
    economics: CompactionEconomics
    boundary: BoundarySignal | None = None
    reasons: tuple[str, ...] = ()

    @property
    def mechanism_activated(self) -> bool:
        return self.compact and self.reason in (
            _PLAN_COMPLETE,
            _PLAN_ADVANCED,
            _ANTICIPATORY,
            REPEAT_LOOP_KIND,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "compact": self.compact,
            "reason": self.reason,
            "mechanism_activated": self.mechanism_activated,
            "boundary": self.boundary.to_dict() if self.boundary else None,
            "economics": self.economics.to_dict(),
            "reasons": list(self.reasons),
        }


_PRESSURE = "pressure"
_ANTICIPATORY = "anticipatory"
_HOLD = "hold"


@dataclass(frozen=True, slots=True)
class CompactionClock:
    """Decide when the context is rewritten.

    Rule order matters and is fixed, so a decision can always be traced to
    exactly one rule:

    1. **pressure** — at or above ``trigger_fraction`` the window must be
       protected. This rule is never blocked by economics: it is the existing
       behaviour and the safety backstop, not an optimisation.
    2. **no reclaim** — a rewrite that frees nothing cannot pay for itself.
    3. **too little reclaim** — below ``min_reclaimed_tokens`` the churn is not
       worth the cache invalidation, however favourable the other numbers look.
    4. **anticipatory** — pressure is *projected* to cross the trigger within
       the horizon and a boundary is available now, so take the cheap moment
       instead of the expensive one.
    5. **no boundary** — nothing just finished, so a summary would have to
       describe work in flight. Hold.
    6. **repayment** — the reclaim over the horizon must beat the rewrite cost
       by ``safety_margin``. Hold otherwise.
    """

    # The pressure backstop must agree with ``runner._maybe_compact``'s own
    # gate — two different ideas of "full" is how a clock ends up holding at
    # 0.88 and letting the summarizer trigger at 0.85 instead.
    trigger_fraction: float = COMPACT_TRIGGER_FRACTION
    min_reclaimed_tokens: int = 2_000
    safety_margin: float = 1.15
    min_boundary_strength: float = 1.0
    allow_anticipatory: bool = True

    def __post_init__(self) -> None:
        if not 0.0 < self.trigger_fraction <= 1.0:
            raise ValueError("trigger_fraction must be within (0, 1]")
        if self.min_reclaimed_tokens < 0:
            raise ValueError("min_reclaimed_tokens must be non-negative")
        if self.safety_margin < 1.0:
            raise ValueError(
                "safety_margin must be >= 1.0 (a rewrite must repay itself)"
            )
        if not 0.0 <= self.min_boundary_strength <= 1.0:
            raise ValueError("min_boundary_strength must be within [0, 1]")

    def evaluate(
        self,
        economics: CompactionEconomics,
        boundary: BoundarySignal | None = None,
    ) -> CompactionDecision:
        """Apply the rules to one measurement; never raises."""
        reasons: list[str] = []

        # 1. Pressure: the pre-existing gate. Absolute and unconditional.
        if economics.pressure_fraction >= self.trigger_fraction:
            reasons.append(
                f"pressure {economics.pressure_fraction:.1%} >= trigger "
                f"{self.trigger_fraction:.1%}: the window must be protected"
            )
            return CompactionDecision(
                True, _PRESSURE, economics, boundary, tuple(reasons)
            )
        reasons.append(
            f"pressure {economics.pressure_fraction:.1%} < trigger "
            f"{self.trigger_fraction:.1%}: economics, not necessity, decide"
        )

        # 2. A rewrite that frees nothing is pure cost.
        if economics.reclaimed_tokens <= 0:
            reasons.append("hold: expected_reduction reclaims zero tokens")
            return CompactionDecision(False, _HOLD, economics, boundary, tuple(reasons))

        # 3. Churn floor.
        if economics.reclaimed_tokens < self.min_reclaimed_tokens:
            reasons.append(
                f"hold: reclaim {economics.reclaimed_tokens} < min_reclaimed_tokens "
                f"{self.min_reclaimed_tokens} (not worth invalidating the cache)"
            )
            return CompactionDecision(False, _HOLD, economics, boundary, tuple(reasons))
        reasons.append(f"reclaim {economics.reclaimed_tokens} tokens per turn")

        usable_boundary = (
            boundary
            if boundary is not None and boundary.strength >= self.min_boundary_strength
            else None
        )

        # 4. Anticipatory: a forced rewrite later costs more than a chosen one now.
        if (
            self.allow_anticipatory
            and usable_boundary is not None
            and economics.projected_pressure_fraction >= self.trigger_fraction
        ):
            reasons.append(
                f"projected pressure {economics.projected_pressure_fraction:.1%} "
                f"crosses the trigger within {economics.remaining_turns} turn(s); "
                f"taking the boundary now instead of being forced later"
            )
            reasons.append(f"boundary: {usable_boundary.evidence}")
            return CompactionDecision(
                True, _ANTICIPATORY, economics, usable_boundary, tuple(reasons)
            )

        # 5. No fresh boundary: not the cheap moment.
        if usable_boundary is None:
            reasons.append(
                "hold: no fresh subtask boundary "
                f"(min strength {self.min_boundary_strength}); a summary now would "
                "describe work still in flight"
            )
            return CompactionDecision(False, _HOLD, economics, boundary, tuple(reasons))
        reasons.append(f"boundary: {usable_boundary.evidence}")

        # 6. Repayment.
        required = int(economics.cost_tokens * self.safety_margin)
        if economics.benefit_tokens < required:
            reasons.append(
                f"hold: benefit {economics.benefit_tokens} tokens < required "
                f"{required} (cost {economics.cost_tokens} x safety_margin "
                f"{self.safety_margin:g})"
            )
            return CompactionDecision(
                False, _HOLD, economics, usable_boundary, tuple(reasons)
            )
        reasons.append(
            f"repays: benefit {economics.benefit_tokens} >= required {required} "
            f"(cost {economics.cost_tokens}, net {economics.net_benefit_tokens})"
        )
        return CompactionDecision(
            True, usable_boundary.kind, economics, usable_boundary, tuple(reasons)
        )

    def evaluate_history(
        self,
        messages: Sequence[Mapping[str, Any]],
        economics: CompactionEconomics,
        *,
        freshness_messages: int = 4,
        extra_boundary: BoundarySignal | None = None,
    ) -> CompactionDecision:
        """Convenience: derive the boundary from the history, then evaluate.

        ``extra_boundary`` is a harness-declared boundary the history cannot show —
        a measured repeat-call loop, say, leaves no plan update behind. It is only a
        *fallback*: when the history has a boundary of its own, the agent's plan
        describes its work better than an out-of-band signal does.
        """
        boundary = detect_boundary(messages, freshness_messages=freshness_messages)
        return self.evaluate(
            economics,
            boundary if boundary is not None else extra_boundary,
        )
