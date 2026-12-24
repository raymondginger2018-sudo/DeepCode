"""Review protocol: two-pass review, baseline invalidation, dedupe chain.

Borrowed from Cloudflare ``UNIT-REVIEW.md`` / ``HUNTING.md`` (entry-pass +
control-pass, second pass on the most open units, hash-based staleness) and
BugBuster / Atlantis (deterministic dedupe chain before conservative LLM
tie-break).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

PASS_ENTRY = "entry"
PASS_CONTROL = "control"

SECOND_PASS_FRACTION = 1 / 3


def review_passes() -> tuple[str, str]:
    """The two observation passes every reviewer runs."""

    return (PASS_ENTRY, PASS_CONTROL)


def second_pass_prompt() -> str:
    return (
        "Second pass: start from the controls this unit must have (authn, authz, "
        "validation, escaping, resource limits, isolation) and hunt absent or "
        "inconsistent controls, instead of following input from entry points."
    )


def content_hash(text: str) -> str:
    """16-hex SHA-256 baseline key (delegates to ``deepcode_security.witness_ledger``)."""

    from deepcode_security.witness_ledger import content_hash as _shared_hash

    return _shared_hash(text, length=16)


@dataclass
class UnitBaseline:
    files: dict[str, str] = field(default_factory=dict)
    policy_version: str = ""

    def stale_files(self, current: dict[str, str], *, policy_version: str | None = None) -> list[str]:
        stale: list[str] = []
        if policy_version is not None and policy_version != self.policy_version:
            return sorted(current)
        for path, digest in current.items():
            if self.files.get(path) != digest:
                stale.append(path)
        if set(self.files) != set(current):
            stale.extend(sorted(set(self.files) - set(current)))
        return sorted(set(stale))


def mark_stale_units(
    units: dict[str, dict[str, str]],
    baselines: dict[str, str],
    *,
    policy_version: str = "",
) -> list[str]:
    """A unit is stale when any constituent file's content hash differs."""

    return [
        unit_id
        for unit_id, files in units.items()
        if any(baselines.get(f"{unit_id}:{path}") != digest for path, digest in files.items())
    ]


def rank_open_units(units: list[dict[str, Any]], *, fraction: float = SECOND_PASS_FRACTION) -> list[str]:
    """Pick the top third of units by openness/criticality for a second pass."""

    if not units:
        return []
    def score(unit: dict[str, Any]) -> tuple[int, int]:
        return (
            int(unit.get("leads", 0)) + int(unit.get("open_conditions", 0)) + int(unit.get("inferred_findings", 0)),
            int(unit.get("critical_tokens", 0)),
        )
    ranked = sorted(units, key=score, reverse=True)
    take = max(1, int(len(ranked) * fraction))
    return [str(u.get("id")) for u in ranked[:take] if u.get("id") is not None]


# -- missing-control catalogues ---------------------------------------------


MISSING_CONTROL_CHECKS: tuple[dict[str, str], ...] = (
    {"name": "authentication", "question": "Is every entry point behind an auth check?"},
    {"name": "authorization", "question": "Is the principal checked against the resource owner?"},
    {"name": "input_validation", "question": "Is untrusted input validated at the boundary?"},
    {"name": "output_escaping", "question": "Is output escaped for its sink context?"},
    {"name": "resource_limits", "question": "Are sizes/counts/timeouts bounded?"},
    {"name": "tenant_isolation", "question": "Is tenant data isolated on every query?"},
    {"name": "secret_handling", "question": "Are secrets out of logs and responses?"},
    {"name": "error_handling", "question": "Do errors avoid leaking internals?"},
)


def control_pass_checklist() -> list[dict[str, str]]:
    return [dict(item) for item in MISSING_CONTROL_CHECKS]


# -- deterministic dedupe chain ---------------------------------------------


def crash_signature(text: str) -> str:
    """Loose crash signature: first non-empty stack-ish line, normalized."""

    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if any(tok in line for tok in ("#0", "at ", "Error", "Exception", "SIGSEGV", "SEGV")):
            return " ".join(line.split())[:200].lower()
    return ""


def instrumentation_key(lines: list[str]) -> str:
    normalized = "\n".join(sorted({" ".join(l.split()) for l in lines if l.strip()}))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


@dataclass
class DedupeDecision:
    duplicate: bool
    reason: str
    matched_index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"duplicate": self.duplicate, "reason": self.reason, "matched_index": self.matched_index}


def deterministic_dedupe(
    candidate: dict[str, Any],
    existing: list[dict[str, Any]],
) -> DedupeDecision:
    """Ordered comparer chain: crash signature -> instrumentation key -> bytes."""

    cand_sig = crash_signature(str(candidate.get("crash_output", "")))
    cand_instr_lines = list(candidate.get("instrumented_lines", []) or [])
    cand_instr = instrumentation_key(cand_instr_lines) if cand_instr_lines else ""
    cand_bytes = str(candidate.get("pov_bytes", ""))
    for idx, item in enumerate(existing):
        if cand_sig and cand_sig == crash_signature(str(item.get("crash_output", ""))):
            return DedupeDecision(True, "crash_signature", idx)
        item_instr_lines = list(item.get("instrumented_lines", []) or [])
        if (
            cand_instr
            and item_instr_lines
            and cand_instr == instrumentation_key(item_instr_lines)
        ):
            return DedupeDecision(True, "instrumentation_key", idx)
        if cand_bytes and cand_bytes == str(item.get("pov_bytes", "")):
            return DedupeDecision(True, "pov_bytes", idx)
    return DedupeDecision(False, "no_deterministic_match")


CONSERVATIVE_DEDUPE_PROMPT = (
    "Answer with ONLY 'YES' or 'NO'. Be conservative. Only answer 'YES' if you "
    "are 100-percent sure and can pinpoint the exact location in code that is "
    "the common root cause of both reports."
)

# -- duplicate state vocabulary ---------------------------------------------


STATUS_DUPLICATE = "duplicate"
STATUS_POSSIBLE_DUPLICATE = "possible_duplicate"
TERMINAL_DUP_STATUS = frozenset({STATUS_DUPLICATE})


def duplicate_marker(
    matched: int | None, *, confidence: str = "high"
) -> dict[str, Any]:
    """Separate terminal duplicates from soft hints."""

    if matched is None:
        return {}
    if confidence == "high":
        return {"status": STATUS_DUPLICATE, "duplicate_of": matched}
    return {"possible_duplicate_of": matched}


def archived_prior(key: str, prior: dict[str, Any]) -> dict[str, Any] | None:
    """Skip re-triaging findings already archived as duplicate/resolved."""

    record = prior.get(key)
    if not isinstance(record, dict):
        return None
    if record.get("status") in {"duplicate", "resolved", "rejected"}:
        return record
    return None
