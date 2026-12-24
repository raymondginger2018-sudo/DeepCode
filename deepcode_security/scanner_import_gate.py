"""Scanner import gate: every imported row yields evidence or a numbered exclusion.

Borrowed (Apache-2.0) from ``openai/codex-security``:
``docs/scanner-imports/README.md`` — imports need a stable provider + source
key, and every row must produce evidence or a numbered, reasoned exclusion;
silent drops are refused.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from typing import Any

MAX_EXCLUSIONS = 10_000


def _evidence_of(row: Mapping[str, Any]) -> list[Any]:
    evidence: list[Any] = []
    for key in ("code_evidence", "evidence", "snippet", "vulnerable_snippet"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            evidence.append(value.strip())
        elif isinstance(value, (list, tuple)):
            evidence.extend(item for item in value if item not in (None, "", {}, []))
    return evidence


def _row_exclusion_reason(row: Mapping[str, Any]) -> str:
    for key in ("exclusion", "exclusion_reason", "skip_reason", "ignore_reason"):
        value = row.get(key)
        if value is True:
            return "excluded"
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def imported_fingerprint(row: Mapping[str, Any]) -> str:
    source = str(row.get("source") or row.get("scanner") or "").strip().lower()
    key = str(
        row.get("source_id") or row.get("external_id") or row.get("id") or ""
    ).strip()
    raw = f"{source}|{key}|{row.get('file_path', '')}|{row.get('line', row.get('start_line', ''))}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def check_import_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    evidence_resolver: Callable[[Mapping[str, Any]], Any] | None = None,
    exclusion_reasons: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    """Validate an import batch.

    Returns ``accepted`` (normalised rows with evidence), ``exclusions``
    (numbered, reasoned), and ``errors``.  ``ok`` is False whenever any row
    would otherwise be silently dropped or lacks a stable source key.
    """

    accepted: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    errors: list[str] = []
    seen_keys: dict[tuple[str, str], int] = {}
    items = list(rows)
    for index, row in enumerate(items, start=1):
        if not isinstance(row, Mapping):
            errors.append(f"row {index}: not an object")
            continue
        source = str(row.get("source") or row.get("scanner") or "").strip().lower()
        source_key = str(
            row.get("source_id") or row.get("external_id") or row.get("id") or ""
        ).strip()
        if not source or not source_key:
            errors.append(f"row {index}: missing stable source or source_id key")
            continue
        key = (source, source_key)
        if key in seen_keys:
            errors.append(
                f"row {index}: duplicate source key {source}:{source_key} (first at row {seen_keys[key]})"
            )
            continue
        seen_keys[key] = index

        reason = _row_exclusion_reason(row)
        if not reason and exclusion_reasons and index in exclusion_reasons:
            reason = str(exclusion_reasons[index] or "").strip()
        evidence = _evidence_of(row)
        if not evidence and evidence_resolver is not None and not reason:
            try:
                resolved = evidence_resolver(row)
            except Exception:  # noqa: BLE001 - resolver failure must not drop the row
                resolved = None
            if isinstance(resolved, str) and resolved.strip():
                evidence = [resolved.strip()]
            elif isinstance(resolved, (list, tuple)):
                evidence = [item for item in resolved if item not in (None, "", {}, [])]
        if evidence:
            accepted.append(
                {
                    "source": source,
                    "source_id": source_key,
                    "fingerprint": imported_fingerprint(row),
                    "title": str(row.get("title") or row.get("message") or "").strip(),
                    "file_path": str(
                        row.get("file_path") or row.get("file") or ""
                    ).strip(),
                    "line": int(row.get("line") or row.get("start_line") or 0 or 0),
                    "evidence": evidence[:5],
                    "metadata": {
                        k: row.get(k)
                        for k in (
                            "scanner",
                            "scanner_severity",
                            "cwe",
                            "labels",
                            "triage_status",
                        )
                        if k in row
                    },
                }
            )
            continue
        if reason:
            if len(exclusions) >= MAX_EXCLUSIONS:
                errors.append(f"row {index}: too many exclusions")
                continue
            exclusions.append(
                {
                    "number": len(exclusions) + 1,
                    "row": index,
                    "source": source,
                    "source_id": source_key,
                    "reason": reason,
                }
            )
            continue
        errors.append(
            f"row {index}: no evidence and no exclusion reason (silent drop refused)"
        )
    return {
        "ok": not errors,
        "total": len(items),
        "accepted": accepted,
        "exclusions": exclusions,
        "errors": errors,
    }


__all__ = ["MAX_EXCLUSIONS", "check_import_rows", "imported_fingerprint"]
