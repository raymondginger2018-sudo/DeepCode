"""Candidate validation ledger with exact-once disposition gates.

Borrowed (Apache-2.0) from ``openai/codex-security``:
``plugins/codex-security/mcp-app/src/artifact-candidate-ledger.ts`` and
``sdk/typescript/docs/validate-records.md``.  Re-implemented as a small,
dependency-free Python ledger for DEEPCODE's bounty / audit pipelines.

Rule of the ledger: a validation pass must give **every current candidate
exactly one** disposition (``reportable`` / ``suppressed`` /
``not_applicable`` / ``deferred``).  A write with a missing, repeated or
unfamiliar candidate id is rejected in full — partial coverage is never
silently accepted.  Attack-path analysis must likewise cover every candidate
whose validation was ``reportable`` or ``deferred``.

"Not validated" is never collapsed into "safe": a candidate with no
disposition stays ``pending``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DISPOSITIONS: tuple[str, ...] = (
    "reportable",
    "suppressed",
    "not_applicable",
    "deferred",
)
ATTACK_PATH_REQUIRED: tuple[str, ...] = ("reportable", "deferred")
ATTACK_PATH_DECISIONS: tuple[str, ...] = ("chained", "standalone", "dismissed")


def allocate_candidate_id(key: str) -> str:
    """Host-allocated candidate id (never taken from model output)."""

    digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:12]
    return f"cand_{digest}"


@dataclass
class Candidate:
    candidate_id: str
    title: str = ""
    file_path: str = ""
    line: int = 0
    identity: str = ""
    disposition: str = "pending"
    disposition_reason: str = ""
    validation_source: str = ""
    attack_path_decision: str = ""
    attack_path_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "title": self.title,
            "file_path": self.file_path,
            "line": self.line,
            "identity": self.identity,
            "disposition": self.disposition,
            "disposition_reason": self.disposition_reason,
            "validation_source": self.validation_source,
            "attack_path_decision": self.attack_path_decision,
            "attack_path_reason": self.attack_path_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Candidate:
        return cls(
            candidate_id=str(data.get("candidate_id") or ""),
            title=str(data.get("title") or ""),
            file_path=str(data.get("file_path") or ""),
            line=int(data.get("line") or 0),
            identity=str(data.get("identity") or ""),
            disposition=str(data.get("disposition") or "pending"),
            disposition_reason=str(data.get("disposition_reason") or ""),
            validation_source=str(data.get("validation_source") or ""),
            attack_path_decision=str(data.get("attack_path_decision") or ""),
            attack_path_reason=str(data.get("attack_path_reason") or ""),
        )


def exact_once_errors(
    updates: Iterable[Mapping[str, Any]], expected_ids: Iterable[str]
) -> list[str]:
    """Return coverage errors for a batch of ``{candidate_id: ...}`` updates."""

    expected = list(dict.fromkeys(str(x) for x in expected_ids))
    expected_set = set(expected)
    seen: dict[str, int] = {}
    errors: list[str] = []
    for update in updates:
        cid = str(update.get("candidate_id") or "")
        if not cid:
            errors.append("update without candidate_id")
            continue
        if cid not in expected_set:
            errors.append(f"unfamiliar candidate_id: {cid}")
            continue
        seen[cid] = seen.get(cid, 0) + 1
    for cid in expected:
        count = seen.get(cid, 0)
        if count == 0:
            errors.append(f"missing candidate_id: {cid}")
        elif count > 1:
            errors.append(f"repeated candidate_id: {cid} ({count}x)")
    return errors


@dataclass
class CandidateLedger:
    """In-memory ledger that serialises to JSONL (one candidate per line)."""

    candidates: dict[str, Candidate] = field(default_factory=dict)
    rejected_writes: list[dict[str, Any]] = field(default_factory=list)

    # -- population ---------------------------------------------------------
    def add(
        self,
        *,
        candidate_id: str | None = None,
        title: str = "",
        file_path: str = "",
        line: int = 0,
        identity: str = "",
    ) -> Candidate:
        if candidate_id is None:
            base = identity or f"{file_path}:{line}:{title}"
            candidate_id = allocate_candidate_id(base)
        if candidate_id in self.candidates:
            return self.candidates[candidate_id]
        item = Candidate(
            candidate_id=candidate_id,
            title=title,
            file_path=file_path,
            line=line,
            identity=identity,
        )
        self.candidates[candidate_id] = item
        return item

    def current_ids(self) -> list[str]:
        return list(self.candidates.keys())

    # -- validation dispositions -------------------------------------------
    def validate_update(self, updates: Iterable[Mapping[str, Any]]) -> list[str]:
        items = list(updates)
        errors = exact_once_errors(items, self.candidates.keys())
        for update in items:
            disposition = str(update.get("disposition") or "").strip().lower()
            if disposition not in DISPOSITIONS:
                errors.append(
                    f"invalid disposition for {update.get('candidate_id')}: {disposition or '<empty>'!r}"
                )
            if (
                disposition in {"suppressed", "not_applicable"}
                and not str(update.get("reason") or "").strip()
            ):
                errors.append(
                    f"{update.get('candidate_id')}: {disposition} requires a reason"
                )
        return errors

    def apply_validation(
        self, updates: Iterable[Mapping[str, Any]], *, source: str = ""
    ) -> dict[str, Any]:
        """Apply a disposition batch atomically; reject the whole write on any error."""

        items = list(updates)
        errors = self.validate_update(items)
        if errors:
            record = {
                "kind": "validation",
                "errors": errors,
                "count": len(items),
                "written": False,
            }
            self.rejected_writes.append(record)
            return {"ok": False, **record}
        for update in items:
            item = self.candidates[str(update["candidate_id"])]
            item.disposition = str(update["disposition"]).strip().lower()
            item.disposition_reason = str(update.get("reason") or "")
            item.validation_source = str(update.get("source") or source or "")
        return {"ok": True, "written": True, "count": len(items), "errors": []}

    # -- attack-path analysis ----------------------------------------------
    def attack_path_targets(self) -> list[str]:
        return [
            cid
            for cid, item in self.candidates.items()
            if item.disposition in ATTACK_PATH_REQUIRED
        ]

    def validate_attack_path_update(
        self, updates: Iterable[Mapping[str, Any]]
    ) -> list[str]:
        items = list(updates)
        errors = exact_once_errors(items, self.attack_path_targets())
        for update in items:
            decision = str(update.get("decision") or "").strip().lower()
            if decision not in ATTACK_PATH_DECISIONS:
                errors.append(
                    f"invalid attack-path decision for {update.get('candidate_id')}: {decision or '<empty>'!r}"
                )
        return errors

    def apply_attack_path(self, updates: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        items = list(updates)
        errors = self.validate_attack_path_update(items)
        if errors:
            record = {
                "kind": "attack_path",
                "errors": errors,
                "count": len(items),
                "written": False,
            }
            self.rejected_writes.append(record)
            return {"ok": False, **record}
        for update in items:
            item = self.candidates[str(update["candidate_id"])]
            item.attack_path_decision = str(update["decision"]).strip().lower()
            item.attack_path_reason = str(update.get("reason") or "")
        return {"ok": True, "written": True, "count": len(items), "errors": []}

    # -- persistence --------------------------------------------------------
    def to_jsonl(self) -> str:
        return "\n".join(
            json.dumps(item.to_dict(), ensure_ascii=False, sort_keys=True)
            for item in self.candidates.values()
        ) + ("\n" if self.candidates else "")

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_jsonl(), encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: str | Path) -> CandidateLedger:
        ledger = cls()
        target = Path(path)
        if not target.exists():
            return ledger
        for raw in target.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            item = Candidate.from_dict(json.loads(raw))
            if item.candidate_id:
                ledger.candidates[item.candidate_id] = item
        return ledger

    # -- summary ------------------------------------------------------------
    def summary(self) -> dict[str, Any]:
        by_disposition: dict[str, int] = {}
        for item in self.candidates.values():
            by_disposition[item.disposition] = (
                by_disposition.get(item.disposition, 0) + 1
            )
        pending_attack_path = [
            cid
            for cid, item in self.candidates.items()
            if item.disposition in ATTACK_PATH_REQUIRED
            and not item.attack_path_decision
        ]
        return {
            "total": len(self.candidates),
            "by_disposition": by_disposition,
            "pending": by_disposition.get("pending", 0),
            "pending_attack_path": pending_attack_path,
            "rejected_writes": len(self.rejected_writes),
        }


__all__ = [
    "ATTACK_PATH_DECISIONS",
    "ATTACK_PATH_REQUIRED",
    "DISPOSITIONS",
    "Candidate",
    "CandidateLedger",
    "allocate_candidate_id",
    "exact_once_errors",
]
