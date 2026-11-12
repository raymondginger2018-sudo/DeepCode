"""Measure how far the request prefix is from the provider's cache fixed point.

A provider-side prefix cache is a fixed point: once the leading tokens of a
request stop changing, every later turn reads them instead of writing them. The
saving is large (a cache read is typically a tenth of a miss) and it is *bought*
by the harness, not by the model — it depends entirely on where the harness
places content and how stable that content is.

The failure mode is silent. If volatile content (a timestamp, a cwd, a memory
blob) sits in the system message, every turn rewrites the whole prefix and the
harness pays miss prices forever without anyone noticing, because the run still
works. Nothing in a token count reveals it: the *total* is the same, only the
price differs.

So this module makes two things explicit:

* :class:`CacheRateCard` — the write/read/miss multipliers as declared numbers.
  The defaults are the common shape (writes cost more than misses, reads cost
  much less), and they are constructor arguments so a provider's real card can
  replace them instead of being assumed.
* :func:`observe_prefix` — a per-turn comparison of the request prefix that
  reports *where* it diverged and what that divergence costs, plus
  :func:`classify_churn` which turns a divergence at the head into an actionable
  claim ("volatile content is head-positioned; move it to the turn tail").

The comparison works on message *segments*, not on the flattened token string,
so a divergence is attributed to a message index and a role. That is the
difference between "the cache did not hit" and "the system message changed".
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

__all__ = [
    "CHARS_PER_TOKEN",
    "CacheRateCard",
    "ChurnReport",
    "PrefixChurnTracker",
    "Segment",
    "classify_churn",
    "observe_prefix",
]

# Mirrors ``compaction._CHARS_PER_TOKEN``; a test pins the two together so the
# estimates here and the compaction budget stay in the same unit.
CHARS_PER_TOKEN = 4

# Where a divergence sits decides what the fix is. Anything at or before the
# first system segment invalidates the entire request, so it is called out
# separately from a divergence inside the conversation body.
_HEAD_SEGMENTS = 1


def estimate_tokens(value: Any) -> int:
    """Rough token estimate for a message payload, in the estimator's unit.

    Non-empty content always costs at least one token. A plain four-character
    floor would price short messages — a whole class of turn context — at zero,
    which would let a churn report claim a rewrite was free.
    """
    if value is None:
        return 0
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, default=str)
    )
    if not text:
        return 0
    return max(1, len(text) // CHARS_PER_TOKEN)


# --------------------------------------------------------------------------
# The rate card
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CacheRateCard:
    """What a provider charges for cache writes, cache reads and misses.

    Multipliers are relative to the price of a normal (uncached) input token, so
    they are provider-independent and directly comparable. The defaults are the
    widely observed shape: a write is a surcharge on a miss, a read is a heavy
    discount. Replace them with a measured card rather than trusting these.
    """

    cache_write_multiplier: float = 1.25
    cache_read_multiplier: float = 0.1
    miss_multiplier: float = 1.0

    def __post_init__(self) -> None:
        for name in (
            "cache_write_multiplier",
            "cache_read_multiplier",
            "miss_multiplier",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be non-negative")
        if self.miss_multiplier <= 0:
            raise ValueError("miss_multiplier must be > 0")

    def write_cost(self, tokens: int) -> float:
        return max(0, tokens) * self.cache_write_multiplier

    def read_cost(self, tokens: int) -> float:
        return max(0, tokens) * self.cache_read_multiplier

    def miss_cost(self, tokens: int) -> float:
        return max(0, tokens) * self.miss_multiplier

    def to_dict(self) -> dict[str, float]:
        return {
            "cache_write_multiplier": self.cache_write_multiplier,
            "cache_read_multiplier": self.cache_read_multiplier,
            "miss_multiplier": self.miss_multiplier,
        }


# --------------------------------------------------------------------------
# Segmenting a request
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Segment:
    """One message's identity and weight, as the cache sees it."""

    role: str
    digest: str
    tokens: int

    def to_dict(self) -> dict[str, Any]:
        return {"role": self.role, "digest": self.digest[:12], "tokens": self.tokens}


def _digest(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, default=str).encode(
        "utf-8", "replace"
    )
    return hashlib.sha256(encoded).hexdigest()


def segment_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    tool_signature: str = "",
) -> tuple[Segment, ...]:
    """Fingerprint a request as ordered segments.

    ``tool_signature`` is a placeholder for the schema digest: tools are part of
    the cached prefix on every provider that supports caching, so a caller that
    can hash its tool definitions should pass it here and let a change show up
    as a head divergence.
    """
    segments: list[Segment] = []
    for message in messages:
        role = str(message.get("role") or "?")
        segments.append(
            Segment(
                role=role,
                digest=_digest({"role": role, "message": dict(message)}),
                tokens=estimate_tokens(message.get("content")),
            )
        )
    if tool_signature:
        segments.insert(
            0,
            Segment(
                role="tools",
                digest=_digest(tool_signature),
                tokens=estimate_tokens(tool_signature),
            ),
        )
    return tuple(segments)


# --------------------------------------------------------------------------
# The comparison
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChurnReport:
    """What changed between two consecutive requests, and what it costs.

    ``stable_tokens`` is the part the provider can still read from cache;
    ``churned_tokens`` is the part that must be written again. ``append_only``
    is the good case: the old request is a strict prefix of the new one, which
    is the only shape a prefix cache handles perfectly.
    """

    append_only: bool
    stable_segments: int
    previous_segments: int
    current_segments: int
    stable_tokens: int
    churned_tokens: int
    diverged_at: int | None
    diverged_role: str | None
    cost_with_cache: float
    cost_without_cache: float

    @property
    def cache_saving(self) -> float:
        return self.cost_without_cache - self.cost_with_cache

    @property
    def saving_fraction(self) -> float:
        if self.cost_without_cache <= 0:
            return 0.0
        return self.cache_saving / self.cost_without_cache

    @property
    def head_diverged(self) -> bool:
        """The divergence invalidates everything, including the instruction block."""
        return self.diverged_at is not None and self.diverged_at < _HEAD_SEGMENTS

    def to_dict(self) -> dict[str, Any]:
        return {
            "append_only": self.append_only,
            "stable_segments": self.stable_segments,
            "previous_segments": self.previous_segments,
            "current_segments": self.current_segments,
            "stable_tokens": self.stable_tokens,
            "churned_tokens": self.churned_tokens,
            "diverged_at": self.diverged_at,
            "diverged_role": self.diverged_role,
            "head_diverged": self.head_diverged,
            "cost_with_cache": round(self.cost_with_cache, 3),
            "cost_without_cache": round(self.cost_without_cache, 3),
            "cache_saving": round(self.cache_saving, 3),
            "saving_fraction": round(self.saving_fraction, 6),
        }


def _common_prefix(previous: Sequence[Segment], current: Sequence[Segment]) -> int:
    limit = min(len(previous), len(current))
    for index in range(limit):
        if previous[index].digest != current[index].digest:
            return index
    return limit


def observe_prefix(
    previous: Sequence[Segment],
    current: Sequence[Segment],
    *,
    rate_card: CacheRateCard | None = None,
) -> ChurnReport:
    """Compare two request fingerprints and price the difference.

    Cost is expressed in prompt-token equivalents relative to one uncached
    token, so it composes with whatever currency the caller is using.
    """
    card = rate_card or CacheRateCard()
    stable = _common_prefix(previous, current)

    stable_tokens = sum(segment.tokens for segment in previous[:stable])
    # Everything the previous request had beyond the stable prefix now has to be
    # re-sent as a cache write; everything new after it is a plain miss.
    churned_tokens = sum(segment.tokens for segment in previous[stable:])
    new_tokens = sum(segment.tokens for segment in current[stable:])

    # With a working cache: the stable prefix is read, the rewritten part is
    # written, and the genuinely new part is a miss.
    cost_with_cache = (
        card.read_cost(stable_tokens)
        + card.write_cost(churned_tokens)
        + card.miss_cost(new_tokens)
    )
    # Without: every token of the current request is a miss.
    cost_without_cache = card.miss_cost(sum(segment.tokens for segment in current))

    diverged_at = stable if stable < min(len(previous), len(current)) else None
    diverged_role = None
    if diverged_at is not None:
        diverged_role = current[diverged_at].role
    elif len(current) >= len(previous) and stable == len(previous):
        # A pure append: nothing diverged, the prefix simply grew.
        diverged_at = None

    return ChurnReport(
        append_only=stable == len(previous) and len(current) >= len(previous),
        stable_segments=stable,
        previous_segments=len(previous),
        current_segments=len(current),
        stable_tokens=stable_tokens,
        churned_tokens=churned_tokens,
        diverged_at=diverged_at,
        diverged_role=diverged_role,
        cost_with_cache=cost_with_cache,
        cost_without_cache=cost_without_cache,
    )


@dataclass
class PrefixChurnTracker:
    """Per-session prefix observer: the first request has no baseline.

    Each observation is compared against the *previous* request and then becomes
    the new baseline. Comparing consecutive turns is what makes the pathology
    visible: "the prefix was rewritten on every turn" is a statement about
    adjacent requests. Holding an older reference instead would measure drift
    from a fixed point, under which a session that rewrites every single turn
    would look like a slow decay rather than a broken cache.
    """

    rate_card: CacheRateCard = field(default_factory=CacheRateCard)
    tool_signature: str = ""
    _baseline: tuple[Segment, ...] | None = field(default=None, repr=False)
    _reports: list[ChurnReport] = field(default_factory=list, repr=False)

    def observe(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tool_signature: str | None = None,
    ) -> ChurnReport | None:
        """Fingerprint *messages* and compare with the session baseline."""
        segments = segment_messages(
            messages,
            tool_signature=self.tool_signature
            if tool_signature is None
            else tool_signature,
        )
        if self._baseline is None:
            self._baseline = segments
            return None
        report = observe_prefix(self._baseline, segments, rate_card=self.rate_card)
        self._reports.append(report)
        self._baseline = segments
        return report

    @property
    def reports(self) -> tuple[ChurnReport, ...]:
        return tuple(self._reports)

    def reset(self) -> None:
        """Drop the baseline and history (a new session starts a new cache)."""
        self._baseline = None
        self._reports.clear()

    def summary(self) -> dict[str, Any]:
        """Session verdict: how often the prefix was stable, and what it bought."""
        if not self._reports:
            return {"observed": 0, "append_only_turns": 0, "cache_saving": 0.0}
        append_only = sum(1 for report in self._reports if report.append_only)
        return {
            "observed": len(self._reports),
            "append_only_turns": append_only,
            "stable_fraction": append_only / len(self._reports),
            "head_divergences": sum(
                1 for report in self._reports if report.head_diverged
            ),
            "cache_saving": round(sum(r.cache_saving for r in self._reports), 3),
            "saving_fraction": round(
                sum(r.cache_saving for r in self._reports)
                / max(1e-9, sum(r.cost_without_cache for r in self._reports)),
                6,
            ),
        }


# --------------------------------------------------------------------------
# The verdict
# --------------------------------------------------------------------------


def classify_churn(reports: Sequence[ChurnReport]) -> dict[str, Any]:
    """Turn observed churn into one actionable claim.

    The interesting case is a *head* divergence. Content that changes every turn
    belongs at the turn tail, immediately before the newest user message, where
    it costs one segment instead of invalidating every segment behind it. A
    divergence deeper in the body is usually legitimate — new tool results land
    there — and is reported as such rather than flagged.
    """
    if not reports:
        return {"verdict": "no_data", "advice": "observe at least two turns"}

    head = [r for r in reports if r.head_diverged]
    if head:
        roles = sorted({r.diverged_role or "?" for r in head})
        return {
            "verdict": "head_churn",
            "turns": len(head),
            "roles": roles,
            "advice": (
                "prefix-invalidating content sits at or before segment "
                f"{_HEAD_SEGMENTS} (roles: {', '.join(roles)}). Move per-turn "
                "content to the turn tail, immediately before the newest user "
                "message, and keep only byte-stable content in the head."
            ),
        }

    if all(report.append_only for report in reports):
        return {
            "verdict": "append_only",
            "turns": len(reports),
            "advice": "prefix is a fixed point; the cache is fully usable",
        }

    rewritten = [r for r in reports if not r.append_only]
    return {
        "verdict": "body_rewrite",
        "turns": len(rewritten),
        "advice": (
            "the prefix diverges inside the conversation body (new tool results "
            "or a compaction). Expected in moderation; a rewrite on every turn "
            "usually means the history is being rebuilt rather than appended."
        ),
    }
