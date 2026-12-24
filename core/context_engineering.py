"""Context engineering: line-range context tables, snippet dedupe, compaction
verification.

Borrowed from Atlantis ``vuli`` (line-interval context tables + score-gated
acceptance), Buttercup context retriever (LLM dedupe/filter of snippets), and
OpenHands compaction hook (compaction only counts when an event arrives and
token usage drops).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

# -- line-range context table ------------------------------------------------


def normalize_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sort and merge overlapping/adjacent (start, end) 1-based ranges."""

    if not ranges:
        return []
    ordered = sorted((int(a), int(b)) for a, b in ranges if b >= a)
    merged: list[tuple[int, int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


@dataclass
class ContextTable:
    """Map path -> merged list of (start, end) line intervals."""

    intervals: dict[str, list[tuple[int, int]]] = field(default_factory=dict)

    def add(self, path: str, start: int, end: int) -> None:
        current = self.intervals.get(path, [])
        current.append((start, end))
        self.intervals[path] = normalize_ranges(current)

    def add_many(self, path: str, ranges: list[tuple[int, int]]) -> None:
        for start, end in ranges:
            self.add(path, start, end)

    def total_lines(self) -> int:
        return sum(end - start + 1 for rs in self.intervals.values() for start, end in rs)

    def render(self, sources: dict[str, list[str]]) -> dict[str, str]:
        """Render cited line ranges against already-loaded source lines."""

        out: dict[str, str] = {}
        for path, ranges in self.intervals.items():
            lines = sources.get(path, [])
            chunks = []
            for start, end in ranges:
                lo = max(1, start)
                hi = min(len(lines), end)
                if lo <= hi:
                    chunks.append("\n".join(lines[lo - 1 : hi]))
            out[path] = "\n...\n".join(chunks)
        return out

    def to_dict(self) -> dict[str, list[list[int]]]:
        return {path: [[a, b] for a, b in rs] for path, rs in self.intervals.items()}


@dataclass
class RevisionGate:
    """Accept a revision only when the measured score strictly improves."""

    best_score: float | None = None
    accepted: int = 0
    rejected: int = 0
    max_iterations: int = 2

    def offer(self, score: float | None, iteration: int = 0) -> bool:
        if score is None:
            self.rejected += 1
            return False
        if iteration > self.max_iterations:
            self.rejected += 1
            return False
        if self.best_score is None or score > self.best_score:
            self.best_score = score
            self.accepted += 1
            return True
        self.rejected += 1
        return False

    def done(self) -> bool:
        return self.best_score is not None and self.best_score >= 1.0


# -- snippet dedupe / filter -------------------------------------------------


def snippet_id(text: str) -> str:
    normalized = "\n".join(line.rstrip() for line in text.strip().splitlines())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


@dataclass
class SnippetStore:
    seen: dict[str, dict[str, Any]] = field(default_factory=dict)

    def add(self, text: str, *, path: str = "", start: int = 0, end: int = 0) -> str:
        sid = snippet_id(text)
        if sid not in self.seen:
            self.seen[sid] = {"text": text, "path": path, "start": start, "end": end}
        return sid

    def is_duplicate(self, text: str) -> bool:
        return snippet_id(text) in self.seen

    def filter_new(
        self,
        candidates: list[dict[str, Any]],
        *,
        text_key: str = "text",
        relevance: Any = None,
    ) -> list[dict[str, Any]]:
        """Drop duplicates (and optionally irrelevant items via a predicate)."""

        out: list[dict[str, Any]] = []
        for item in candidates:
            text = str(item.get(text_key, ""))
            if not text or self.is_duplicate(text):
                continue
            if relevance is not None and not relevance(item):
                continue
            self.add(text, path=str(item.get("path", "")))
            out.append(item)
        return out

    def __len__(self) -> int:
        return len(self.seen)


# -- compaction verification -------------------------------------------------

COMPACTED = "compacted"
NO_CHANGE = "no_change"
TIMEOUT = "timeout"

BASE_DELAY_MS = 1000
MAX_DELAY_MS = 30_000
RATE_LIMIT_BACKOFF_MULTIPLIER = 2


@dataclass
class CompactionTracker:
    """Verify compaction by event + token delta, never by the HTTP ack alone."""

    timeout_ms: int = 90_000
    metrics_settle_ms: int = 2500
    before: int | None = None
    after: int | None = None
    event_seen: bool = False
    elapsed_ms: int = 0

    def start(self, count: int) -> None:
        self.before = int(count)
        self.after = None
        self.event_seen = False
        self.elapsed_ms = 0

    def note_compaction_event(self) -> None:
        self.event_seen = True

    def observe(self, count: int) -> None:
        self.after = int(count)

    def outcome(self) -> str:
        if not self.event_seen:
            return TIMEOUT if self.elapsed_ms >= self.timeout_ms else "pending"
        if self.before is None or self.after is None:
            return "pending"
        if self.after < self.before:
            return COMPACTED
        return NO_CHANGE

    def saved(self) -> int:
        if self.before is None or self.after is None:
            return 0
        return max(0, self.before - self.after)
