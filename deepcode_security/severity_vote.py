"""Blind multi-reviewer severity vote with deterministic tally rules.

Borrowed (Apache-2.0) from ``openai/codex-security``:
``sdk/typescript/src/severity-review.ts`` and
``sdk/typescript/docs/classify-severity-records.md``.

Rules ported:
  * three independent reviews by default; reviewers receive no tools, no
    source and must not see the existing severity;
  * the most common level wins; ties go to the *higher* severity;
  * an ``excluded`` vote loses a tie to any assessed severity;
  * records mode binds each output to the exact input hash and rubric hash and
    never rewrites the original finding.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

LEVELS: tuple[str, ...] = ("informational", "low", "medium", "high", "critical")
LEVEL_RANK = {name: index for index, name in enumerate(LEVELS)}
EXCLUDED = "excluded"
DEFAULT_REVIEWERS = 3

_ALIASES = {
    "info": "informational",
    "informative": "informational",
    "none": EXCLUDED,
    "not_applicable": EXCLUDED,
    "n/a": EXCLUDED,
    "na": EXCLUDED,
}

# Fields that would anchor a reviewer on the prior classification.
_ANCHOR_FIELDS = frozenset(
    {"severity", "severity_score", "severity_rationale", "risk", "rating", "cvss"}
)


def _canonical(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_level(value: Any) -> str | None:
    raw = str(value or "").strip().lower()
    raw = _ALIASES.get(raw, raw)
    if raw in LEVELS or raw == EXCLUDED:
        return raw
    return None


def build_reviewer_brief(
    candidate_facts: Mapping[str, Any], *, rubric: str = ""
) -> dict[str, Any]:
    """Input contract for one blind reviewer: facts + rubric, no prior severity."""

    facts = {
        k: v
        for k, v in dict(candidate_facts or {}).items()
        if k.lower() not in _ANCHOR_FIELDS
    }
    return {
        "facts": facts,
        "rubric": str(rubric or ""),
        "tools_allowed": False,
        "source_allowed": False,
        "instruction": (
            "Classify the severity from the facts and rubric only. Do not use tools or "
            "read source. Answer one level ("
            + ", ".join((*LEVELS, EXCLUDED))
            + ") with a short reason."
        ),
    }


def tally_votes(votes: Sequence[Any], *, allow_excluded: bool = True) -> dict[str, Any]:
    """Deterministic tally: mode wins, ties go higher, excluded loses ties."""

    counts: dict[str, int] = {}
    invalid: list[str] = []
    total = 0
    for vote in votes:
        level = normalize_level(vote)
        if level is None:
            invalid.append(str(vote))
            continue
        if level == EXCLUDED and not allow_excluded:
            invalid.append(str(vote))
            continue
        counts[level] = counts.get(level, 0) + 1
        total += 1
    if total == 0:
        return {
            "level": None,
            "counts": counts,
            "agreement": 0.0,
            "unanimous": False,
            "assessed_votes": 0,
            "invalid": invalid,
        }
    assessed = {k: v for k, v in counts.items() if k != EXCLUDED}
    pool = assessed or counts
    top = max(pool.values())
    candidates = [level for level, count in pool.items() if count == top]
    # Ties: higher severity wins; "excluded" never beats an assessed level.
    level = max(candidates, key=lambda lv: LEVEL_RANK.get(lv, -1))
    assessed_total = sum(assessed.values())
    return {
        "level": level,
        "counts": counts,
        "agreement": round(counts[level] / total, 4) if total else 0.0,
        "unanimous": total > 0 and counts[level] == total,
        "assessed_votes": assessed_total,
        "invalid": invalid,
    }


def review_record(
    candidate_facts: Mapping[str, Any],
    votes: Sequence[Any],
    *,
    rubric: str = "",
    finding_id: str = "",
) -> dict[str, Any]:
    """One records-mode entry bound to its input and rubric hashes."""

    result = tally_votes(votes)
    input_hash = _hash(_canonical(dict(candidate_facts or {})))
    rubric_hash = _hash(str(rubric or ""))
    return {
        "finding_id": str(finding_id),
        "votes": [normalize_level(v) or str(v) for v in votes],
        "result": result,
        "input_hash": input_hash,
        "rubric_hash": rubric_hash,
        "binding": _hash(f"{input_hash}|{rubric_hash}|{_canonical(result['counts'])}"),
    }


def verify_record_binding(
    record: Mapping[str, Any],
    candidate_facts: Mapping[str, Any],
    *,
    rubric: str = "",
) -> bool:
    """A record is current only when input and rubric hashes still match."""

    if _hash(_canonical(dict(candidate_facts or {}))) != record.get("input_hash"):
        return False
    if _hash(str(rubric or "")) != record.get("rubric_hash"):
        return False
    result = tally_votes(record.get("votes") or [])
    expected = _hash(
        f"{record.get('input_hash')}|{record.get('rubric_hash')}|{_canonical(result['counts'])}"
    )
    return record.get("binding") == expected


def needs_more_reviewers(
    votes: Iterable[Any], *, minimum: int = DEFAULT_REVIEWERS
) -> bool:
    return len(list(votes)) < minimum


__all__ = [
    "DEFAULT_REVIEWERS",
    "EXCLUDED",
    "LEVELS",
    "LEVEL_RANK",
    "build_reviewer_brief",
    "needs_more_reviewers",
    "normalize_level",
    "review_record",
    "tally_votes",
    "verify_record_binding",
]
