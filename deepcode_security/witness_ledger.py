"""Tamper-checked evidence ledger with content hashes (witness ids).

Borrowed from fuzzingbrain's witness-hash provenance: every evidence item shown
to an agent gets a content hash id; agents must cite those ids; the ledger
verifies content was not modified after capture and that cited ids exist and
match the same input/context.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any


def content_hash(data: str | bytes, *, length: int | None = None) -> str:
    """SHA-256 of a string/bytes payload; ``length`` truncates the hex digest.

    Single owner for every R2–R5 content hash (witness ledger, content
    addressed corpus naming, unit baselines, coverage fingerprints).
    """

    raw = data.encode("utf-8") if isinstance(data, str) else data
    digest = hashlib.sha256(raw).hexdigest()
    return digest[:length] if length else digest


@dataclass
class WitnessEntry:
    witness_id: str
    kind: str
    content: str
    context: str = ""
    sha256: str = ""


@dataclass
class WitnessLedger:
    entries: dict[str, WitnessEntry] = field(default_factory=dict)
    input_id: str = ""

    def add(self, kind: str, content: str, *, context: str = "") -> str:
        digest = content_hash(content)
        witness_id = f"{kind}:{digest[:16]}"
        self.entries[witness_id] = WitnessEntry(
            witness_id=witness_id,
            kind=kind,
            content=content,
            context=context or self.input_id,
            sha256=digest,
        )
        return witness_id

    def get(self, witness_id: str) -> WitnessEntry | None:
        return self.entries.get(witness_id)

    def check(self, witness_id: str) -> tuple[bool, str]:
        entry = self.entries.get(witness_id)
        if entry is None:
            return False, f"unknown witness {witness_id}"
        if content_hash(entry.content) != entry.sha256:
            return False, f"saved {entry.kind} was modified"
        if self.input_id and entry.context and entry.context != self.input_id:
            return False, "saved context coverage belongs to a different input"
        return True, "ok"

    def verify_citations(
        self, cited_ids: list[str] | tuple[str, ...]
    ) -> dict[str, Any]:
        bad: list[dict[str, str]] = []
        for wid in cited_ids:
            ok, reason = self.check(wid)
            if not ok:
                bad.append({"witness_id": wid, "reason": reason})
        return {"ok": not bad, "checked": len(cited_ids), "problems": bad}

    def export(self) -> dict[str, Any]:
        return {
            "input_id": self.input_id,
            "entries": [
                {
                    "witness_id": e.witness_id,
                    "kind": e.kind,
                    "sha256": e.sha256,
                    "context": e.context,
                }
                for e in self.entries.values()
            ],
        }

    def dump(self) -> str:
        return json.dumps(self.export(), ensure_ascii=False, sort_keys=True)


def verify_execution_identity(ledger: WitnessLedger, expected_input: str) -> list[str]:
    """Reject witnesses captured under another input."""

    problems: list[str] = []
    for entry in ledger.entries.values():
        if entry.context and entry.context != expected_input:
            problems.append(
                f"saved {entry.kind} execution identity does not match its context"
            )
    return problems
