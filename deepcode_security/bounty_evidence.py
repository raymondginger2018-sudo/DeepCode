"""Bounty-ledger evidence helpers built on the CodeMender-inspired modules.

Pure SQLite/JSON helpers (no MCP import) so both the bounty MCP server and the
CLI can call them:

* :func:`fingerprint_finding` — stable dedupe key for a ledger finding;
* :func:`record_occurrence` — append-only cross-run occurrence tracking in the
  ``finding_occurrences`` table (created on demand);
* :func:`poc_gate` — executable PoC verdict (``.exploit/exploit.sh``) mapped
  onto the ledger's verification vocabulary;
* :func:`export_findings` — sanitised Markdown/HTML/CSV/SARIF report.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import Any

from deepcode_security.findings_lifecycle import compute_fingerprint, normalize_status
from deepcode_security.report_safety import export_report
from deepcode_security.verify_poc import (
    PocConventionError,
    evaluate_verification,
    validate_report_finding,
)

_OCCURRENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS finding_occurrences (
    occurrence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id INTEGER NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL DEFAULT 'VERIFY',
    status TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT '',
    confidence INTEGER NOT NULL DEFAULT 0,
    observed_at TEXT NOT NULL DEFAULT ''
);
"""


def ensure_occurrence_table(conn: sqlite3.Connection) -> None:
    conn.executescript(_OCCURRENCE_SCHEMA)


def fingerprint_finding(finding: Mapping[str, Any]) -> str:
    """Stable fingerprint for a bounty ledger finding mapping."""

    return compute_fingerprint(
        file_path=str(finding.get("file_path") or finding.get("target") or ""),
        vuln_type=str(finding.get("vuln_type") or finding.get("cwe") or ""),
        snippet=str(
            finding.get("vulnerable_snippet")
            or finding.get("evidence")
            or finding.get("notes")
            or ""
        ),
        title=str(finding.get("title") or ""),
    )


def record_occurrence(
    conn: sqlite3.Connection,
    finding_id: int,
    *,
    run_id: str = "",
    event_type: str = "VERIFY",
    status: str = "",
    severity: str = "",
    confidence: int = 0,
    observed_at: str = "",
) -> int:
    """Append one occurrence row; returns the occurrence id.

    The ledger's existing ``findings`` row is left untouched (append-only), so
    historical scans and verifications stay auditable.
    """

    ensure_occurrence_table(conn)
    cursor = conn.execute(
        "INSERT INTO finding_occurrences "
        "(finding_id, run_id, event_type, status, severity, confidence, observed_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            finding_id,
            run_id,
            event_type,
            normalize_status(status),
            severity,
            int(confidence or 0),
            observed_at,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def occurrence_summary(conn: sqlite3.Connection, finding_id: int) -> dict[str, Any]:
    ensure_occurrence_table(conn)
    rows = conn.execute(
        "SELECT event_type, status, severity, confidence, observed_at "
        "FROM finding_occurrences WHERE finding_id = ? ORDER BY occurrence_id",
        (finding_id,),
    ).fetchall()
    events = [dict(row) for row in rows]
    return {
        "finding_id": finding_id,
        "seen_count": len(events),
        "first_seen": events[0]["observed_at"] if events else "",
        "last_seen": events[-1]["observed_at"] if events else "",
        "reopened": any(event["status"] == "REOPENED" for event in events),
        "events": events,
    }


def poc_gate(
    workspace: str,
    finding: Mapping[str, Any],
    *,
    timeout: int = 120,
    skip_exploit: bool = False,
) -> dict[str, Any]:
    """Validate a finding payload and decide whether its PoC proves it.

    Returns ``{"ok", "status", "confidence", "reason", "exploit"}``. A
    ``PocConventionError`` becomes ``ok=False`` with the message instead of an
    exception so the caller (MCP tool or CLI) can report it as data.
    """

    try:
        cleaned = validate_report_finding(finding)
    except PocConventionError as exc:
        return {"ok": False, "status": "INVALID", "reason": str(exc)}
    verdict = evaluate_verification(
        workspace, cleaned, timeout=timeout, skip_exploit=skip_exploit
    )
    return {
        "ok": verdict["status"] == "VERIFIED",
        "status": verdict["status"],
        "confidence": verdict["confidence"],
        "reason": verdict["reason"],
        "exploit": verdict.get("exploit"),
        "finding": cleaned,
    }


def export_findings(
    findings: list[Mapping[str, Any]],
    *,
    fmt: str = "markdown",
    path: str | None = None,
) -> str:
    """Sanitised report export (delegates to :mod:`deepcode_security.report_safety`)."""

    return export_report(findings, fmt=fmt, path=path)


__all__ = [
    "ensure_occurrence_table",
    "export_findings",
    "fingerprint_finding",
    "occurrence_summary",
    "poc_gate",
    "record_occurrence",
]
