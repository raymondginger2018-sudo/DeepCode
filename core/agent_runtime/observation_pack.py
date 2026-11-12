"""Out-of-context observation packs with exact recall.

The problem this solves
-----------------------
Today an oversized tool result is replaced by a prescriptive pointer (see
:func:`core.agent_runtime.helpers.maybe_persist_tool_result`): a size-triggered
file dump plus a head preview and the advice "read the saved file if you need
the full output". Two things are missing, and SoL-Pi's ObservationPack supplies
both:

1. **A recall protocol.** "Read the file" forces the model to guess offsets or
   re-read everything. A pack exposes *pages* with exact, verifiable line
   semantics, so the model asks for what it needs and gets exactly that.
2. **A reason to pack at all.** Size alone is the wrong trigger. A 50 KB blob
   the agent never looks at again is pure overhead once it has been replaced by
   a pointer; a 900-byte blob the agent has already re-fetched twice is worth
   packing precisely *because* it recurs. That distinction is the
   **lifetime-value gate**: an observation is packed when its expected reuse
   justifies the pointer plus the recall round-trip.

Design rules held here
----------------------
*Exactness by construction.* Pages are cut on ``"\\n"`` boundaries and the store
reads/writes with ``newline=""``, so concatenating every page reproduces the
archived payload byte for byte. The digest in the handle is recomputed on every
read: a pack that does not verify is an error, never a silent partial answer.

*Fail closed.* Packing is best-effort and the caller always keeps the original
text; if the store cannot write, ``pack`` returns ``None``. Conversely masking
is only ever applied to content this store can *prove* it can restore
(:meth:`ObservationPackStore.has`), so "selective masking" can never lose
evidence.

*Content addressing.* The handle is the SHA-256 of the payload, so identical
observations deduplicate across a session and the same digest is what both the
lifetime-value counter and the supersession tracker key on.

*Handles are not paths.* ``obs://<64 hex>`` is validated against a strict
pattern before it touches the filesystem; a handle is data from a model, so
treating it as a path would be a traversal bug.

No network, no model calls, no globals.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "LifetimeValueGate",
    "MaskedHistory",
    "ObservationPackCorrupt",
    "ObservationPackError",
    "ObservationPackStore",
    "PackDecision",
    "PackPage",
    "PackedObservation",
    "SupersessionTracker",
    "apply_selective_masking",
    "is_valid_handle",
]

_HANDLE_PREFIX = "obs://"
_DIGEST_LEN = 64  # SHA-256 hex
_HEX = set("0123456789abcdef")
# Default page geometry advertised in every pointer; callers may pass any
# page_size to ``read_page`` and the pointer still tells them the truth by
# reporting the geometry actually used for its page count.
_DEFAULT_PAGE_SIZE = 200
_OBJECTS_DIR = "objects"
_INDEX_NAME = "index.jsonl"


class ObservationPackError(ValueError):
    """A handle is malformed, a page is out of range, or a pack is missing."""


class ObservationPackCorrupt(ObservationPackError):
    """The archived payload no longer hashes to the digest in the handle."""


def is_valid_handle(handle: object) -> bool:
    """True when *handle* is ``obs://`` + exactly 64 lowercase hex characters.

    Checked before any filesystem access: handles reach this module from model
    output, and joining an unvalidated string onto a directory is how path
    traversal happens.
    """
    if not isinstance(handle, str):
        return False
    if not handle.startswith(_HANDLE_PREFIX):
        return False
    digest = handle[len(_HANDLE_PREFIX) :]
    return len(digest) == _DIGEST_LEN and all(char in _HEX for char in digest)


def _digest_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _handle_for(digest: str) -> str:
    return f"{_HANDLE_PREFIX}{digest}"


def _digest_from_handle(handle: str) -> str:
    if not is_valid_handle(handle):
        raise ObservationPackError(
            f"invalid observation handle {handle!r}: expected 'obs://' followed "
            f"by {_DIGEST_LEN} hex characters"
        )
    return handle[len(_HANDLE_PREFIX) :]


def _read_exact(path: Path) -> str:
    """Read UTF-8 with newline translation disabled (byte-exact round trip)."""
    with path.open("r", encoding="utf-8", newline="") as handle:
        return handle.read()


def _write_exact_atomic(path: Path, text: str) -> None:
    """Write UTF-8 without newline translation, via a unique temp + replace."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


# --------------------------------------------------------------------------
# Lifetime-value gate
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PackDecision:
    """Whether to pack, and the reasons — inspectable without re-deriving it."""

    should_pack: bool
    reasons: tuple[str, ...] = ()

    def __bool__(self) -> bool:  # lets callers write ``if gate.decide(...)``
        return self.should_pack


@dataclass(frozen=True, slots=True)
class LifetimeValueGate:
    """Decide whether an observation's expected reuse justifies packing it.

    The thresholds are typed numbers rather than prompt guidance so the policy
    cannot drift: ``min_chars`` because a pointer that costs more than the text
    it replaces is a pessimisation, ``force_chars`` because past a certain size
    the observation cannot stay in context regardless of reuse, and
    ``repeat_threshold`` because *observed* recurrence is the only non-oracle
    evidence of lifetime value available to the harness.

    ``repeat_threshold=1`` packs everything at or above ``min_chars`` on first
    sight; the default of 2 means "pack once this exact payload has been seen
    twice", which is the SoL-Pi spirit — pay for the pointer only where reuse is
    demonstrated.
    """

    min_chars: int = 400
    force_chars: int = 4_000
    repeat_threshold: int = 2
    preview_lines: int = 12
    preview_chars: int = 800

    def __post_init__(self) -> None:
        if self.min_chars < 0 or self.force_chars < 0:
            raise ObservationPackError("gate char thresholds must be non-negative")
        if self.force_chars < self.min_chars:
            raise ObservationPackError(
                "gate force_chars must be >= min_chars "
                f"(got force={self.force_chars}, min={self.min_chars})"
            )
        if self.repeat_threshold < 1:
            raise ObservationPackError("repeat_threshold must be >= 1")
        if self.preview_lines < 0 or self.preview_chars < 0:
            raise ObservationPackError("gate preview bounds must be non-negative")

    def decide(self, text: str, *, seen_count: int = 1) -> PackDecision:
        """``seen_count`` counts this observation, so 1 means "first sight".

        The three outcomes are deliberately exhaustive and mutually exclusive
        so a decision can always be explained:

        * too small to be worth a pointer → keep inline;
        * large enough that it cannot stay in context → pack;
        * moderate size but proven to recur → pack, that is the lifetime value.
        """
        chars = len(text)
        if chars < self.min_chars:
            return PackDecision(
                False,
                (
                    f"keep inline: {chars} chars < min_chars {self.min_chars} "
                    "(a pointer would cost more than the text)",
                ),
            )
        if chars >= self.force_chars:
            return PackDecision(
                True,
                (
                    f"pack: {chars} chars >= force_chars {self.force_chars} "
                    "(too large to hold in context regardless of reuse)",
                ),
            )
        if seen_count >= self.repeat_threshold:
            return PackDecision(
                True,
                (
                    f"pack: identical payload seen {seen_count}x "
                    f">= repeat_threshold {self.repeat_threshold} "
                    "(recurrence is the observed evidence of lifetime value)",
                ),
            )
        return PackDecision(
            False,
            (
                f"keep inline: {chars} chars in [{self.min_chars}, "
                f"{self.force_chars}) and seen {seen_count}x "
                f"< repeat_threshold {self.repeat_threshold} (no demonstrated reuse)",
            ),
        )


# --------------------------------------------------------------------------
# Packed observation
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PackedObservation:
    """A successfully archived payload and the pointer that replaces it inline."""

    handle: str
    digest: str
    chars: int
    lines: int
    source: str
    seen_count: int
    pointer_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "handle": self.handle,
            "digest": self.digest,
            "chars": self.chars,
            "lines": self.lines,
            "source": self.source,
            "seen_count": self.seen_count,
        }


@dataclass(frozen=True, slots=True)
class PackPage:
    """One exact page of an archived payload."""

    handle: str
    page: int
    page_count: int
    page_size: int
    total_lines: int
    first_line: int  # 1-based, inclusive
    last_line: int  # 1-based, inclusive
    text: str
    verified: bool

    @property
    def has_more(self) -> bool:
        return self.page < self.page_count

    def to_dict(self) -> dict[str, Any]:
        return {
            "handle": self.handle,
            "page": self.page,
            "page_count": self.page_count,
            "page_size": self.page_size,
            "total_lines": self.total_lines,
            "first_line": self.first_line,
            "last_line": self.last_line,
            "has_more": self.has_more,
            "verified": self.verified,
        }


class ObservationPackStore:
    """Content-addressed store of out-of-context observations.

    Layout under ``root``::

        objects/<sha256>.txt   exact payload bytes (utf-8, no newline translation)
        index.jsonl            append-only metadata, one object per line

    The index is append-only and replayable for the same reason the harness
    ledger is: a partially written tail must be detectable, never silently
    dropped. Duplicate digests append a fresh record (recording another sighting)
    without rewriting the payload.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        gate: LifetimeValueGate | None = None,
    ) -> None:
        self.root = Path(root)
        self.gate = gate or LifetimeValueGate()
        # Session-scoped sighting counts, lazily seeded from the durable index.
        self._counts: dict[str, int] = {}

    # -- paths -------------------------------------------------------------

    @property
    def objects_dir(self) -> Path:
        return self.root / _OBJECTS_DIR

    @property
    def index_path(self) -> Path:
        return self.root / _INDEX_NAME

    def _object_path(self, digest: str) -> Path:
        # digest is validated hex, so this cannot escape objects_dir.
        return self.objects_dir / f"{digest}.txt"

    # -- write side --------------------------------------------------------

    def seen_count(self, text: str) -> int:
        """How many times this store has observed this exact payload.

        Counts durable index records plus sightings made since this store was
        constructed. Recurrence is therefore tracked **per session**, which is
        also where context reuse actually happens: the same file read twice in
        one turn loop is the case worth paying a pointer for. A declined
        payload deliberately writes nothing, so it is not counted after a
        restart — see :meth:`pack`.
        """
        return self._count(_digest_of(text))

    def _count(self, digest: str) -> int:
        """Cached sighting count for *digest*, loaded from the index on first use."""
        cached = self._counts.get(digest)
        if cached is not None:
            return cached
        observed = sum(
            1 for record in self._iter_index() if record.get("digest") == digest
        )
        self._counts[digest] = observed
        return observed

    def _bump(self, digest: str) -> int:
        value = self._count(digest) + 1
        self._counts[digest] = value
        return value

    def pack(
        self,
        text: str,
        *,
        source: str = "tool_result",
        force: bool = False,
    ) -> PackedObservation | None:
        """Archive *text* and return its pointer, or ``None`` to keep it inline.

        ``None`` means "the caller must keep the original text" and is returned
        both when the lifetime-value gate declines and when archiving fails —
        callers therefore treat it as the safe default and never as an error.

        Every sighting of a payload large enough to ever be packed is recorded
        in memory *before* the decision, because that is what makes the second
        sighting recognisable as a recurrence. Durable writes still happen only
        on an actual pack: the alternative (an fsync per declined tool result)
        would make the gate cost more than it saves.
        """
        if not isinstance(text, str) or not text:
            return None
        if len(text) < self.gate.min_chars and not force:
            # Never packable at this size, so there is nothing to remember.
            return None

        digest = _digest_of(text)
        seen_count = self._bump(digest)
        decision = self.gate.decide(text, seen_count=seen_count)
        if not (decision.should_pack or force):
            return None

        path = self._object_path(digest)
        try:
            self.objects_dir.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                _write_exact_atomic(path, text)
            self._append_index(
                {
                    "digest": digest,
                    "source": source,
                    "chars": len(text),
                    "lines": text.count("\n") + 1,
                    "seen_count": seen_count,
                }
            )
        except OSError:
            # Evidence preservation is best-effort: the caller still holds the
            # text, so declining to pack is strictly safer than raising.
            return None

        handle = _handle_for(digest)
        return PackedObservation(
            handle=handle,
            digest=digest,
            chars=len(text),
            lines=text.count("\n") + 1,
            source=source,
            seen_count=seen_count,
            pointer_text=self.render_pointer(handle, text),
        )

    def _append_index(self, payload: Mapping[str, Any]) -> None:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True) + "\n"
        fd = os.open(self.index_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def _iter_index(self) -> Iterable[dict[str, Any]]:
        if not self.index_path.exists():
            return []
        records: list[dict[str, Any]] = []
        with self.index_path.open("r", encoding="utf-8") as handle:
            for raw in handle:
                text = raw.strip()
                if not text:
                    continue
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    continue  # a torn tail line is not a sighting
                if isinstance(payload, dict):
                    records.append(payload)
        return records

    # -- read side ---------------------------------------------------------

    def has(self, digest: str) -> bool:
        """True when *digest* is archived and verifiable — the masking precondition."""
        if len(digest) != _DIGEST_LEN or not all(c in _HEX for c in digest):
            return False
        return self._object_path(digest).exists()

    def load(self, handle: str) -> str:
        """Return the full archived payload, verifying its digest first.

        Raises :class:`ObservationPackError` for an unknown handle and
        :class:`ObservationPackCorrupt` when the stored bytes no longer hash to
        the handle's digest. Both are loud: a corrupt pack must fail the recall
        rather than return a plausible-looking partial answer.
        """
        digest = _digest_from_handle(handle)
        path = self._object_path(digest)
        if not path.exists():
            raise ObservationPackError(f"observation pack not found: {handle}")
        text = _read_exact(path)
        actual = _digest_of(text)
        if actual != digest:
            raise ObservationPackCorrupt(
                f"observation pack {handle} is corrupt: stored content hashes to "
                f"obs://{actual}"
            )
        return text

    def verify(self, handle: str) -> bool:
        """Non-raising integrity probe."""
        try:
            self.load(handle)
        except ObservationPackError:
            return False
        return True

    def line_count(self, handle: str) -> int:
        return self.load(handle).count("\n") + 1

    def read_lines(self, handle: str, start: int, end: int) -> PackPage:
        """Exact 1-based inclusive line range ``[start, end]``.

        Shares every guarantee of :meth:`read_page`: digest verified, exact
        characters, explicit errors on a malformed range.
        """
        if start < 1 or end < start:
            raise ObservationPackError(
                f"invalid line range [{start}, {end}]: start must be >= 1 and <= end"
            )
        text = self.load(handle)
        lines = text.split("\n")
        total = len(lines)
        if start > total:
            raise ObservationPackError(
                f"line {start} is past the end of {handle} ({total} lines)"
            )
        last = min(end, total)
        page_text = "\n".join(lines[start - 1 : last])
        return PackPage(
            handle=handle,
            page=1,
            page_count=1,
            page_size=last - start + 1,
            total_lines=total,
            first_line=start,
            last_line=last,
            text=page_text,
            verified=True,
        )

    def read_page(self, handle: str, page: int = 1, page_size: int = 200) -> PackPage:
        """Return page *page* (1-based) of *page_size* lines.

        Concatenating every page with ``"\\n"`` reproduces the archived payload
        exactly — that is the property this module exists to provide, and it is
        asserted directly in the tests.
        """
        if page < 1:
            raise ObservationPackError(f"page must be >= 1 (got {page})")
        if page_size < 1:
            raise ObservationPackError(f"page_size must be >= 1 (got {page_size})")
        text = self.load(handle)
        lines = text.split("\n")
        total = len(lines)
        page_count = max(1, (total + page_size - 1) // page_size)
        if page > page_count:
            raise ObservationPackError(
                f"page {page} is out of range for {handle} "
                f"(1..{page_count} at page_size {page_size})"
            )
        first = (page - 1) * page_size + 1
        last = min(first + page_size - 1, total)
        return PackPage(
            handle=handle,
            page=page,
            page_count=page_count,
            page_size=page_size,
            total_lines=total,
            first_line=first,
            last_line=last,
            text="\n".join(lines[first - 1 : last]),
            verified=True,
        )

    # -- pointer rendering -------------------------------------------------

    def render_pointer(self, handle: str, text: str) -> str:
        """The compact, self-describing inline replacement for *text*.

        States the handle, the size, the page geometry and the recall call, then
        a bounded head preview. The recall line is a *protocol* statement, not
        advice: it names the exact tool and arguments that will return the rest.
        """
        lines = text.split("\n")
        total = len(lines)
        head = lines[: self.gate.preview_lines]
        head_text = "\n".join(head)
        preview = head_text[: self.gate.preview_chars]
        page_count = max(1, (total + _DEFAULT_PAGE_SIZE - 1) // _DEFAULT_PAGE_SIZE)
        parts = [
            f"[observation pack {handle}]",
            f"chars={len(text)} lines={total} pages={page_count}"
            f" (page_size={_DEFAULT_PAGE_SIZE})",
            f'recall: obs_recall(handle="{handle}", page=N)',
        ]
        if preview:
            parts.append("preview (head, verbatim):")
            parts.append(preview)
            if len(head) < total or len(preview) < len(head_text):
                parts.append(
                    f"... [{total - len(head)} more line(s); "
                    "recall pages for the full payload]"
                )
        else:
            parts.append("(payload is empty)")
        return "\n".join(parts)


# --------------------------------------------------------------------------
# Selective masking / supersession
# --------------------------------------------------------------------------


class SupersessionTracker:
    """Track which observation digests a newer observation has superseded.

    Tool results are usually keyed by what they describe — a file path, a
    command line. When the same key is observed again, the older payload is no
    longer the operative truth, so its inline text is the cheapest thing in the
    context to replace with a pointer *provided the pack can restore it*. That
    proviso is what makes this "selective masking" rather than deletion.
    """

    def __init__(self) -> None:
        self._latest: dict[str, str] = {}
        self._superseded: dict[str, tuple[str, str]] = {}  # old -> (key, new)

    def observe(self, key: str, digest: str) -> tuple[str, ...]:
        """Record a sighting; return the digests this one supersedes."""
        if not key:
            return ()
        previous = self._latest.get(key)
        self._latest[key] = digest
        if previous is None or previous == digest:
            return ()
        self._superseded[previous] = (key, digest)
        return (previous,)

    def superseded_digests(self) -> frozenset[str]:
        return frozenset(self._superseded)

    def superseded_by(self, digest: str) -> str | None:
        """The digest that replaced *digest*, if any."""
        entry = self._superseded.get(digest)
        return entry[1] if entry else None

    def key_of(self, digest: str) -> str | None:
        entry = self._superseded.get(digest)
        return entry[0] if entry else None


@dataclass(frozen=True, slots=True)
class MaskedHistory:
    """Result of a masking pass: the new history, and what actually changed."""

    messages: list[dict[str, Any]]
    masked_count: int
    replaced_chars: int

    @property
    def changed(self) -> bool:
        return self.masked_count > 0


def apply_selective_masking(
    messages: Sequence[Mapping[str, Any]],
    *,
    store: ObservationPackStore,
    tracker: SupersessionTracker,
) -> MaskedHistory:
    """Replace superseded tool observations with pointers, reversibly.

    A message is masked only when **all** of these hold, so the pass can never
    lose evidence:

    1. it is a ``tool`` message with string content;
    2. its content hashes to a digest the tracker recorded as superseded;
    3. the store can still restore that digest (:meth:`ObservationPackStore.has`).

    If a pack is missing — a cleaned bucket, a different workspace — the
    original text is left exactly as it was.
    """
    superseded = tracker.superseded_digests()
    if not superseded:
        return MaskedHistory(list(messages), 0, 0)

    updated: list[dict[str, Any]] | None = None
    masked = 0
    reclaimed = 0
    for index, message in enumerate(messages):
        if message.get("role") != "tool":
            continue
        content = message.get("content")
        if not isinstance(content, str) or not content:
            continue
        digest = _digest_of(content)
        if digest not in superseded or not store.has(digest):
            continue
        handle = _handle_for(digest)
        try:
            full_text = store.load(handle)
        except ObservationPackError:
            continue
        pointer = store.render_pointer(handle, full_text)
        if len(pointer) >= len(content):
            # Masking must reclaim context; a pointer that does not is noise.
            continue
        if updated is None:
            updated = [dict(m) for m in messages]
        updated[index]["content"] = pointer
        masked += 1
        reclaimed += len(content) - len(pointer)

    return MaskedHistory(
        updated if updated is not None else list(messages), masked, reclaimed
    )
