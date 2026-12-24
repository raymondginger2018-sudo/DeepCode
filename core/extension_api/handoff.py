"""Cross-module handoff + issue consolidation (Burp ``sendTo*`` pattern).

Artifacts (findings, PoCs, requests, notes) are handed to named targets such
as a report builder or a review queue without losing their payload or source,
and duplicate issues are folded by a per-issue consolidator rather than a
central hard-coded rule.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from core.extension_api.registration import Registration


@dataclass(frozen=True, slots=True)
class Artifact:
    kind: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    source: str = ""
    artifact_id: str = field(default_factory=lambda: f"art_{uuid.uuid4().hex[:16]}")

    def __post_init__(self) -> None:
        if not self.kind:
            raise ValueError("artifact kind must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "kind": self.kind,
            "payload": dict(self.payload),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class HandoffReceipt:
    target: str
    artifact_id: str
    accepted: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "artifact_id": self.artifact_id,
            "accepted": self.accepted,
            "detail": self.detail,
        }


class HandoffError(RuntimeError):
    """No handoff target is registered under the requested name."""


@runtime_checkable
class HandoffTarget(Protocol):
    @property
    def name(self) -> str: ...

    def accept(self, artifact: Artifact) -> HandoffReceipt: ...


class CallableTarget:
    """Convenience target wrapping a plain callable."""

    def __init__(
        self,
        name: str,
        handler: Callable[[Artifact], HandoffReceipt | None],
    ) -> None:
        if not name:
            raise ValueError("target name must be non-empty")
        self._name = name
        self._handler = handler

    @property
    def name(self) -> str:
        return self._name

    def accept(self, artifact: Artifact) -> HandoffReceipt:
        result = self._handler(artifact)
        if isinstance(result, HandoffReceipt):
            return result
        return HandoffReceipt(self._name, artifact.artifact_id, True)


class HandoffRegistry:
    """Named handoff targets with revocable registration and send history."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._targets: dict[str, HandoffTarget] = {}
        self._history: list[HandoffReceipt] = []

    def register(self, target: HandoffTarget) -> Registration:
        name = getattr(target, "name", "")
        if not isinstance(name, str) or not name:
            raise ValueError("handoff target must expose a non-empty name")
        if not callable(getattr(target, "accept", None)):
            raise TypeError("handoff target must implement accept(artifact)")
        with self._lock:
            if name in self._targets:
                raise ValueError(f"handoff target already registered: {name}")
            self._targets[name] = target

        def _revoke() -> None:
            with self._lock:
                if self._targets.get(name) is target:
                    self._targets.pop(name, None)

        return Registration(_revoke=_revoke, name=f"handoff:{name}")

    def register_callable(
        self, name: str, handler: Callable[[Artifact], HandoffReceipt | None]
    ) -> Registration:
        return self.register(CallableTarget(name, handler))

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._targets))

    def send_to(self, target_name: str, artifact: Artifact) -> HandoffReceipt:
        with self._lock:
            target = self._targets.get(target_name)
        if target is None:
            known = ", ".join(self.names()) or "(none)"
            raise HandoffError(
                f"unknown handoff target {target_name!r}; known: {known}"
            )
        receipt = target.accept(artifact)
        with self._lock:
            self._history.append(receipt)
        return receipt

    def history(self) -> tuple[HandoffReceipt, ...]:
        with self._lock:
            return tuple(self._history)


# ---------------------------------------------------------------------------
# Issue consolidation
# ---------------------------------------------------------------------------

_SEVERITY_RANK = {
    "informational": 0,
    "info": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}


@dataclass(frozen=True, slots=True)
class IssueRecord:
    fingerprint: str
    title: str
    severity: str = "medium"
    location: str = ""
    evidence: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "title": self.title,
            "severity": self.severity,
            "location": self.location,
            "evidence": list(self.evidence),
            "metadata": dict(self.metadata),
        }


class ConsolidationAction(StrEnum):
    MERGE = "merge"
    KEEP_EXISTING = "keep_existing"
    REPLACE_EXISTING = "replace_existing"


@dataclass(frozen=True, slots=True)
class ConsolidationResult:
    action: ConsolidationAction
    issue: IssueRecord


@runtime_checkable
class IssueConsolidator(Protocol):
    def consolidate(
        self, existing: IssueRecord, new: IssueRecord
    ) -> ConsolidationResult: ...


class DefaultIssueConsolidator:
    """Merge same-fingerprint issues: higher severity, union of evidence."""

    def consolidate(
        self, existing: IssueRecord, new: IssueRecord
    ) -> ConsolidationResult:
        if existing.fingerprint != new.fingerprint:
            return ConsolidationResult(ConsolidationAction.KEEP_EXISTING, existing)
        if _SEVERITY_RANK.get(new.severity.lower(), 0) > _SEVERITY_RANK.get(
            existing.severity.lower(), 0
        ):
            severity = new.severity
        else:
            severity = existing.severity
        evidence = tuple(dict.fromkeys((*existing.evidence, *new.evidence)))
        metadata = {**dict(existing.metadata), **dict(new.metadata)}
        merged = replace(
            existing,
            severity=severity,
            location=existing.location or new.location,
            evidence=evidence,
            metadata=metadata,
        )
        return ConsolidationResult(ConsolidationAction.MERGE, merged)


def merge_issue_list(
    issues: Iterable[IssueRecord],
    consolidator: IssueConsolidator | None = None,
) -> list[IssueRecord]:
    """Fold a stream of issues by fingerprint using ``consolidator``."""
    active = consolidator or DefaultIssueConsolidator()
    order: list[str] = []
    by_fp: dict[str, IssueRecord] = {}
    for issue in issues:
        existing = by_fp.get(issue.fingerprint)
        if existing is None:
            order.append(issue.fingerprint)
            by_fp[issue.fingerprint] = issue
            continue
        result = active.consolidate(existing, issue)
        if (
            result.action is ConsolidationAction.REPLACE_EXISTING
            or result.action is ConsolidationAction.MERGE
        ):
            by_fp[issue.fingerprint] = result.issue
    return [by_fp[fp] for fp in order]


__all__ = [
    "Artifact",
    "CallableTarget",
    "ConsolidationAction",
    "ConsolidationResult",
    "DefaultIssueConsolidator",
    "HandoffError",
    "HandoffReceipt",
    "HandoffRegistry",
    "HandoffTarget",
    "IssueConsolidator",
    "IssueRecord",
    "merge_issue_list",
]
