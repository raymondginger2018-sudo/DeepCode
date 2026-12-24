"""Parse memory citations from model replies and record note usage.

Codex's memory prompt asks the model to cite the notes it relied on, then
parses those citations out of the reply and bumps per-note usage stats. That
keeps "which memories actually helped?" measurable so stale-candidate
review (``memory_lifecycle.stale_candidates``) sees real usage rather than
only read/surface events.

Accepted citation shapes, matched only against notes that exist:

* ``<citation_entries><citation>note.md</citation></citation_entries>``
* ``[[note.md]]`` wiki-style links
* plain filename or stem mentions (``note.md`` / ``note``), case-insensitive

:func:`record_cited_memories` updates the memory directory's
``.memory-usage.json`` through :func:`record_use`; it never raises, so a
malformed reply cannot break the turn.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from core.harness.memory import memory_dir
from core.harness.memory_lifecycle import record_use

__all__ = [
    "CITATION_INSTRUCTIONS",
    "extract_citations",
    "record_cited_memories",
]

CITATION_INSTRUCTIONS = (
    "When you rely on a note above, cite it by filename in square brackets "
    "(for example [note-name.md]) in your final answer so its use can be "
    "recorded."
)

_CITATION_BLOCK = re.compile(
    r"<citation_entries>(.*?)</citation_entries>", re.IGNORECASE | re.DOTALL
)
_CITATION_ITEM = re.compile(
    r"<citation>(.*?)</citation>", re.IGNORECASE | re.DOTALL
)
_WIKI_LINK = re.compile(r"\[\[([^\[\]\n]{1,200})\]\]")
_WRAPPERS = "`'\"()[]<> \t\r\n"


def _available_lookup(available_names: Iterable[str]) -> dict[str, str]:
    """Case-insensitive name/stem -> canonical filename mapping."""

    lookup: dict[str, str] = {}
    for raw in available_names:
        name = str(raw or "").strip()
        if not name:
            continue
        lowered = name.lower()
        lookup.setdefault(lowered, name)
        if lowered.endswith(".md") and len(name) > 3:
            lookup.setdefault(lowered[:-3], name)
    return lookup


def _plain_pattern(name: str) -> re.Pattern[str]:
    stem = name[:-3] if name.lower().endswith(".md") else name
    full = rf"(?<![\w.-]){re.escape(name)}(?![\w-])"
    if stem != name:
        short = rf"(?<![\w.-]){re.escape(stem)}(?![\w-])(?!\.[A-Za-z0-9])"
        return re.compile(f"{full}|{short}", re.IGNORECASE)
    return re.compile(full, re.IGNORECASE)


def extract_citations(text: str, available_names: Iterable[str]) -> list[str]:
    """Return cited note filenames (canonical, unique, in first-seen order)."""

    if not text or not isinstance(text, str):
        return []
    lookup = _available_lookup(available_names)
    if not lookup:
        return []
    found: list[str] = []
    seen: set[str] = set()

    def _add(token: str) -> None:
        key = token.strip().strip(_WRAPPERS).strip()
        if not key:
            return
        canonical = lookup.get(key.lower())
        if canonical is None and key.lower().endswith(".md"):
            canonical = lookup.get(key[:-3].lower())
        if canonical is not None and canonical not in seen:
            seen.add(canonical)
            found.append(canonical)

    # 1) Explicit <citation_entries> blocks.
    for block in _CITATION_BLOCK.findall(text):
        for item in _CITATION_ITEM.findall(block):
            _add(item)
    # 2) Wiki-style [[note.md]] links anywhere in the reply.
    for item in _WIKI_LINK.findall(text):
        _add(item)
    # 3) Plain filename / stem mentions, in order of appearance.
    names = sorted(set(lookup.values()), key=len, reverse=True)
    plain_hits: list[tuple[int, str]] = []
    for name in names:
        for match in _plain_pattern(name).finditer(text):
            plain_hits.append((match.start(), name))
    plain_hits.sort(key=lambda pair: pair[0])
    for _position, name in plain_hits:
        if name not in seen:
            seen.add(name)
            found.append(name)
    return found


def _note_names(directory: Path) -> list[str]:
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    names: list[str] = []
    for path in entries:
        name = path.name
        if not name.lower().endswith(".md") or name.lower() == "memory.md":
            continue
        if name.startswith("."):
            continue
        try:
            if path.is_file():
                names.append(name)
        except OSError:
            continue
    return sorted(names)


def record_cited_memories(workspace: Any, text: str) -> list[str]:
    """Record usage for every existing memory note cited in ``text``.

    Returns the canonical names recorded; returns ``[]`` and never raises
    when the workspace has no memory directory or the reply has no
    citations.
    """

    try:
        if workspace is None:
            return []
        directory = Path(memory_dir(workspace))
        if not directory.is_dir():
            return []
        cited = extract_citations(text, _note_names(directory))
        for name in cited:
            try:
                record_use(directory, name)
            except Exception:  # noqa: BLE001 - usage bookkeeping is best-effort
                continue
        return cited
    except Exception:  # noqa: BLE001 - never break the turn on bookkeeping
        return []
