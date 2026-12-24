"""ReproAgent-style persistent implementation contract with dual channels.

Distilled from kernel-14/ReproAgent (MIT, arXiv 2608.24291) — the control layer
that lifted PaperBench Code-Dev materially on the same backbone:

- **Persistent implementation contract.** Paper obligations are extracted once
  into typed requirement units (task / method / protocol / claim / artifact),
  each carrying paper evidence, code obligations, runtime interfaces, expected
  artifacts and verification targets. The contract persists across stages and
  repair rounds instead of being re-derived from the context every turn.
- **Two explicit channels.** The requirement channel (paper snippets ->
  obligations) says WHAT must exist; the reference-evidence channel (content +
  structure evidence from related repositories) says HOW it was built before.
  They render separately so one cannot silently replace the other (ablations
  lose ~18.1 pts without evidence and ~14.1 pts without requirements).
- **Contract -> work packages -> file-level contracts.** Every target file
  declares its purpose, owned requirement ids, evidence ids, interfaces, method
  obligations, artifacts it writes/reads and validation hooks — making the
  implementation an auditable graph rather than a file list.
- **Grounding is a status, not a vibe.** Each work package carries a grounding
  status; uncovered units, orphan packages and unknown references surface as
  repair tickets.
- **Rubric keys never reach generation prompts.** Payloads pass through a
  recursive sanitizer that strips rubric / blacklist / judge addenda before
  rendering (same idea as `paperbench_prompt_safe_experiment_design`).

Stdlib only; atomic JSON persistence; deterministic fingerprint.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONTRACT_SCHEMA_VERSION = "1.0"

UNIT_TYPES = ("task", "method", "protocol", "claim", "artifact")
REQUIREMENT_STATUSES = ("open", "partial", "covered", "missing")
REQUIREMENT_PRIORITIES = ("must", "should", "may")
GROUNDING_STATUSES = ("grounded", "inferred", "unverified")
TICKET_SEVERITIES = ("high", "medium", "low")

# Keys whose presence in a prompt payload would leak the evaluator side.
_RUBRIC_KEY_MARKERS = ("rubric", "blacklist", "judge_addendum", "judge_prompt")

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{3,}")
_STOPWORDS = frozenset(
    {
        "that", "this", "with", "from", "which", "their", "there", "these",
        "those", "have", "been", "will", "were", "when", "where", "into",
        "each", "such", "than", "then", "also", "used", "using", "based",
        "paper", "section", "table", "figure", "results", "result",
        "method", "methods", "model", "models", "dataset", "datasets",
        "训练", "模型",
    }
)

_HYPERPARAM_RE = re.compile(
    r"\b(learning rate|batch size|weight decay|dropout|epochs?|hidden"
    r" (?:size|dim(?:ension)?)|embedding (?:size|dim(?:ension)?)|warm-?up"
    r" steps?|optimizer|temperature|number of (?:layers|heads|steps)"
    r"|num(?:ber)? of (?:layers|heads|steps))\b[^.\n]{0,60}"
    r"\b(\d[\d.,]*\s*(?:%|e-?\d+)?)",
    re.IGNORECASE,
)
_METRIC_RE = re.compile(
    r"\b(accuracy|precision|recall|f1(?:[ -]score)?|bleu|rouge(?:-[l12])?"
    r"|meteor|perplexity|auc|auroc|mse|rmse|mae|pass@\d+|exact match"
    r"|top-\d+ accuracy)\b",
    re.IGNORECASE,
)
_DATASET_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)\s+(?:dataset|benchmark|corpus)\b"
    r"|\bdatasets?\s*[:—-]\s*([^.\n]{2,80})",
)
_METHOD_SENTENCE_RE = re.compile(
    r"(?:^|\n|(?<=[.!?])\s)([^.!?\n]*\b(?:we|this paper|our method|our approach)"
    r"\s+(?:propose|introduce|present|use|apply|implement|design|train|compute"
    r"|normalize|sample|optimize|estimate)[^.!?\n]*[.!?]?)",
    re.IGNORECASE,
)
_PROTOCOL_RE = re.compile(
    r"\b(train(?:ing)?[/ -](?:validation|dev)[/ -]test split|cross[- ]validation"
    r"|official (?:train|test|validation) split|random seeds?|\d+\s+(?:random )?seeds?"
    r"|(?:five|three|ten|5|3|10)[ -]fold|held[- ]out (?:test|validation) set"
    r"|early stopping|mean\s*(?:±|\+/-|and)\s*std)\b",
    re.IGNORECASE,
)
_ARTIFACT_RE = re.compile(
    r"\b(?:Tables?\s+\d+[A-Za-z]?|Figs?\.?\s*\d+[A-Za-z]?|Figures?\s+\d+[A-Za-z]?)\b",
    re.IGNORECASE,
)
_CLAIM_RE = re.compile(
    r"(outperform\w*|surpass\w*|state[- ]of[- ]the[- ]art|improves?\s+(?:over|by)"
    r"|achieves?\s+(?:the\s+)?(?:best|highest|comparable))",
    re.IGNORECASE,
)

_REPO_SKIP_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".mypy_cache"}
)
_REPO_TEXT_EXTS = frozenset(
    {
        ".py", ".md", ".txt", ".yaml", ".yml", ".json", ".toml", ".cfg",
        ".ini", ".sh", ".r", ".tex", ".rst",
    }
)
_CONFIG_EXTS = frozenset({".yaml", ".yml", ".json", ".toml", ".cfg", ".ini"})


def _as_list(value: Any) -> list[str]:
    if not value:
        return []
    return [str(item) for item in value]


# --- schema models ---------------------------------------------------------


@dataclass
class RequirementUnit:
    """One obligation extracted from the paper (the requirement channel)."""

    requirement_id: str
    unit_type: str
    statement: str
    evidence: list[str] = field(default_factory=list)
    obligations: list[str] = field(default_factory=list)
    interfaces: list[str] = field(default_factory=list)
    expected_artifacts: list[str] = field(default_factory=list)
    verification_targets: list[str] = field(default_factory=list)
    status: str = "open"
    priority: str = "must"

    def __post_init__(self) -> None:
        if self.unit_type not in UNIT_TYPES:
            raise ValueError(f"unknown unit_type: {self.unit_type!r}")
        if self.status not in REQUIREMENT_STATUSES:
            raise ValueError(f"unknown requirement status: {self.status!r}")
        if self.priority not in REQUIREMENT_PRIORITIES:
            raise ValueError(f"unknown priority: {self.priority!r}")
        if not str(self.statement).strip():
            raise ValueError(f"requirement {self.requirement_id!r} has no statement")

    def to_dict(self) -> dict[str, Any]:
        return {
            "requirement_id": self.requirement_id,
            "unit_type": self.unit_type,
            "statement": self.statement,
            "evidence": list(self.evidence),
            "obligations": list(self.obligations),
            "interfaces": list(self.interfaces),
            "expected_artifacts": list(self.expected_artifacts),
            "verification_targets": list(self.verification_targets),
            "status": self.status,
            "priority": self.priority,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RequirementUnit:
        return cls(
            requirement_id=str(data["requirement_id"]),
            unit_type=str(data["unit_type"]),
            statement=str(data["statement"]),
            evidence=_as_list(data.get("evidence")),
            obligations=_as_list(data.get("obligations")),
            interfaces=_as_list(data.get("interfaces")),
            expected_artifacts=_as_list(data.get("expected_artifacts")),
            verification_targets=_as_list(data.get("verification_targets")),
            status=str(data.get("status", "open")),
            priority=str(data.get("priority", "must")),
        )


@dataclass
class EvidenceItem:
    """One piece of reference evidence (the reference-evidence channel)."""

    evidence_id: str
    file_path: str
    snippet: str
    why_relevant: str
    source: str = ""
    confidence: float = 0.5
    matched_keywords: list[str] = field(default_factory=list)
    structural_role: str = "source"

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "source": self.source,
            "file_path": self.file_path,
            "snippet": self.snippet,
            "why_relevant": self.why_relevant,
            "confidence": round(float(self.confidence), 4),
            "matched_keywords": list(self.matched_keywords),
            "structural_role": self.structural_role,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EvidenceItem:
        return cls(
            evidence_id=str(data["evidence_id"]),
            file_path=str(data["file_path"]),
            snippet=str(data.get("snippet", "")),
            why_relevant=str(data.get("why_relevant", "")),
            source=str(data.get("source", "")),
            confidence=float(data.get("confidence", 0.5)),
            matched_keywords=_as_list(data.get("matched_keywords")),
            structural_role=str(data.get("structural_role", "source")),
        )


@dataclass
class WorkPackage:
    """A unit of implementation work the contract splits the paper into."""

    work_package_id: str
    goal: str
    requirement_ids: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    interface_contract: str = ""
    method_obligations: list[str] = field(default_factory=list)
    produces: list[str] = field(default_factory=list)
    scope_boundary: str = ""
    validation_gates: list[str] = field(default_factory=list)
    grounding_status: str = "inferred"

    def __post_init__(self) -> None:
        if self.grounding_status not in GROUNDING_STATUSES:
            raise ValueError(f"unknown grounding_status: {self.grounding_status!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_package_id": self.work_package_id,
            "goal": self.goal,
            "requirement_ids": list(self.requirement_ids),
            "evidence_ids": list(self.evidence_ids),
            "depends_on": list(self.depends_on),
            "interface_contract": self.interface_contract,
            "method_obligations": list(self.method_obligations),
            "produces": list(self.produces),
            "scope_boundary": self.scope_boundary,
            "validation_gates": list(self.validation_gates),
            "grounding_status": self.grounding_status,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkPackage:
        return cls(
            work_package_id=str(data["work_package_id"]),
            goal=str(data.get("goal", "")),
            requirement_ids=_as_list(data.get("requirement_ids")),
            evidence_ids=_as_list(data.get("evidence_ids")),
            depends_on=_as_list(data.get("depends_on")),
            interface_contract=str(data.get("interface_contract", "")),
            method_obligations=_as_list(data.get("method_obligations")),
            produces=_as_list(data.get("produces")),
            scope_boundary=str(data.get("scope_boundary", "")),
            validation_gates=_as_list(data.get("validation_gates")),
            grounding_status=str(data.get("grounding_status", "inferred")),
        )


@dataclass
class FileContract:
    """File-level contract: what one target file is responsible for."""

    target_file: str
    work_package_id: str
    purpose: str
    requirement_ids: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    interface_contract: str = ""
    method_obligations: list[str] = field(default_factory=list)
    defines_symbols: list[str] = field(default_factory=list)
    calls_symbols: list[str] = field(default_factory=list)
    writes_artifacts: list[str] = field(default_factory=list)
    reads_artifacts: list[str] = field(default_factory=list)
    validation_hooks: list[str] = field(default_factory=list)
    review_points: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_file": self.target_file,
            "work_package_id": self.work_package_id,
            "purpose": self.purpose,
            "requirement_ids": list(self.requirement_ids),
            "evidence_ids": list(self.evidence_ids),
            "depends_on": list(self.depends_on),
            "interface_contract": self.interface_contract,
            "method_obligations": list(self.method_obligations),
            "defines_symbols": list(self.defines_symbols),
            "calls_symbols": list(self.calls_symbols),
            "writes_artifacts": list(self.writes_artifacts),
            "reads_artifacts": list(self.reads_artifacts),
            "validation_hooks": list(self.validation_hooks),
            "review_points": list(self.review_points),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FileContract:
        return cls(
            target_file=str(data["target_file"]),
            work_package_id=str(data.get("work_package_id", "")),
            purpose=str(data.get("purpose", "")),
            requirement_ids=_as_list(data.get("requirement_ids")),
            evidence_ids=_as_list(data.get("evidence_ids")),
            depends_on=_as_list(data.get("depends_on")),
            interface_contract=str(data.get("interface_contract", "")),
            method_obligations=_as_list(data.get("method_obligations")),
            defines_symbols=_as_list(data.get("defines_symbols")),
            calls_symbols=_as_list(data.get("calls_symbols")),
            writes_artifacts=_as_list(data.get("writes_artifacts")),
            reads_artifacts=_as_list(data.get("reads_artifacts")),
            validation_hooks=_as_list(data.get("validation_hooks")),
            review_points=_as_list(data.get("review_points")),
        )


@dataclass
class ProvenanceRecord:
    """Which requirements/evidence a target file was generated from."""

    target_file: str
    work_package_id: str
    requirement_ids: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    origin: str = "generated"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_file": self.target_file,
            "work_package_id": self.work_package_id,
            "requirement_ids": list(self.requirement_ids),
            "evidence_ids": list(self.evidence_ids),
            "origin": self.origin,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProvenanceRecord:
        return cls(
            target_file=str(data["target_file"]),
            work_package_id=str(data.get("work_package_id", "")),
            requirement_ids=_as_list(data.get("requirement_ids")),
            evidence_ids=_as_list(data.get("evidence_ids")),
            origin=str(data.get("origin", "generated")),
            note=str(data.get("note", "")),
        )


@dataclass
class RepairTicket:
    """A contract-level gap a repair round can act on."""

    ticket_id: str
    kind: str
    target_id: str
    detail: str
    severity: str = "medium"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "kind": self.kind,
            "target_id": self.target_id,
            "detail": self.detail,
            "severity": self.severity,
        }


@dataclass
class ImplementationContract:
    """The persistent contract carried through planning, generation and repair."""

    paper_id: str
    schema_version: str = CONTRACT_SCHEMA_VERSION
    requirements: list[RequirementUnit] = field(default_factory=list)
    evidence: list[EvidenceItem] = field(default_factory=list)
    work_packages: list[WorkPackage] = field(default_factory=list)
    file_contracts: list[FileContract] = field(default_factory=list)
    provenance: list[ProvenanceRecord] = field(default_factory=list)
    validation_gates: list[str] = field(default_factory=list)
    forbidden_shortcuts: list[str] = field(default_factory=list)
    allowed_approximations: list[str] = field(default_factory=list)
    result_targets: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "paper_id": self.paper_id,
            "requirements": [item.to_dict() for item in self.requirements],
            "evidence": [item.to_dict() for item in self.evidence],
            "work_packages": [item.to_dict() for item in self.work_packages],
            "file_contracts": [item.to_dict() for item in self.file_contracts],
            "provenance": [item.to_dict() for item in self.provenance],
            "validation_gates": list(self.validation_gates),
            "forbidden_shortcuts": list(self.forbidden_shortcuts),
            "allowed_approximations": list(self.allowed_approximations),
            "result_targets": list(self.result_targets),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ImplementationContract:
        if not isinstance(data, dict):
            raise TypeError("contract payload must be an object")
        return cls(
            paper_id=str(data.get("paper_id", "")),
            schema_version=str(data.get("schema_version", CONTRACT_SCHEMA_VERSION)),
            requirements=[
                RequirementUnit.from_dict(item) for item in data.get("requirements", [])
            ],
            evidence=[EvidenceItem.from_dict(item) for item in data.get("evidence", [])],
            work_packages=[
                WorkPackage.from_dict(item) for item in data.get("work_packages", [])
            ],
            file_contracts=[
                FileContract.from_dict(item) for item in data.get("file_contracts", [])
            ],
            provenance=[
                ProvenanceRecord.from_dict(item) for item in data.get("provenance", [])
            ],
            validation_gates=_as_list(data.get("validation_gates")),
            forbidden_shortcuts=_as_list(data.get("forbidden_shortcuts")),
            allowed_approximations=_as_list(data.get("allowed_approximations")),
            result_targets=_as_list(data.get("result_targets")),
        )

    def fingerprint(self) -> str:
        canonical = json.dumps(
            self.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    # --- views -------------------------------------------------------------

    def requirement_ids(self) -> set[str]:
        return {item.requirement_id for item in self.requirements}

    def evidence_ids(self) -> set[str]:
        return {item.evidence_id for item in self.evidence}

    def coverage(self) -> dict[str, Any]:
        by_type: dict[str, int] = {kind: 0 for kind in UNIT_TYPES}
        by_status: dict[str, int] = {status: 0 for status in REQUIREMENT_STATUSES}
        for item in self.requirements:
            by_type[item.unit_type] = by_type.get(item.unit_type, 0) + 1
            by_status[item.status] = by_status.get(item.status, 0) + 1
        in_wp = {rid for wp in self.work_packages for rid in wp.requirement_ids}
        in_fc = {rid for fc in self.file_contracts for rid in fc.requirement_ids}
        total = len(self.requirements)
        covered = len(in_fc & self.requirement_ids())
        return {
            "requirements": total,
            "by_type": by_type,
            "by_status": by_status,
            "work_packages": len(self.work_packages),
            "file_contracts": len(self.file_contracts),
            "evidence": len(self.evidence),
            "requirements_in_work_packages": len(in_wp & self.requirement_ids()),
            "requirements_in_file_contracts": covered,
            "requirements_without_work_package": total - len(in_wp & self.requirement_ids()),
            "requirements_without_file_contract": total - covered,
            "coverage_ratio": round(covered / total, 4) if total else 0.0,
        }

    def repair_tickets(self) -> list[RepairTicket]:
        tickets: list[RepairTicket] = []
        req_ids = self.requirement_ids()
        ev_ids = self.evidence_ids()
        wp_ids = {wp.work_package_id for wp in self.work_packages}
        in_wp = {rid for wp in self.work_packages for rid in wp.requirement_ids}
        in_fc = {rid for fc in self.file_contracts for rid in fc.requirement_ids}
        produced = {artifact for fc in self.file_contracts for artifact in fc.writes_artifacts}
        fc_wp = {fc.work_package_id for fc in self.file_contracts}

        def add(kind: str, target: str, detail: str, severity: str = "medium") -> None:
            tickets.append(
                RepairTicket(
                    ticket_id=f"T-{len(tickets) + 1:03d}",
                    kind=kind,
                    target_id=target,
                    detail=detail,
                    severity=severity,
                )
            )

        for item in self.requirements:
            if item.requirement_id not in in_wp:
                add("uncovered_requirement", item.requirement_id,
                    f"{item.unit_type} requirement is in no work package", "high")
            elif item.requirement_id not in in_fc and self.file_contracts:
                add("no_file_contract", item.requirement_id,
                    "requirement has a work package but no file-level owner", "medium")
            for artifact in item.expected_artifacts:
                if self.file_contracts and artifact not in produced:
                    add("artifact_unproduced", artifact,
                        f"expected artifact from {item.requirement_id} is written by no file contract",
                        "medium")
        for wp in self.work_packages:
            if not wp.requirement_ids:
                add("orphan_work_package", wp.work_package_id,
                    "work package references no requirement", "high")
            if not wp.evidence_ids and wp.grounding_status != "grounded":
                add("weak_grounding", wp.work_package_id,
                    f"work package grounding={wp.grounding_status} has no evidence", "low")
            if self.file_contracts and wp.work_package_id not in fc_wp:
                add("missing_file_contract", wp.work_package_id,
                    "work package has no file contract", "medium")
            for dep in wp.depends_on:
                if dep not in wp_ids:
                    add("unknown_reference", f"{wp.work_package_id}->{dep}",
                        "depends_on names a work package that does not exist", "high")
        for fc in self.file_contracts:
            for rid in fc.requirement_ids:
                if rid not in req_ids:
                    add("unknown_reference", f"{fc.target_file}->{rid}",
                        "file contract owns an unknown requirement", "high")
            for eid in fc.evidence_ids:
                if eid not in ev_ids:
                    add("unknown_reference", f"{fc.target_file}->{eid}",
                        "file contract cites unknown evidence", "high")
            if fc.work_package_id and fc.work_package_id not in wp_ids:
                add("unknown_reference", f"{fc.target_file}->{fc.work_package_id}",
                    "file contract belongs to an unknown work package", "high")
        return tickets

    def validate(self) -> dict[str, Any]:
        errors: list[str] = []
        warnings: list[str] = []

        def check_unique(ids: list[str], label: str) -> None:
            seen: set[str] = set()
            for value in ids:
                if value in seen:
                    errors.append(f"duplicate {label} id: {value}")
                seen.add(value)

        check_unique([item.requirement_id for item in self.requirements], "requirement")
        check_unique([item.evidence_id for item in self.evidence], "evidence")
        check_unique([wp.work_package_id for wp in self.work_packages], "work_package")
        check_unique([fc.target_file for fc in self.file_contracts], "target_file")

        req_ids = self.requirement_ids()
        ev_ids = self.evidence_ids()
        wp_ids = {wp.work_package_id for wp in self.work_packages}
        for wp in self.work_packages:
            for rid in wp.requirement_ids:
                if rid not in req_ids:
                    errors.append(f"{wp.work_package_id}: unknown requirement {rid}")
            for eid in wp.evidence_ids:
                if eid not in ev_ids:
                    errors.append(f"{wp.work_package_id}: unknown evidence {eid}")
            for dep in wp.depends_on:
                if dep not in wp_ids:
                    errors.append(f"{wp.work_package_id}: unknown dependency {dep}")
        cycles = _find_wp_cycles(self.work_packages)
        for cycle in cycles:
            errors.append("work package dependency cycle: " + " -> ".join(cycle))
        for fc in self.file_contracts:
            for rid in fc.requirement_ids:
                if rid not in req_ids:
                    errors.append(f"{fc.target_file}: unknown requirement {rid}")
            for eid in fc.evidence_ids:
                if eid not in ev_ids:
                    errors.append(f"{fc.target_file}: unknown evidence {eid}")
            if fc.work_package_id and fc.work_package_id not in wp_ids:
                errors.append(f"{fc.target_file}: unknown work package {fc.work_package_id}")
        if not self.requirements:
            warnings.append("contract has no requirements")
        if self.requirements and not self.work_packages:
            warnings.append("contract has requirements but no work packages")
        if self.work_packages and not self.file_contracts:
            warnings.append("contract has work packages but no file contracts")
        return {"ok": not errors, "errors": errors, "warnings": warnings}

    # --- dual-channel rendering -------------------------------------------

    def render_requirements(self, *, max_items: int | None = None) -> str:
        lines = ["## Implementation requirements (paper -> obligations)"]
        items = self.requirements if max_items is None else self.requirements[:max_items]
        if not items:
            lines.append("(no requirements extracted)")
        for item in items:
            lines.append(
                f"- [{item.requirement_id}] ({item.unit_type}, {item.priority}, {item.status}) "
                f"{item.statement}"
            )
            if item.obligations:
                lines.append("  obligations: " + "; ".join(item.obligations))
            if item.interfaces:
                lines.append("  interfaces: " + "; ".join(item.interfaces))
            if item.expected_artifacts:
                lines.append("  expected artifacts: " + "; ".join(item.expected_artifacts))
            if item.verification_targets:
                lines.append("  verification targets: " + "; ".join(item.verification_targets))
        return "\n".join(lines)

    def render_evidence(self, *, max_items: int | None = None) -> str:
        lines = ["## Reference evidence (how related codebases did it — context, not obligations)"]
        items = self.evidence if max_items is None else self.evidence[:max_items]
        if not items:
            lines.append("(no reference evidence)")
        for item in items:
            lines.append(
                f"- [{item.evidence_id}] {item.file_path} ({item.structural_role}, "
                f"confidence={item.confidence:.2f}): {item.why_relevant}"
            )
            if item.matched_keywords:
                lines.append("  matched: " + ", ".join(item.matched_keywords))
            if item.snippet:
                lines.append("  snippet: " + item.snippet)
        return "\n".join(lines)

    def render_work_packages(self) -> str:
        lines = ["## Work packages"]
        for wp in self.work_packages:
            lines.append(
                f"- [{wp.work_package_id}] {wp.goal} "
                f"(requirements: {', '.join(wp.requirement_ids) or '-'}; "
                f"grounding: {wp.grounding_status})"
            )
            if wp.method_obligations:
                lines.append("  obligations: " + "; ".join(wp.method_obligations))
            if wp.produces:
                lines.append("  produces: " + "; ".join(wp.produces))
            if wp.depends_on:
                lines.append("  depends_on: " + ", ".join(wp.depends_on))
        return "\n".join(lines)

    def render(self, channel: str = "both", *, max_chars: int | None = None) -> str:
        """Render the requirement channel, the evidence channel, or both.

        The result is rubric-sanitized and optionally bounded by ``max_chars``.
        """
        if channel not in ("requirements", "evidence", "both"):
            raise ValueError(f"unknown channel: {channel!r}")
        parts: list[str] = []
        if channel in ("requirements", "both"):
            parts.append(self.render_requirements())
            if self.work_packages:
                parts.append(self.render_work_packages())
        if channel in ("evidence", "both"):
            parts.append(self.render_evidence())
        if self.forbidden_shortcuts:
            parts.append("## Forbidden shortcuts\n- " + "\n- ".join(self.forbidden_shortcuts))
        if self.allowed_approximations:
            parts.append(
                "## Allowed approximations\n- " + "\n- ".join(self.allowed_approximations)
            )
        text = strip_rubric_keys({"render": "\n\n".join(parts)})["render"]
        if max_chars is not None and len(text) > max_chars:
            text = text[: max(0, max_chars - 40)].rstrip() + "\n...[contract truncated]"
        return text


def _find_wp_cycles(work_packages: list[WorkPackage]) -> list[list[str]]:
    graph = {wp.work_package_id: list(wp.depends_on) for wp in work_packages}
    cycles: list[list[str]] = []
    visiting: list[str] = []
    done: set[str] = set()

    def visit(node: str) -> None:
        if node in done:
            return
        if node in visiting:
            cycles.append(visiting[visiting.index(node):] + [node])
            return
        visiting.append(node)
        for dep in graph.get(node, []):
            if dep in graph:
                visit(dep)
        visiting.pop()
        done.add(node)

    for node in graph:
        visit(node)
    return cycles


# --- rubric-leak sanitizer ------------------------------------------------


def _is_rubric_key(key: str) -> bool:
    lowered = str(key).lower()
    if lowered.startswith("paperbench_") and "rubric" in lowered:
        return True
    return any(marker in lowered for marker in _RUBRIC_KEY_MARKERS)


def strip_rubric_keys(payload: Any) -> Any:
    """Recursively drop evaluator-rubric keys from a payload before prompting.

    Mirrors ReproAgent's ``paperbench_prompt_safe_experiment_design``: keys that
    smell of the grading rubric (rubric / blacklist / judge addenda) are removed
    wherever they appear; everything else is returned unchanged.
    """
    if isinstance(payload, dict):
        return {
            key: strip_rubric_keys(value)
            for key, value in payload.items()
            if not _is_rubric_key(key)
        }
    if isinstance(payload, list):
        return [strip_rubric_keys(item) for item in payload]
    return payload


# --- persistence ----------------------------------------------------------


def save_contract(contract: ImplementationContract, path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(
        json.dumps(contract.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp, target)
    return target


def load_contract(path: str | Path) -> ImplementationContract:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return ImplementationContract.from_dict(data)


# --- heuristic requirement extraction (paper text -> requirements) --------


def _sentence_of(text: str, start: int, end: int) -> str:
    left = max(text.rfind(".", 0, start), text.rfind("\n", 0, start))
    right_candidates = [pos for pos in (text.find(".", end), text.find("\n", end)) if pos != -1]
    right = min(right_candidates) if right_candidates else len(text)
    snippet = text[left + 1: right].strip()
    return " ".join(snippet.split())[:240]


def extract_named_experiments(text: str, *, limit: int = 5) -> list[str]:
    found: list[str] = []
    for match in _DATASET_RE.finditer(text):
        name = (match.group(1) or match.group(2) or "").strip(" ,;:")
        if name and name.lower() not in {item.lower() for item in found}:
            found.append(name)
        if len(found) >= limit:
            break
    return found


def extract_hyperparameters(text: str, *, limit: int = 6) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _HYPERPARAM_RE.finditer(text):
        phrase = " ".join(match.group(0).split()).strip(" .,;")
        key = phrase.lower()
        if key not in seen:
            seen.add(key)
            found.append(phrase)
        if len(found) >= limit:
            break
    return found


def extract_metrics(text: str, *, limit: int = 8) -> list[str]:
    found: list[str] = []
    for match in _METRIC_RE.finditer(text):
        value = match.group(1).lower().strip()
        if value not in found:
            found.append(value)
        if len(found) >= limit:
            break
    return found


def extract_protocol_obligations(text: str, *, limit: int = 5) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _PROTOCOL_RE.finditer(text):
        phrase = " ".join(match.group(0).split()).lower()
        if phrase not in seen:
            seen.add(phrase)
            found.append(phrase)
        if len(found) >= limit:
            break
    return found


def extract_result_artifacts(text: str, *, limit: int = 6) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _ARTIFACT_RE.finditer(text):
        name = " ".join(match.group(0).replace(".", "").split()).title()
        if name.lower() not in seen:
            seen.add(name.lower())
            found.append(name)
        if len(found) >= limit:
            break
    return found


def extract_method_sentences(text: str, *, limit: int = 5) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _METHOD_SENTENCE_RE.finditer(text):
        sentence = " ".join(match.group(1).split())
        if len(sentence) < 24:
            continue
        key = sentence.lower()[:80]
        if key not in seen:
            seen.add(key)
            found.append(sentence[:240])
        if len(found) >= limit:
            break
    return found


def infer_requirements_from_text(
    text: str, *, max_requirements: int = 30
) -> list[RequirementUnit]:
    """Deterministic heuristic extraction of requirement units from paper text."""
    units: list[RequirementUnit] = []
    seen: set[str] = set()

    def add(unit_type: str, statement: str, obligations: list[str] | None = None,
            expected_artifacts: list[str] | None = None,
            verification_targets: list[str] | None = None,
            evidence: list[str] | None = None) -> None:
        key = f"{unit_type}:{statement.strip().lower()[:120]}"
        if key in seen or len(units) >= max_requirements:
            return
        seen.add(key)
        prefix = {"task": "TASK", "method": "METHOD", "protocol": "PROTOCOL",
                  "claim": "CLAIM", "artifact": "ARTIFACT"}[unit_type]
        index = sum(1 for unit in units if unit.unit_type == unit_type) + 1
        units.append(
            RequirementUnit(
                requirement_id=f"REQ-{prefix}-{index:03d}",
                unit_type=unit_type,
                statement=statement,
                evidence=evidence or [],
                obligations=obligations or [],
                expected_artifacts=expected_artifacts or [],
                verification_targets=verification_targets or [],
            )
        )

    for name in extract_named_experiments(text):
        add("task", f"Reproduce the experiment on {name}.",
            obligations=[f"run the paper's experiment on {name}"],
            verification_targets=[name])
    for sentence in extract_method_sentences(text):
        add("method", sentence, obligations=[f"implement: {sentence[:160]}"])
    for phrase in extract_hyperparameters(text):
        add("protocol", f"Use the paper's training setting: {phrase}.",
            obligations=[f"configure {phrase}"])
    for phrase in extract_protocol_obligations(text):
        add("protocol", f"Follow the paper's evaluation protocol: {phrase}.",
            obligations=[phrase])
    for metric in extract_metrics(text):
        add("claim", f"Report {metric} and match the paper's reported value.",
            verification_targets=[metric])
    for artifact in extract_result_artifacts(text):
        add("artifact", f"Produce the paper's {artifact} artifact.",
            expected_artifacts=[artifact],
            obligations=[f"write the numbers shown in {artifact}"])
    if any(marker.group(0) for marker in _CLAIM_RE.finditer(text)):
        sentence = next(iter(_CLAIM_RE.finditer(text)), None)
        if sentence is not None:
            add("claim", _sentence_of(text, sentence.start(), sentence.end()) or
                "Match the paper's comparison claims.", verification_targets=["comparison"])
    return units


# --- heuristic evidence extraction (repo -> evidence channel) -------------


def _keywords_for(requirements: list[RequirementUnit]) -> dict[str, set[str]]:
    """Map requirement id -> lowercase keyword set used for evidence matching."""
    out: dict[str, set[str]] = {}
    for item in requirements:
        words = {word.lower() for word in _WORD_RE.findall(item.statement)}
        for extra in item.obligations + item.verification_targets + item.expected_artifacts:
            words.update(word.lower() for word in _WORD_RE.findall(extra))
        out[item.requirement_id] = {word for word in words if word not in _STOPWORDS}
    return out


def _structural_role(path: Path, text: str) -> str:
    suffix = path.suffix.lower()
    name = path.name.lower()
    if suffix in _CONFIG_EXTS or "config" in name:
        return "config"
    if name.startswith("readme") or suffix in (".md", ".rst", ".txt"):
        return "docs"
    if "test" in name or "tests" in {part.lower() for part in path.parts}:
        return "test"
    if suffix == ".sh":
        return "entrypoint"
    if "def " in text or "class " in text:
        return "defines_symbol"
    return "source"


def extract_evidence_from_repo(
    repo_root: str | Path,
    requirements: list[RequirementUnit],
    *,
    source_label: str = "",
    max_files: int = 400,
    max_file_bytes: int = 200_000,
    max_evidence: int = 30,
    snippet_chars: int = 220,
) -> list[EvidenceItem]:
    """Scan a related repository for content evidence tied to requirements."""
    root = Path(repo_root)
    if not root.is_dir():
        return []
    keyword_map = _keywords_for(requirements)
    all_keywords = set().union(*keyword_map.values()) if keyword_map else set()
    if not all_keywords:
        return []
    candidates: list[tuple[int, str, EvidenceItem]] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames
            if name not in _REPO_SKIP_DIRS and not name.startswith(".")
        )
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.suffix.lower() not in _REPO_TEXT_EXTS:
                continue
            scanned += 1
            if scanned > max_files:
                break
            try:
                if path.stat().st_size > max_file_bytes:
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            lowered = text.lower()
            matched = sorted(word for word in all_keywords if word in lowered)
            if not matched:
                continue
            rel = path.relative_to(root).as_posix()
            snippet_line = ""
            for line in text.splitlines():
                line_lower = line.lower()
                if any(word in line_lower for word in matched):
                    snippet_line = " ".join(line.split())[:snippet_chars]
                    break
            linked = sorted(
                rid for rid, words in keyword_map.items() if words & set(matched)
            )
            evidence = EvidenceItem(
                evidence_id=f"EV-{len(candidates) + 1:03d}",
                file_path=rel,
                snippet=snippet_line,
                why_relevant=f"matches {len(matched)} keyword(s) of "
                + ", ".join(linked[:3]),
                source=source_label or str(root),
                confidence=min(0.95, 0.3 + 0.1 * len(matched)),
                matched_keywords=matched[:10],
                structural_role=_structural_role(path, text),
            )
            candidates.append((len(matched), rel, evidence))
        if scanned > max_files:
            break
    candidates.sort(key=lambda row: (-row[0], row[1]))
    chosen = [item for _score, _rel, item in candidates[:max_evidence]]
    for index, item in enumerate(chosen, start=1):
        item.evidence_id = f"EV-{index:03d}"
    return chosen


# --- auto contract builder ------------------------------------------------


def build_contract_from_text(
    paper_text: str,
    paper_id: str,
    *,
    repo_root: str | Path | None = None,
    max_requirements: int = 30,
    max_evidence: int = 30,
) -> ImplementationContract:
    """Heuristic end-to-end contract: paper text -> requirements -> (repo) evidence."""
    requirements = infer_requirements_from_text(paper_text, max_requirements=max_requirements)
    evidence: list[EvidenceItem] = []
    if repo_root is not None:
        evidence = extract_evidence_from_repo(
            repo_root, requirements, max_evidence=max_evidence
        )
    keyword_map = _keywords_for(requirements)
    evidence_keywords = {item.evidence_id: set(item.matched_keywords) for item in evidence}

    work_packages: list[WorkPackage] = []
    for unit_type in UNIT_TYPES:
        members = [item for item in requirements if item.unit_type == unit_type]
        if not members:
            continue
        member_ids = {item.requirement_id for item in members}
        member_keywords: set[str] = set().union(*(keyword_map[rid] for rid in member_ids))
        linked_evidence = sorted(
            eid for eid, words in evidence_keywords.items() if words & member_keywords
        )
        work_packages.append(
            WorkPackage(
                work_package_id=f"WP-{unit_type.upper()}",
                goal=f"Implement the {unit_type} obligations of {paper_id or 'the paper'}",
                requirement_ids=[item.requirement_id for item in members],
                evidence_ids=linked_evidence,
                method_obligations=[ob for item in members for ob in item.obligations][:12],
                produces=sorted(
                    {art for item in members for art in item.expected_artifacts}
                ),
                grounding_status="grounded" if linked_evidence else "inferred",
            )
        )
    wp_by_req: dict[str, str] = {}
    for wp in work_packages:
        for rid in wp.requirement_ids:
            wp_by_req[rid] = wp.work_package_id

    file_contracts: list[FileContract] = []
    for item in evidence[:20]:
        linked_reqs = sorted(
            rid for rid, words in keyword_map.items() if words & set(item.matched_keywords)
        )
        primary_req = linked_reqs[0] if linked_reqs else ""
        wp_id = wp_by_req.get(primary_req, work_packages[0].work_package_id if work_packages else "")
        hooks = [f"python -m py_compile {item.file_path}"] if item.file_path.endswith(".py") else []
        file_contracts.append(
            FileContract(
                target_file=item.file_path,
                work_package_id=wp_id,
                purpose=item.why_relevant,
                requirement_ids=linked_reqs,
                evidence_ids=[item.evidence_id],
                method_obligations=[
                    ob for rid in linked_reqs[:1]
                    for req in requirements if req.requirement_id == rid
                    for ob in req.obligations
                ][:5],
                validation_hooks=hooks,
                review_points=["verify constants come from the paper or runtime computation"],
            )
        )
    provenance = [
        ProvenanceRecord(
            target_file=fc.target_file,
            work_package_id=fc.work_package_id,
            requirement_ids=list(fc.requirement_ids),
            evidence_ids=list(fc.evidence_ids),
            origin="adapted",
            note="seeded by heuristics from reference repository",
        )
        for fc in file_contracts
    ]
    result_targets = sorted(
        {art for item in requirements for art in item.expected_artifacts}
    )
    return ImplementationContract(
        paper_id=paper_id,
        requirements=requirements,
        evidence=evidence,
        work_packages=work_packages,
        file_contracts=file_contracts,
        provenance=provenance,
        validation_gates=[
            "every requirement is covered by a file contract",
            "reproduce script runs end to end from a clean environment",
        ],
        forbidden_shortcuts=[
            "hard-code numbers only stated in the paper without computing them",
            "skip ablations that the contract lists as verification targets",
        ],
        result_targets=result_targets,
    )
