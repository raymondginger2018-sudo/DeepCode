"""Sealed scan bundles, host-owned finding ids and "stopped != clean" semantics.

Borrowed (Apache-2.0) from ``openai/codex-security``:
``plugins/codex-security/references/scan-contract.md`` (sealed bundle),
``references/final-report.md`` ("a stopped scan with no findings is not a
clean-scan conclusion"), ``mcp-app/src/artifact-contracts.ts`` (host-owned
ids; drafts must not supply them) and the CLI cost-stop behaviour
(an interrupted scan keeps its findings but is *failed/stopped*, never clean).

DEEPCODE adaptation: pure functions over plain dicts; no model output is
trusted to declare its own terminal status, id or cleanliness.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

HOST_OWNED_FIELDS: tuple[str, ...] = ("finding_id", "occurrence_id", "fingerprint")
TERMINAL_STATUSES: tuple[str, ...] = ("completed", "stopped", "failed", "canceled")
SEVERITY_RANK = {"informational": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}

# Interrupt causes that mean "stopped" (kept work, incomplete) rather than "failed".
_STOP_CAUSES = frozenset(
    {
        "max_cost",
        "max_time",
        "deadline",
        "canceled",
        "cancelled",
        "user",
        "max_turns",
        "budget_usd",
    }
)


def _canonical(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_model_draft(draft: Mapping[str, Any]) -> list[str]:
    """Reject a model-authored draft that tries to supply host-owned fields."""

    errors: list[str] = []
    if not isinstance(draft, Mapping):
        return ["draft must be a mapping"]
    for name in HOST_OWNED_FIELDS:
        if name in draft and draft.get(name) not in (None, ""):
            errors.append(f"model draft must not supply host-owned field: {name}")
    if not str(draft.get("title") or "").strip():
        errors.append("draft requires a title")
    return errors


def allocate_finding_id(scan_id: str, index: int, title: str = "") -> str:
    digest = _sha256_text(f"{scan_id}|{index}|{title}")[:12]
    return f"csf_{digest}"


def allocate_occurrence_id(scan_id: str, index: int, location: str = "") -> str:
    digest = _sha256_text(f"{scan_id}|{index}|{location}")[:12]
    return f"occ_{digest}"


def host_assign_ids(
    scan_id: str, drafts: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Assign host ids to validated drafts; rejects drafts that carry their own."""

    out: list[dict[str, Any]] = []
    for index, draft in enumerate(drafts):
        errors = validate_model_draft(draft)
        if errors:
            raise ValueError("; ".join(errors))
        record = {k: v for k, v in draft.items() if k not in HOST_OWNED_FIELDS}
        record["finding_id"] = allocate_finding_id(
            scan_id, index, str(draft.get("title") or "")
        )
        record["occurrence_id"] = allocate_occurrence_id(
            scan_id, index, f"{draft.get('file_path', '')}:{draft.get('line', 0)}"
        )
        out.append(record)
    return out


def status_for_interrupt(cause: str) -> str:
    """Map a stop cause to a terminal status; an interrupt is never ``completed``."""

    value = str(cause or "").strip().lower()
    if value in _STOP_CAUSES:
        return "canceled" if value in {"canceled", "cancelled", "user"} else "stopped"
    return "failed"


def clean_scan_conclusion(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Whether a sealed bundle supports a "clean scan" conclusion.

    Only ``completed`` with zero findings is clean.  A stopped/failed scan with
    zero findings is *inconclusive*, never clean.
    """

    status = str(bundle.get("status") or "")
    findings = bundle.get("findings") or []
    if status == "completed" and not findings:
        return {
            "clean": True,
            "inconclusive": False,
            "reason": "completed scan with zero findings",
        }
    if status == "completed":
        return {
            "clean": False,
            "inconclusive": False,
            "reason": f"{len(findings)} finding(s)",
        }
    return {
        "clean": False,
        "inconclusive": True,
        "reason": f"scan status {status or 'unknown'!r} is not a completed scan; zero findings is inconclusive",
    }


def seal_scan(
    scan_id: str,
    *,
    status: str,
    findings: Iterable[Mapping[str, Any]] = (),
    manifest: Mapping[str, Any] | None = None,
    created_at: str = "",
    interrupt_cause: str = "",
) -> dict[str, Any]:
    """Build an immutable sealed bundle with SHA-256 digests."""

    status = str(status or "").strip().lower()
    if status not in TERMINAL_STATUSES:
        raise ValueError(f"terminal status required, got {status!r}")
    items = [dict(item) for item in findings]
    manifest_data = dict(manifest or {})
    if interrupt_cause:
        manifest_data["interrupt_cause"] = str(interrupt_cause)
    findings_digest = _sha256_text(_canonical(items))
    manifest_digest = _sha256_text(_canonical(manifest_data))
    bundle = {
        "kind": "deepcode.sealed_scan.v1",
        "scan_id": str(scan_id),
        "status": status,
        "sealed_at": created_at or datetime.now(UTC).isoformat(),
        "findings": items,
        "manifest": manifest_data,
        "digests": {"findings": findings_digest, "manifest": manifest_digest},
        "seal": _sha256_text(f"{scan_id}|{status}|{findings_digest}|{manifest_digest}"),
    }
    return bundle


def verify_seal(bundle: Mapping[str, Any]) -> bool:
    """Recompute digests; any tamper or missing field returns False."""

    try:
        items = bundle.get("findings")
        manifest_data = bundle.get("manifest")
        digests = bundle.get("digests")
        if (
            not isinstance(items, list)
            or not isinstance(manifest_data, Mapping)
            or not isinstance(digests, Mapping)
        ):
            return False
        findings_digest = _sha256_text(_canonical(items))
        manifest_digest = _sha256_text(_canonical(manifest_data))
        if (
            digests.get("findings") != findings_digest
            or digests.get("manifest") != manifest_digest
        ):
            return False
        expected = _sha256_text(
            f"{bundle.get('scan_id')}|{bundle.get('status')}|{findings_digest}|{manifest_digest}"
        )
        return bundle.get("seal") == expected
    except Exception:  # noqa: BLE001 - malformed bundle is simply not valid
        return False


def scan_exit_code(
    bundle: Mapping[str, Any], *, fail_on_severities: Iterable[str] = ()
) -> int:
    """CI exit contract: 0 pass, 1 threshold hit, 2 execution/target failure."""

    status = str(bundle.get("status") or "")
    if status in {"failed", "canceled", "stopped"}:
        return 2
    threshold = {str(s).strip().lower() for s in fail_on_severities if str(s).strip()}
    if threshold:
        floor = min(SEVERITY_RANK.get(s, 0) for s in threshold)
        for item in bundle.get("findings") or []:
            sev = str(item.get("severity") or "").strip().lower()
            if SEVERITY_RANK.get(sev, -1) >= floor:
                return 1
    return 0


__all__ = [
    "HOST_OWNED_FIELDS",
    "SEVERITY_RANK",
    "TERMINAL_STATUSES",
    "allocate_finding_id",
    "allocate_occurrence_id",
    "clean_scan_conclusion",
    "host_assign_ids",
    "scan_exit_code",
    "seal_scan",
    "status_for_interrupt",
    "validate_model_draft",
    "verify_seal",
]
