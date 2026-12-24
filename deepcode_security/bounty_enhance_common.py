"""Shared constants/types for bounty_enhance and its split modules."""

from __future__ import annotations

from __future__ import annotations
import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from deepcode_security.coverage_ledger import (
    build_domain_ledger,
    ledger_summary,
    validate_ledger,
)
from deepcode_security.evidence_tiers import TIER_INTENT, VERDICT_FIELDS
from deepcode_security.findings_schema import has_visible_content, normalize_severity
from deepcode_security.independent_verifier import (
    DEFAULT_ROLE_BUDGETS,
    TIER_0_STRUCTURAL,
    TIER_1_MICRO,
    TIER_2_SUBSYSTEM,
    TIER_3_SERVICE,
)
from deepcode_security.report_safety import render_sarif


_FINDING_WRITABLE_CLAIM_FIELDS = ("title", "notes", "vuln_type", "severity", "evidence")


def _finding_dict(conn: sqlite3.Connection, finding_id: int) -> dict[str, Any] | None:
    row = _row(conn, "findings", finding_id)
    return dict(row) if row is not None else None


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_fingerprint(conn: sqlite3.Connection, finding_id: int) -> dict[str, Any]:
    """Compute and persist the stable lifecycle fingerprint for a finding."""

    from deepcode_security.bounty_evidence import fingerprint_finding

    ensure_tables(conn)
    data = _finding_dict(conn, finding_id)
    if data is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    fp = str(data.get("fingerprint") or "").strip()
    if not fp:
        fp = fingerprint_finding(data)
        conn.execute(
            "UPDATE findings SET fingerprint = ? WHERE id = ?", (fp, finding_id)
        )
        conn.commit()
    return {"ok": True, "finding_id": finding_id, "fingerprint": fp}


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Add the columns/tables the enhancement layer needs (idempotent)."""

    def _columns(table: str) -> set[str]:
        try:
            return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.Error:
            return set()

    finding_cols = _columns("findings")
    additions = {
        "verification_level": "TEXT DEFAULT ''",
        "upstream_status": "TEXT DEFAULT ''",
        "upstream_url": "TEXT DEFAULT ''",
        "trust_tier": "TEXT DEFAULT 'code'",
        "snapshot_id": "TEXT DEFAULT ''",
        "impact_score": "INTEGER DEFAULT 0",
        "likelihood_score": "INTEGER DEFAULT 0",
        "risk_score": "REAL DEFAULT 0",
        "stale_evidence": "INTEGER DEFAULT 0",
        "score_note": "TEXT DEFAULT ''",
        "fingerprint": "TEXT DEFAULT ''",
        "vuln_type": "TEXT DEFAULT ''",
        "claim_tiers": "TEXT DEFAULT '[]'",
        "patch_status": "TEXT DEFAULT ''",
        "evidence_class": "TEXT DEFAULT ''",
    }
    for name, ddl in additions.items():
        if finding_cols and name not in finding_cols:
            conn.execute(f"ALTER TABLE findings ADD COLUMN {name} {ddl}")
    verif_cols = _columns("verifications")
    if verif_cols and "level" not in verif_cols:
        conn.execute("ALTER TABLE verifications ADD COLUMN level TEXT DEFAULT ''")
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {BUDGET_TABLE} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT '',
            max_turns INTEGER NOT NULL DEFAULT 20,
            used_turns INTEGER NOT NULL DEFAULT 0,
            max_tokens INTEGER NOT NULL DEFAULT 150000,
            used_tokens INTEGER NOT NULL DEFAULT 0,
            timeout_s INTEGER NOT NULL DEFAULT 600,
            elapsed_s REAL NOT NULL DEFAULT 0,
            no_progress_turns INTEGER NOT NULL DEFAULT 0,
            grace_used INTEGER NOT NULL DEFAULT 0,
            stall_streak INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT '',
            UNIQUE(target, role)
        )
        """
    )
    budget_cols = _columns(BUDGET_TABLE)
    for name, ddl in (
        ("grace_used", "INTEGER NOT NULL DEFAULT 0"),
        ("stall_streak", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if budget_cols and name not in budget_cols:
            conn.execute(f"ALTER TABLE {BUDGET_TABLE} ADD COLUMN {name} {ddl}")
    # Append-only cross-run occurrence tracking (bounty_evidence).
    from deepcode_security.bounty_evidence import ensure_occurrence_table

    ensure_occurrence_table(conn)
    from deepcode_security.bounty_r2_wiring import ensure_r2_tables

    ensure_r2_tables(conn)
    conn.commit()


def finding_occurrences(conn: sqlite3.Connection, finding_id: int) -> dict[str, Any]:
    from deepcode_security.bounty_evidence import occurrence_summary

    ensure_tables(conn)
    return occurrence_summary(conn, finding_id)


def set_verification_level(
    conn: sqlite3.Connection,
    finding_id: int,
    level: str,
    *,
    lens: str = "repro",
    verdict: str = "pass",
    note: str = "",
) -> dict[str, Any]:
    """Record a verification level (and optionally a lens verdict)."""

    aliases = {
        "structural": TIER_0_STRUCTURAL,
        "structural_precheck": TIER_0_STRUCTURAL,
        "micro": TIER_1_MICRO,
        "micro_harness": TIER_1_MICRO,
        "subsystem": TIER_2_SUBSYSTEM,
        "subsystem_interface": TIER_2_SUBSYSTEM,
        "service": TIER_3_SERVICE,
        "domain_live": TIER_3_SERVICE,
        "full_service": TIER_3_SERVICE,
    }
    level = aliases.get(
        str(level or "").strip().lower(), str(level or "").strip().lower()
    )
    valid = {TIER_0_STRUCTURAL, TIER_1_MICRO, TIER_2_SUBSYSTEM, TIER_3_SERVICE}
    if level not in valid:
        return {"ok": False, "error": f"level must be one of {sorted(valid)}"}
    ensure_tables(conn)
    row = _row(conn, "findings", finding_id)
    if row is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    try:
        conn.execute(
            "INSERT INTO verifications (finding_id, lens, verdict, note, created_at, level) "
            "VALUES (?,?,?,?,?,?)",
            (finding_id, lens, verdict, note, _now(), level),
        )
    except sqlite3.Error:
        pass
    conn.execute(
        "UPDATE findings SET verification_level = ?, updated_at = ? WHERE id = ?",
        (level, _now(), finding_id),
    )
    conn.commit()
    authoritative = level in AUTHORITATIVE_LEVELS
    # Only an authoritative reproduction may promote a passed chain to verified.
    if authoritative and verdict == "pass":
        lenses = _latest_lenses(conn, finding_id)
        if all(lenses.get(name) == "pass" for name in ("repro", "impact", "dedupe")):
            conn.execute(
                "UPDATE findings SET status = 'verified', updated_at = ? WHERE id = ?",
                (_now(), finding_id),
            )
            conn.commit()
    return {
        "ok": True,
        "finding_id": finding_id,
        "verification_level": level,
        "authoritative": authoritative,
        "status": (dict(_row(conn, "findings", finding_id) or {}) or {}).get("status"),
    }


AUTHORITATIVE_LEVELS = frozenset({TIER_3_SERVICE, "service", "domain_live"})


BUDGET_TABLE = "role_budgets"


def _latest_lenses(conn: sqlite3.Connection, finding_id: int) -> dict[str, str]:
    try:
        rows = conn.execute(
            "SELECT lens, verdict FROM verifications WHERE finding_id = ? ORDER BY id DESC",
            (finding_id,),
        ).fetchall()
    except sqlite3.Error:
        return {}
    latest: dict[str, str] = {}
    for row in rows:
        latest.setdefault(row["lens"], row["verdict"])
    return latest


def _row(conn: sqlite3.Connection, table: str, finding_id: int) -> sqlite3.Row | None:
    return conn.execute(f"SELECT * FROM {table} WHERE id = ?", (finding_id,)).fetchone()
