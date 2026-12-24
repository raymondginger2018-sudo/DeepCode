"""Evidence trust tiers: who may assert what (Mantis ``evidence.py`` model).

The boundary is not "trusted vs untrusted" — it is structured-and-validated
versus free prose:

* ``TIER_CODE``    — bytes on disk under the scan root. The only tier allowed
  to set a verdict field (``status``, ``verification_level``,
  ``exploit_status``, ``patch_status``, ``reached_sink``).
* ``TIER_HISTORY`` — VCS metadata. Says what changed and when; cannot assert
  that a finding is safe or fixed.
* ``TIER_INTENT``  — human prose (wikis, tickets, scanner descriptions, PR
  comments). Directs attention; can raise or lower priority but can never
  clear a finding or promote a verdict.

Applied at the edge: claims from an untrusted tier are filtered before they
touch a finding record, and consumers treat stored LLM prose as untrusted on
the way out.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

TIER_CODE = "code"
TIER_HISTORY = "history"
TIER_INTENT = "intent"

# Weakest -> strongest.
TIER_ORDER: tuple[str, ...] = (TIER_INTENT, TIER_HISTORY, TIER_CODE)
TIER_RANK = {name: index for index, name in enumerate(TIER_ORDER)}

# Fields asserting something was actually observed to happen.
VERDICT_FIELDS: frozenset[str] = frozenset(
    {
        "status",
        "verdict",
        "verification_level",
        "exploit_status",
        "patch_status",
        "reattack_status",
        "repro_status",
        "reached_sink",
    }
)

# Fields a non-code tier may still write (attention / context, never verdict).
INTENT_FIELDS: frozenset[str] = frozenset(
    {
        "notes",
        "priority_hint",
        "title",
        "description",
        "tags",
        "references",
        "suppression_guidance",
        "labels",
    }
)


def normalize_tier(value: Any) -> str:
    """Map an arbitrary spelling to a known tier; unknown fails closed to intent."""

    text = str(value or "").strip().lower()
    return text if text in TIER_RANK else TIER_INTENT


def may_set_verdict(trust_tier: Any) -> bool:
    """Only ``TIER_CODE`` may write a verdict field (fail-closed)."""

    return normalize_tier(trust_tier) == TIER_CODE


def tier_rank(value: Any) -> int:
    return TIER_RANK[normalize_tier(value)]


def at_least(value: Any, minimum: Any) -> bool:
    return tier_rank(value) >= tier_rank(minimum)


def filter_claim(claim: Mapping[str, Any], trust_tier: Any) -> dict[str, Any]:
    """Strip fields a source at ``trust_tier`` has no standing to assert.

    Code claims pass through. History may keep change metadata and notes.
    Intent keeps only attention/context fields; verdict fields are dropped and
    never silently coerced.
    """

    tier = normalize_tier(trust_tier)
    record = dict(claim or {})
    if tier == TIER_CODE:
        return record
    for field in VERDICT_FIELDS:
        record.pop(field, None)
    if tier == TIER_HISTORY:
        # History carries provenance, not judgement.
        record.pop("verified", None)
        return record
    return {key: value for key, value in record.items() if key in INTENT_FIELDS}


def apply_claim(
    finding: Mapping[str, Any],
    claim: Mapping[str, Any],
    trust_tier: Any,
) -> dict[str, Any]:
    """Apply a tiered claim to a finding without letting low tiers clear it.

    Verdict fields are only accepted from code claims. Intent claims may
    change attention fields (notes/tags/priority hint) but are recorded with
    their tier so a later consumer can tell where they came from.
    """

    result = dict(finding or {})
    filtered = filter_claim(claim, trust_tier)
    for key, value in filtered.items():
        if key in VERDICT_FIELDS:
            continue  # non-code claims never reach verdict fields
        result[key] = value
    result.setdefault("claim_tiers", [])
    tiers = list(result["claim_tiers"])
    tiers.append(
        {
            "tier": normalize_tier(trust_tier),
            "fields": sorted(filtered),
        }
    )
    result["claim_tiers"] = tiers
    return result


def can_clear_finding(trust_tier: Any) -> bool:
    """Whether a source at this tier may mark a finding safe/dismissed/fixed."""

    return may_set_verdict(trust_tier)


def tier_from_path(path: Any) -> str:
    """Best-effort tier for a source path: docs/wiki -> intent, else code."""

    text = str(path or "").replace("\\", "/").lower()
    if any(marker in text for marker in ("/.git/", ".git/", "changelog", "/history/")):
        return TIER_HISTORY
    if any(
        marker in text
        for marker in (
            "/docs/",
            "docs/",
            "/doc/",
            "doc/",
            ".md",
            ".rst",
            ".txt",
            "/wiki/",
            "wiki/",
            "agents.md",
            "claude.md",
            "deepcode.md",
            ".github/",
        )
    ):
        return TIER_INTENT
    return TIER_CODE


def score_adjustment(claim: Mapping[str, Any], trust_tier: Any) -> int:
    """Priority delta an intent-tier claim may request (bounded, never verdict).

    An intent source can steer attention: ``priority_hint`` high/medium/low
    maps to a bounded delta. It can never zero or promote a code verdict.
    """

    if normalize_tier(trust_tier) == TIER_CODE:
        return 0
    hint = str(claim.get("priority_hint", "") or "").strip().lower()
    return {"high": 1, "medium": 0, "low": -1}.get(hint, 0)


__all__ = [
    "INTENT_FIELDS",
    "TIER_CODE",
    "TIER_HISTORY",
    "TIER_INTENT",
    "TIER_ORDER",
    "TIER_RANK",
    "VERDICT_FIELDS",
    "apply_claim",
    "at_least",
    "can_clear_finding",
    "filter_claim",
    "may_set_verdict",
    "normalize_tier",
    "score_adjustment",
    "tier_from_path",
    "tier_rank",
]
