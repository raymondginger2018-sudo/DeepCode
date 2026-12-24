"""Model-free memory recall.

The side-model selector (``core.loop.memory_selector``) needs a local Ollama
server and a model that happens to be installed. When either is missing the
memory loop must still work: this module ranks notes by term overlap and
renders the same bounded, data-marked block the model selector produces.

Ranking is deliberately simple and explainable — matched query terms first,
overlap ratio second, recency last. It is a fallback, not a semantic search:
better to recall nothing than to inject a note that merely shares a common
word, so a note needs at least two distinct matching terms (one for a very
short query).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from core.harness.memory_lifecycle import is_active, parse_meta
from core.loop.memory_selector import (
    MemoryHeader,
    render_memory_headers,
    scan_memory_headers,
)

__all__ = [
    "Recall",
    "lexical_memory_context",
    "score_note",
    "select_notes",
    "tokens",
]

_MAX_NOTES = 5
_MAX_NOTE_CHARS = 2_000
_MAX_SCANNED_NOTES = 200

# Words that carry no retrieval signal; CJK bigrams are filtered the same way.
_STOPWORDS = frozenset(
    {
        "about",
        "after",
        "again",
        "also",
        "and",
        "any",
        "are",
        "because",
        "been",
        "before",
        "but",
        "can",
        "code",
        "could",
        "does",
        "for",
        "from",
        "have",
        "here",
        "into",
        "just",
        "like",
        "more",
        "not",
        "now",
        "only",
        "out",
        "over",
        "please",
        "same",
        "should",
        "some",
        "than",
        "that",
        "the",
        "their",
        "then",
        "there",
        "these",
        "they",
        "this",
        "use",
        "using",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "will",
        "with",
        "would",
        "you",
        "your",
        "我们",
        "你们",
        "这个",
        "那个",
        "什么",
        "怎么",
        "可以",
        "需要",
        "应该",
        "如果",
        "因为",
        "所以",
        "但是",
        "还是",
        "以及",
    }
)
_WORD = re.compile(r"[a-z0-9_]{2,}")
_CJK_RUN = re.compile(r"[一-鿿]+")


def _stem(word: str) -> str:
    """One-level plural folding, so "paths" recalls "path".

    It is not a stemmer: two forms of the same word only need to reach the
    same token, and applying the same rule to query and note guarantees that.
    """
    if len(word) > 3 and word.endswith(("shes", "ches", "xes", "zes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def tokens(text: str) -> set[str]:
    """Lowercase (folded) words plus CJK character bigrams."""
    lowered = str(text or "").casefold()
    found = {
        _stem(word) for word in _WORD.findall(lowered) if word not in _STOPWORDS
    }
    for run in _CJK_RUN.findall(lowered):
        if len(run) == 1:
            found.add(run)
            continue
        found.update(
            run[index : index + 2]
            for index in range(len(run) - 1)
            if run[index : index + 2] not in _STOPWORDS
        )
    return found


@dataclass(frozen=True, slots=True)
class Recall:
    name: str
    path: Path
    text: str
    matched: int
    score: float
    mtime: float


def score_note(query_tokens: set[str], note_tokens: set[str]) -> tuple[int, float]:
    """``(distinct matches, overlap ratio)`` for one note."""
    if not query_tokens or not note_tokens:
        return 0, 0.0
    overlap = query_tokens & note_tokens
    if not overlap:
        return 0, 0.0
    return len(overlap), len(overlap) / (len(query_tokens) ** 0.5)


def _min_matches(query_tokens: set[str]) -> int:
    # Two terms on a normal request; a two-term request may match on one.
    return 1 if len(query_tokens) <= 2 else 2


def select_notes(
    query: str,
    memory_dir: str | Path,
    *,
    limit: int = _MAX_NOTES,
    min_matches: int | None = None,
) -> list[Recall]:
    """Rank note bodies for ``query``; disabled/expired notes are skipped."""
    root = Path(memory_dir)
    query_tokens = tokens(query)
    if not query_tokens or not root.is_dir():
        return []
    required = _min_matches(query_tokens) if min_matches is None else min_matches
    ranked: list[Recall] = []
    for header in scan_memory_headers(root, limit=_MAX_SCANNED_NOTES):
        if header.name.casefold() == "compactions.md":
            continue
        try:
            text = header.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        active, _reason = is_active(parse_meta(text))
        if not active:
            continue
        matched, score = score_note(
            query_tokens, tokens(f"{header.name} {header.description} {text}")
        )
        if matched < required:
            continue
        body = text.strip()
        if len(body) > _MAX_NOTE_CHARS:
            body = body[:_MAX_NOTE_CHARS] + "\n…[truncated]"
        ranked.append(
            Recall(
                name=header.name,
                path=header.path,
                text=body,
                matched=matched,
                score=score,
                mtime=header.mtime,
            )
        )
    ranked.sort(key=lambda item: (-item.matched, -item.score, -item.mtime))
    return ranked[: max(1, limit)]


def lexical_memory_context(
    query: str,
    memory_dir: str | Path,
    *,
    limit: int = _MAX_NOTES,
) -> str | None:
    """The data-bounded recall block, or ``None`` when nothing matched."""
    notes = select_notes(query, memory_dir, limit=limit)
    if not notes:
        return None
    headers = [
        MemoryHeader(name=note.name, path=note.path, description="", mtime=note.mtime)
        for note in notes
    ]
    return render_memory_headers(headers)
