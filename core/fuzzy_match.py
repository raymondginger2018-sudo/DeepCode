"""Small stdlib fuzzy-name ranking helpers shared by tool hints and seed tools."""

from __future__ import annotations

import difflib
from collections.abc import Sequence

FUZZY_DEFAULT = 80


def fuzzy_ratio(a: str, b: str) -> float:
    """stdlib equivalent of rapidfuzz fuzz.ratio (0..100)."""

    return difflib.SequenceMatcher(None, a or "", b or "").ratio() * 100.0


def fuzzy_rank(
    query: str,
    names: Sequence[str],
    *,
    threshold: float = FUZZY_DEFAULT,
    file_path_set: bool = False,
) -> list[tuple[str, float]]:
    """Fuzzy matches above threshold, descending; disabled when a file is set."""

    if file_path_set:
        return [(n, 100.0) for n in names if n == query]
    scored = [(n, fuzzy_ratio(query, n)) for n in names]
    return sorted(
        ((n, round(s, 2)) for n, s in scored if s >= threshold),
        key=lambda item: item[1],
        reverse=True,
    )
