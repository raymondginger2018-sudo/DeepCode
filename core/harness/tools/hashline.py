"""Hashline-anchored line editing (borrowed from xai-org/grok-build).

A plain ``old_string`` edit depends on the model reproducing the file exactly
as it last saw it. When the file moved underneath it (a formatter, another
edit, a user save), the fuzzy replacer may still land — sometimes on the wrong
span. The hashline scheme makes staleness explicit: ``read`` with
``anchors=true`` returns every line as ``LINE:HASH:CHUNK→CONTENT`` and an edit
must name the anchor it is changing. An anchor is valid only while both the
whitespace-normalized line hash and the chunk fingerprint still match, so an
edit built on a stale view is rejected as a batch, with fresh anchors returned
for an immediate retry.

Pure functions over strings — no I/O; the tool layer is in
:mod:`core.harness.tools.hashline_edit`.

Scheme (Grok Build "Candidate B", the recommended default):

* ``line_hash`` — {HASH_LEN} lowercase letters from a blake2b digest of the
  line with runs of whitespace collapsed (so re-indentation does not
  invalidate anchors).
* ``chunk_hash`` — same encoding over the normalized lines of the fixed-size
  chunk (``CHUNK_SIZE`` lines) that contains the line. Edits invalidate the
  anchors of their chunk and leave other chunks alone.

``scheme="content"`` drops the chunk fingerprint (weaker freshness, smaller
anchors), matching Grok Build's "Candidate A".
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

HASH_LEN = 3
CHUNK_SIZE = 16
DEFAULT_SEARCH_RADIUS = 8

_ANCHOR_RE = re.compile(r"^(\d+):([a-z]{3})(?::([a-z]{3}))?$")
_ANCHOR_TEXT_RE = re.compile(r"^(\d+:[a-z]{3}(?::[a-z]{3})?)→(.*)$", re.DOTALL)


def _encode(digest: bytes) -> str:
    return "".join(chr(97 + byte % 26) for byte in digest[:HASH_LEN])


def _normalize(text: str) -> str:
    return " ".join(text.split())


def split_lines(content: str) -> list[str]:
    """Split like the editor does: ``"a\\n"`` has two lines (the second empty)."""
    return content.split("\n")


def line_hash(text: str) -> str:
    """The {HASH_LEN}-letter hash of one line (whitespace-normalized)."""
    digest = hashlib.blake2b(_normalize(text).encode("utf-8"), digest_size=8).digest()
    return _encode(digest)


def chunk_hash(lines: list[str], index: int, chunk_size: int = CHUNK_SIZE) -> str:
    """The fingerprint of the chunk containing 0-based line ``index``.

    ``split_lines`` yields a trailing empty entry for content ending in a
    newline; that entry is a splitting artifact rather than a line on disk, so
    it is excluded from the final chunk. Readers (which stream real lines)
    and validators (which split the whole file) then hash the same text.
    """
    start = (index // chunk_size) * chunk_size
    window = lines[start : start + chunk_size]
    if (
        window
        and window[-1] == ""
        and start + len(window) == len(lines)
        and start + chunk_size >= len(lines)
    ):
        window = window[:-1]
    block = "\n".join(_normalize(line) for line in window)
    digest = hashlib.blake2b(block.encode("utf-8"), digest_size=8).digest()
    return _encode(digest)


@dataclass(frozen=True)
class Anchor:
    """One rendered anchor: 1-based line, line hash, optional chunk hash."""

    line: int
    line_hash: str
    chunk_hash: str | None = None

    def __str__(self) -> str:
        if self.chunk_hash:
            return f"{self.line}:{self.line_hash}:{self.chunk_hash}"
        return f"{self.line}:{self.line_hash}"


@dataclass(frozen=True)
class ParsedAnchor:
    raw: str
    line: int
    line_hash: str
    chunk_hash: str | None = None


def parse_anchor(raw: str) -> ParsedAnchor:
    """Parse ``LINE:hash[:chunk]``; raises ``ValueError`` on malformed text."""
    text = str(raw or "").strip()
    match = _ANCHOR_RE.match(text)
    if match is None:
        raise ValueError(
            f"malformed anchor {raw!r}: expected LINE:HASH:CHUNK "
            "(copy it from a read with anchors=true)"
        )
    line = int(match.group(1))
    if line < 1:
        raise ValueError(f"malformed anchor {raw!r}: line numbers start at 1")
    return ParsedAnchor(text, line, match.group(2), match.group(3))


def generate_anchors(
    lines: list[str], *, scheme: str = "chunk", chunk_size: int = CHUNK_SIZE
) -> list[Anchor]:
    """One anchor per line, in order."""
    use_chunk = scheme != "content"
    return [
        Anchor(
            line=index + 1,
            line_hash=line_hash(text),
            chunk_hash=chunk_hash(lines, index, chunk_size) if use_chunk else None,
        )
        for index, text in enumerate(lines)
    ]


def render_anchored(
    content: str,
    *,
    start_line: int = 1,
    end_line: int | None = None,
    scheme: str = "chunk",
    chunk_size: int = CHUNK_SIZE,
) -> str:
    """Render ``ANCHOR→CONTENT`` lines for the 1-based inclusive range."""
    lines = split_lines(content)
    anchors = generate_anchors(lines, scheme=scheme, chunk_size=chunk_size)
    first = max(1, start_line)
    last = len(lines) if end_line is None else min(end_line, len(lines))
    rendered = [
        f"{anchors[i]}→{lines[i]}" for i in range(first - 1, last) if i < len(lines)
    ]
    return "\n".join(rendered)


def render_anchors_for_lines(
    lines: list[str],
    first_line: int,
    chunk_size: int = CHUNK_SIZE,
    *,
    scheme: str = "chunk",
) -> list[str]:
    """Anchor strings for one chunk-sized block starting at 1-based ``first_line``.

    ``lines`` must be a complete chunk (aligned to the global chunk grid) so
    the chunk fingerprint matches the one :func:`validate_anchor` computes.
    """
    use_chunk = scheme != "content"
    ch = chunk_hash(lines, 0, chunk_size) if use_chunk and lines else None
    return [
        str(Anchor(first_line + index, line_hash(text), ch))
        for index, text in enumerate(lines)
    ]


def parse_anchored_line(text: str) -> tuple[str, str] | None:
    """Split one ``ANCHOR→CONTENT`` line into ``(anchor, content)``."""
    match = _ANCHOR_TEXT_RE.match(text)
    if match is None:
        return None
    return match.group(1), match.group(2)


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    reason: str = ""
    fresh_anchor: str | None = None


@dataclass(frozen=True)
class ShiftResult:
    status: str  # "found" | "ambiguous" | "not_found"
    line: int | None = None


def validate_anchor(
    parsed: ParsedAnchor,
    lines: list[str],
    *,
    scheme: str = "chunk",
    chunk_size: int = CHUNK_SIZE,
) -> ValidationResult:
    """Whether ``parsed`` still names the line it was minted for."""
    if parsed.line > len(lines):
        return ValidationResult(
            False, f"line {parsed.line} is past the end of the file"
        )
    index = parsed.line - 1
    if line_hash(lines[index]) != parsed.line_hash:
        return ValidationResult(False, f"line {parsed.line} changed")
    if scheme != "content":
        actual = chunk_hash(lines, index, chunk_size)
        if parsed.chunk_hash is None:
            return ValidationResult(
                False, f"anchor {parsed.raw!r} lacks the chunk fingerprint"
            )
        if actual != parsed.chunk_hash:
            return ValidationResult(
                False, f"the chunk around line {parsed.line} changed"
            )
    return ValidationResult(True)


def find_shifted(
    parsed: ParsedAnchor,
    lines: list[str],
    *,
    scheme: str = "chunk",
    chunk_size: int = CHUNK_SIZE,
    radius: int = DEFAULT_SEARCH_RADIUS,
) -> ShiftResult:
    """Look for the anchor's line nearby after an insertion/deletion shifted it.

    Matching here is by line hash only: an insertion/deletion changes the
    chunk composition by definition, so requiring the old chunk fingerprint
    would reject exactly the shifts this recovery exists for. A unique line
    hash within ``radius`` lines is reported as found; the caller then mints
    a fresh anchor with the current chunk fingerprint.
    """
    if parsed.line > len(lines):
        return ShiftResult("not_found")
    candidates: list[int] = []
    low = max(0, parsed.line - 1 - radius)
    high = min(len(lines), parsed.line - 1 + radius + 1)
    for index in range(low, high):
        if line_hash(lines[index]) == parsed.line_hash:
            candidates.append(index + 1)
    if len(candidates) == 1:
        return ShiftResult("found", candidates[0])
    if len(candidates) > 1:
        return ShiftResult("ambiguous")
    return ShiftResult("not_found")


@dataclass(frozen=True)
class AnchorEdit:
    """Replace the anchored line with ``content`` (``""`` deletes the line)."""

    anchor: str
    content: str


@dataclass
class ApplyResult:
    ok: bool
    content: str
    applied: int = 0
    error: str = ""
    fresh_anchors: list[str] = field(default_factory=list)


def _fresh_anchor_for(
    parsed: ParsedAnchor,
    lines: list[str],
    scheme: str,
    chunk_size: int,
) -> str | None:
    shifted = find_shifted(parsed, lines, scheme=scheme, chunk_size=chunk_size)
    if shifted.status != "found" or shifted.line is None:
        return None
    anchors = generate_anchors(lines, scheme=scheme, chunk_size=chunk_size)
    return str(anchors[shifted.line - 1])


def apply_edits(
    content: str,
    edits: Iterable[AnchorEdit],
    *,
    scheme: str = "chunk",
    chunk_size: int = CHUNK_SIZE,
) -> ApplyResult:
    """Apply all anchor edits atomically.

    Every anchor is validated against the *original* content before anything
    is written. If one is stale the whole batch is rejected (nothing changes)
    and ``fresh_anchors`` carries the anchor's new location when it can be
    found nearby, so the caller can retry without re-reading the file.
    """
    edit_list = list(edits)
    if not edit_list:
        return ApplyResult(False, content, error="No edits were provided.")
    lines = split_lines(content)
    accepted: list[tuple[ParsedAnchor, AnchorEdit]] = []
    errors: list[str] = []
    fresh: list[str] = []
    seen: set[int] = set()
    for edit in edit_list:
        try:
            anchor = parse_anchor(edit.anchor)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if anchor.line in seen:
            errors.append(
                f"duplicate edit for line {anchor.line}; combine the changes "
                "into one edit"
            )
            continue
        seen.add(anchor.line)
        verdict = validate_anchor(anchor, lines, scheme=scheme, chunk_size=chunk_size)
        if not verdict.ok:
            message = f"stale anchor {anchor.raw}: {verdict.reason}"
            replacement = _fresh_anchor_for(anchor, lines, scheme, chunk_size)
            if replacement is not None:
                message += f" (fresh anchor: {replacement})"
                fresh.append(replacement)
            errors.append(message)
            continue
        accepted.append((anchor, edit))
    if errors:
        return ApplyResult(
            False,
            content,
            error="Stale or invalid anchor(s); no edits were applied:\n- "
            + "\n- ".join(errors)
            + "\nRe-read with anchors=true or retry with the fresh anchors above.",
            fresh_anchors=fresh,
        )

    # Apply from the bottom up so earlier line numbers stay valid.
    for anchor, edit in sorted(accepted, key=lambda pair: pair[0].line, reverse=True):
        index = anchor.line - 1
        if edit.content == "":
            del lines[index]
        else:
            lines[index : index + 1] = edit.content.split("\n")
    return ApplyResult(True, "\n".join(lines), applied=len(accepted))


__all__ = [
    "CHUNK_SIZE",
    "DEFAULT_SEARCH_RADIUS",
    "HASH_LEN",
    "Anchor",
    "AnchorEdit",
    "ApplyResult",
    "ParsedAnchor",
    "ShiftResult",
    "ValidationResult",
    "apply_edits",
    "chunk_hash",
    "find_shifted",
    "generate_anchors",
    "line_hash",
    "parse_anchor",
    "parse_anchored_line",
    "render_anchored",
    "render_anchors_for_lines",
    "split_lines",
    "validate_anchor",
]
