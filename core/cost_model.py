"""Cost model with seeded estimates, observed self-calibration, and content-hash
coverage tracking.

Borrowed from Mantis ``cost.py``:

* ``DEFAULT_CAMPAIGN_TOKENS`` is an explicit seed; once a real campaign
  completes, observed cost replaces the seed for that deployment;
* observations below ``MIN_CREDIBLE_OBSERVATION`` (aborted runs) are ignored;
* ``CAMPAIGN_BUDGET_RATIO`` leaves headroom for post-scan work;
* coverage is keyed by content hash so "has this file been analysed?" is a
  deterministic query; same hash with a different harness is ``mismatched``.
"""

from __future__ import annotations

import hashlib
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CAMPAIGN_TOKENS = 500_000
MIN_CREDIBLE_OBSERVATION = 100
CAMPAIGN_BUDGET_RATIO = 0.85
CHARS_PER_TOKEN = 4
CONTENT_HASH_CHARS = 16

BASIS_SEEDED = "seeded"
BASIS_OBSERVED = "observed"


def estimate_tokens(text: str) -> int:
    return max(1, len(text or "") // CHARS_PER_TOKEN)


@dataclass
class CostModel:
    observations: list[int] = field(default_factory=list)
    seed_tokens: int = DEFAULT_CAMPAIGN_TOKENS
    budget_ratio: float = CAMPAIGN_BUDGET_RATIO

    def record_spend(self, tokens: int, *, completed: bool = True) -> None:
        if completed and tokens >= MIN_CREDIBLE_OBSERVATION:
            self.observations.append(int(tokens))

    def observed_cost(self) -> int | None:
        if not self.observations:
            return None
        return int(statistics.median(self.observations))

    def estimate(self, *, max_tokens: int | None = None) -> dict[str, Any]:
        observed = self.observed_cost()
        if observed is not None:
            cost, basis = observed, BASIS_OBSERVED
        else:
            cost, basis = self.seed_tokens, BASIS_SEEDED
        spendable = int(cost * self.budget_ratio)
        if max_tokens is not None:
            spendable = min(spendable, int(max_tokens * self.budget_ratio))
        return {
            "campaign_tokens": cost,
            "spendable_tokens": spendable,
            "basis": basis,
            "observations": len(self.observations),
        }

    def oversized_file_ratio(self, file_tokens: int, *, campaign_tokens: int | None = None) -> float:
        total = campaign_tokens or self.estimate()["campaign_tokens"]
        if total <= 0:
            return 0.0
        return file_tokens / total


# -- content-hash coverage ledger -------------------------------------------


def file_identity(path: str | Path) -> dict[str, str]:
    """Content hash identity for a file (short sha256 + length)."""

    p = Path(path)
    data = p.read_bytes()
    digest = hashlib.sha256(data).hexdigest()[:CONTENT_HASH_CHARS]
    return {"path": str(p), "content_hash": digest, "bytes": str(len(data))}


def content_fingerprint(text: str) -> str:
    """Coverage key hash (delegates to ``deepcode_security.witness_ledger.content_hash``)."""

    from deepcode_security.witness_ledger import content_hash

    return content_hash(text, length=CONTENT_HASH_CHARS)


class CoverageIndex:
    """Deterministic coverage keyed by (path, content_hash, harness)."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, str]]] = {}

    def record(self, path: str, *, content_hash: str, harness_fingerprint: str = "") -> None:
        row = {"path": path, "content_hash": content_hash, "harness": harness_fingerprint}
        existing = self.rows.setdefault(path, [])
        if row not in existing:
            existing.append(row)

    def verdict(self, path: str, *, content_hash: str, harness_fingerprint: str = "") -> str:
        rows = self.rows.get(path)
        if not rows:
            return "uncovered"
        for row in rows:
            if row["content_hash"] != content_hash:
                continue
            if not row["harness"] or not harness_fingerprint:
                return "covered"
            if row["harness"] == harness_fingerprint:
                return "covered"
        # Same path/hash was only covered under a different harness.
        if any(r["content_hash"] == content_hash for r in rows):
            return "mismatched"
        return "uncovered"

    def harness_mismatches(
        self, path: str, *, content_hash: str, harness_fingerprint: str
    ) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for row in self.rows.get(path, []):
            if row["content_hash"] == content_hash and row["harness"] and row["harness"] != harness_fingerprint:
                out.append(row)
        return out

    def summary(self) -> dict[str, int]:
        return {"paths": len(self.rows), "rows": sum(len(v) for v in self.rows.values())}


def coverage_verdict(
    rows: list[dict[str, str]],
    *,
    path: str,
    content_hash: str,
    harness_fingerprint: str = "",
) -> str:
    idx = CoverageIndex()
    idx.rows[path] = list(rows)
    return idx.verdict(path, content_hash=content_hash, harness_fingerprint=harness_fingerprint)
