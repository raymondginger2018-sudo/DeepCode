"""Evidence-preserving reduction of large diagnostic output.

The problem this solves
-----------------------
Shrinking a build log or test failure is normally done by a summarizer, and a
summarizer's output is unverifiable: it may quote a line that never existed,
invert a cause and an effect, or drop the one line that mattered. SoL-Pi's
Evidence-Preserving Reducer answers this by making the reduction *checkable*
rather than trusted — every retained line must appear verbatim in the source,
and every dropped line must be accounted for.

How the guarantee is made checkable
-----------------------------------
The reduction is not prose. It is a small line-oriented format, so a program
can validate it (the control/data separation rule: execution-critical output
shape is a typed object, not a prompt convention):

* ``# ...``                 — reducer commentary; free text, never verified.
* ``[omitted A..B]``        — an elision of original lines A..B, 1-based and
                              inclusive. The numbers are a **claim**, and the
                              claim is checked.
* anything else             — a retained line. It must appear verbatim in the
                              original, and retained lines must appear in
                              source order.

Verification then enforces five invariants, all of which a fabricated
reduction fails:

``V1`` verbatim — every retained line equals some original line exactly;
``V2`` order — matched original line numbers strictly increase (no reordering,
     which is how a summary silently swaps cause and effect);
``V3`` evidence — at least ``min_evidence`` lines are retained (a reduction
     that keeps nothing is a summary wearing a reduction's name);
``V4`` accounting — retained lines plus declared elision ranges add up to the
     original line count, so a line cannot be dropped without declaring it;
``V5`` elision sanity — declared ranges are ordered, disjoint and in bounds.

On any failure the reduction is **refused** and the caller keeps the original
text. Refusal is the safe outcome: the original is always still available (and,
when a pack store is supplied, archived under a handle the receipt names).

Everything here is deterministic and offline: the "intelligence" is an injected
callable. The verifier never trusts it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from core.agent_runtime.observation_pack import (
    ObservationPackStore,
    PackedObservation,
)

__all__ = [
    "ELISION_RE",
    "EvidencePreservingReducer",
    "EvidenceReceipt",
    "LogReduceProfile",
    "ParsedReduction",
    "ReductionOutcome",
    "describe_reduction_format",
    "parse_reduction",
    "reduce_log",
    "verify_reduction",
]

# ``[omitted 12..48]`` — 1-based inclusive. Kept terse because it appears once
# per dropped run and counts against the very budget this module protects.
ELISION_RE = re.compile(r"^\[omitted (\d+)\.\.(\d+)\]$")
_COMMENTARY_PREFIX = "#"
_FORMAT_MARKER = "[omitted A..B]"


def describe_reduction_format() -> str:
    """The format contract as text, for a reducer prompt or a tool description.

    Returned as a function rather than inlined at call sites so the *scheme*
    and its documentation cannot drift apart.
    """
    return (
        "Return the reduction as lines, using exactly this scheme:\n"
        f"  {_COMMENTARY_PREFIX} text      reducer commentary (free text)\n"
        f"  {_FORMAT_MARKER}    elision of original lines A..B (1-based, inclusive)\n"
        "  anything else   a line retained verbatim from the source\n"
        "Retained lines must appear in source order and must match the source "
        "exactly, character for character. Every original line must either be "
        "retained or covered by a declared elision."
    )


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParsedReduction:
    """The structural reading of a reduction (nothing verified yet)."""

    retained: tuple[str, ...]
    elisions: tuple[tuple[int, int], ...]
    commentary: tuple[str, ...]


def parse_reduction(text: str) -> ParsedReduction:
    """Split *text* into commentary, elisions and retained lines.

    Pure syntax. A malformed elision marker (``[omitted 5..2]``) is reported as
    a parse error rather than silently treated as a retained line, because a
    reducer that cannot count cannot be verified.
    """
    retained: list[str] = []
    elisions: list[tuple[int, int]] = []
    commentary: list[str] = []
    for line in text.split("\n"):
        if line.startswith(_COMMENTARY_PREFIX):
            commentary.append(line)
            continue
        match = ELISION_RE.match(line)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if end < start:
                raise ValueError(
                    f"malformed elision marker {line!r}: end must be >= start"
                )
            elisions.append((start, end))
            continue
        if line.startswith("[omitted"):
            raise ValueError(
                f"malformed elision marker {line!r}: expected {_FORMAT_MARKER}"
            )
        retained.append(line)
    return ParsedReduction(tuple(retained), tuple(elisions), tuple(commentary))


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EvidenceReceipt:
    """A verifiable record of what a reduction kept, dropped and claimed."""

    verified: bool
    retained_lines: tuple[int, ...] = ()
    elisions: tuple[tuple[int, int], ...] = ()
    commentary_lines: int = 0
    original_lines: int = 0
    failures: tuple[str, ...] = ()
    handle: str | None = None

    @property
    def retained_count(self) -> int:
        return len(self.retained_lines)

    @property
    def omitted_count(self) -> int:
        return sum(end - start + 1 for start, end in self.elisions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "retained_lines": list(self.retained_lines),
            "elisions": [list(pair) for pair in self.elisions],
            "commentary_lines": self.commentary_lines,
            "original_lines": self.original_lines,
            "retained_count": self.retained_count,
            "omitted_count": self.omitted_count,
            "failures": list(self.failures),
            "handle": self.handle,
        }


def _match_monotonically(
    retained: Sequence[str], original_lines: Sequence[str]
) -> tuple[list[int], tuple[str, ...]]:
    """Map each retained line to an increasing original line number.

    Greedy and deterministic: for each retained line take the *next* matching
    original line after the previous match. Greedy can fail to find a match
    that a smarter assignment would find, and that is deliberate — a reduction
    is only accepted when the straightforward reading of it also works, so the
    verification stays explainable.
    """
    matched: list[int] = []
    failures: list[str] = []
    cursor = 0
    for retained_line in retained:
        found = None
        for index in range(cursor, len(original_lines)):
            if original_lines[index] == retained_line:
                found = index
                break
        if found is None:
            preview = retained_line[:80]
            failures.append(
                f"V1 verbatim: retained line {preview!r} does not appear in the "
                "source after the previous retained line"
            )
            continue
        matched.append(found + 1)  # 1-based
        cursor = found + 1
    return matched, tuple(failures)


def verify_reduction(
    reduced_text: str,
    original_text: str,
    *,
    min_evidence: int = 1,
) -> EvidenceReceipt:
    """Check *reduced_text* against *original_text*; never raises on bad input.

    Returns a receipt whose ``verified`` flag is the conjunction of V1–V5. The
    caller is expected to act on ``verified`` and keep the original otherwise —
    this function does not decide, it reports.
    """
    original_lines = original_text.split("\n")
    total = len(original_lines)
    try:
        parsed = parse_reduction(reduced_text)
    except ValueError as exc:
        return EvidenceReceipt(
            verified=False,
            original_lines=total,
            failures=(f"V0 parse: {exc}",),
        )

    failures: list[str] = []
    matched, match_failures = _match_monotonically(parsed.retained, original_lines)
    failures.extend(match_failures)

    # V5: elision ranges ordered, disjoint, in bounds.
    previous_end = 0
    for start, end in parsed.elisions:
        if start < 1 or end > total:
            failures.append(
                f"V5 elision sanity: [{start}..{end}] is outside 1..{total}"
            )
        if start <= previous_end:
            failures.append(
                f"V5 elision sanity: [{start}..{end}] overlaps or is out of "
                f"order after line {previous_end}"
            )
        previous_end = max(previous_end, end)

    # V4: accounting — nothing may be dropped without being declared.
    accounted = len(parsed.retained) + sum(
        end - start + 1 for start, end in parsed.elisions
    )
    if accounted != total:
        failures.append(
            f"V4 accounting: {len(parsed.retained)} retained + "
            f"{accounted - len(parsed.retained)} declared omitted = {accounted} "
            f"lines, but the source has {total}"
        )

    # V3: a reduction must still contain evidence.
    if len(parsed.retained) < min_evidence:
        failures.append(
            f"V3 evidence: {len(parsed.retained)} retained lines < "
            f"min_evidence {min_evidence}"
        )

    return EvidenceReceipt(
        verified=not failures,
        retained_lines=tuple(matched),
        elisions=parsed.elisions,
        commentary_lines=len(parsed.commentary),
        original_lines=total,
        failures=tuple(failures),
    )


# --------------------------------------------------------------------------
# A deterministic reducer (the honest producer)
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LogReduceProfile:
    """Selection policy for :func:`reduce_log`.

    Explicit numbers and explicit regexes: the whole policy is inspectable, so
    "why did it drop that line" always has a mechanical answer. ``keep_patterns``
    is what makes the reduction useful rather than merely lossless — a build log
    is mostly progress noise, and the error lines are the point.
    """

    keep_patterns: tuple[str, ...] = (
        r"(?i)\berror\b",
        r"(?i)\bwarn(ing)?\b",
        r"(?i)\bfail(ed|ure)?\b",
        r"(?i)traceback",
        r"(?i)\bexception\b",
        r"(?i)^F[0-9]{4}",
        r"(?i)assert",
    )
    head_lines: int = 5
    tail_lines: int = 10
    max_evidence: int = 200
    emit_commentary: bool = True

    def __post_init__(self) -> None:
        if self.head_lines < 0 or self.tail_lines < 0:
            raise ValueError("head_lines and tail_lines must be non-negative")
        if self.max_evidence < 1:
            raise ValueError("max_evidence must be >= 1")

    def compiled(self) -> tuple[re.Pattern[str], ...]:
        return tuple(re.compile(pattern) for pattern in self.keep_patterns)


def _select_indices(lines: Sequence[str], profile: LogReduceProfile) -> list[int]:
    """Head + tail + every pattern match, capped at ``max_evidence``.

    The head is kept because it names the command and the tail because it holds
    the final verdict; matches fill the middle. The cap protects the token
    budget when a log is nothing but errors, and prefers matches over head/tail
    only once those are already included.
    """
    total = len(lines)
    head = set(range(min(profile.head_lines, total)))
    tail = set(range(max(0, total - profile.tail_lines), total))
    patterns = profile.compiled()
    matches = {
        index
        for index, line in enumerate(lines)
        if any(pattern.search(line) for pattern in patterns)
    }

    required = head | tail
    if len(required) > profile.max_evidence:
        # Degenerate profile vs. tiny cap: keep the head, then the tail.
        ordered_required = sorted(required)
        required = set(ordered_required[: profile.max_evidence])
        return sorted(required)

    budget = profile.max_evidence - len(required)
    middle = sorted(matches - required)
    return sorted(required | set(middle[:budget]))


def reduce_log(text: str, profile: LogReduceProfile | None = None) -> str:
    """Deterministically reduce a log to evidence plus declared elisions.

    This is the reference reducer: it is offline, free, and by construction
    satisfies V1–V5, which makes it the fixed point the verifier is tested
    against. An LLM reducer is expected to emit the same scheme (see
    :func:`describe_reduction_format`).

    Refuses — by returning *text* unchanged — when a source line would collide
    with the elision marker syntax, since that would make the accounting
    ambiguous. Returning the input means "no reduction", which is always safe.
    """
    profile = profile or LogReduceProfile()
    lines = text.split("\n")
    if any(ELISION_RE.match(line) or line.startswith("[omitted") for line in lines):
        return text

    keep = set(_select_indices(lines, profile))
    if not keep or len(keep) >= len(lines):
        return text  # nothing to drop: a "reduction" that shrinks nothing

    out: list[str] = []
    if profile.emit_commentary:
        out.append(
            f"# reduced: kept {len(keep)}/{len(lines)} lines "
            f"(head {profile.head_lines}, tail {profile.tail_lines}, "
            f"{len(profile.keep_patterns)} patterns)"
        )

    run_start: int | None = None
    for index in range(len(lines)):
        if index in keep:
            if run_start is not None:
                out.append(f"[omitted {run_start + 1}..{index}]")
                run_start = None
            out.append(lines[index])
        elif run_start is None:
            run_start = index
    if run_start is not None:
        out.append(f"[omitted {run_start + 1}..{len(lines)}]")
    return "\n".join(out)


# --------------------------------------------------------------------------
# The reducer facade
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReductionOutcome:
    """What the caller should use, plus why.

    ``text`` is always safe to send: it is the verified reduction when one was
    accepted, and the untouched original otherwise. ``activated`` records
    whether the mechanism actually fired, which is what the paired
    capability/efficiency ledger needs (``M15``) — a run where every reduction
    was refused must not be credited with a saving.
    """

    text: str
    accepted: bool
    activated: bool
    original_chars: int
    reduced_chars: int
    receipt: EvidenceReceipt
    reasons: tuple[str, ...] = ()
    packed: PackedObservation | None = None

    @property
    def savings_fraction(self) -> float:
        if self.original_chars <= 0:
            return 0.0
        return (self.original_chars - self.reduced_chars) / self.original_chars

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "activated": self.activated,
            "original_chars": self.original_chars,
            "reduced_chars": self.reduced_chars,
            "savings_fraction": round(self.savings_fraction, 6),
            "reasons": list(self.reasons),
            "receipt": self.receipt.to_dict(),
            "handle": self.packed.handle if self.packed else None,
        }


@dataclass
class EvidencePreservingReducer:
    """Reduce diagnostic text, or fall back to it unchanged.

    ``reducer`` is the injected intelligence (offline by default). It may be
    anything callable from text to text — including a model call — and its
    output is never trusted: it is verified, and a failed verification means
    the original is used.

    ``store`` is optional. When present the original is archived first so the
    receipt can name a handle, which means even a refused reduction leaves the
    full evidence recallable through ``obs_recall``.
    """

    profile: LogReduceProfile = field(default_factory=LogReduceProfile)
    store: ObservationPackStore | None = None
    reducer: Callable[[str], str] | None = None
    min_evidence: int = 1
    min_savings_fraction: float = 0.0

    def reduce(
        self,
        text: str,
        *,
        source: str = "diagnostic_log",
        force_pack: bool = False,
    ) -> ReductionOutcome:
        """Return the reduction outcome for *text* (never raises on bad input)."""
        if not isinstance(text, str) or not text:
            raise ValueError("reduce() requires non-empty text")

        reasons: list[str] = []
        packed: PackedObservation | None = None
        if self.store is not None:
            packed = self.store.pack(text, source=source, force=force_pack)
            if packed is not None:
                reasons.append(f"original archived as {packed.handle}")
            else:
                reasons.append(
                    "original not archived (gate declined or store unwritable)"
                )

        # A single line of text has no internal redundancy to exploit.
        if "\n" not in text:
            return self._refuse(
                text, reasons, packed, "single-line input: no elision possible"
            )

        produced, error = self._produce(text)
        if error:
            return self._refuse(text, reasons, packed, f"reducer raised: {error}")
        if produced is None:
            return self._refuse(text, reasons, packed, "reducer returned no output")
        if produced == text:
            return self._refuse(
                text, reasons, packed, "reducer declined or found nothing to omit"
            )

        receipt = verify_reduction(produced, text, min_evidence=self.min_evidence)
        if not receipt.verified:
            reasons.extend(receipt.failures)
            return self._refuse(text, reasons, packed, "reduction failed verification")

        savings = (len(text) - len(produced)) / len(text)
        if savings < self.min_savings_fraction:
            return self._refuse(
                text,
                reasons,
                packed,
                f"savings {savings:.1%} below min_savings_fraction "
                f"{self.min_savings_fraction:.1%}",
            )

        reasons.append(
            f"verified: kept {receipt.retained_count} lines, declared "
            f"{receipt.omitted_count} omitted, saving {savings:.1%}"
        )
        if packed is not None:
            receipt = EvidenceReceipt(
                verified=receipt.verified,
                retained_lines=receipt.retained_lines,
                elisions=receipt.elisions,
                commentary_lines=receipt.commentary_lines,
                original_lines=receipt.original_lines,
                failures=receipt.failures,
                handle=packed.handle,
            )
        return ReductionOutcome(
            text=produced,
            accepted=True,
            activated=True,
            original_chars=len(text),
            reduced_chars=len(produced),
            receipt=receipt,
            reasons=tuple(reasons),
            packed=packed,
        )

    def _produce(self, text: str) -> tuple[str | None, str]:
        """Run the injected reducer; return (output, error).

        A raised exception is returned as data rather than propagated: a broken
        reducer must cost the reduction, not the turn.
        """
        reducer = self.reducer
        if reducer is None:
            return reduce_log(text, self.profile), ""
        try:
            value = reducer(text)
        except Exception as exc:  # noqa: BLE001 - an injected reducer may fail
            return None, f"{exc!s}"
        if not isinstance(value, str):
            return None, f"reducer returned {type(value).__name__}, expected str"
        return value, ""

    def _refuse(
        self,
        text: str,
        reasons: list[str],
        packed: PackedObservation | None,
        why: str,
    ) -> ReductionOutcome:
        receipt = EvidenceReceipt(
            verified=False,
            failures=(why,),
            handle=packed.handle if packed else None,
        )
        return ReductionOutcome(
            text=text,
            accepted=False,
            activated=False,
            original_chars=len(text),
            reduced_chars=len(text),
            receipt=receipt,
            reasons=tuple([*reasons, f"refused: {why}"]),
            packed=packed,
        )
