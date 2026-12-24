"""Bounty-ledger enhancements inspired by the AIxCC/FuzzingBrain/Cloudflare agents.

Engine functions only (no MCP/CLI imports) so the MCP server and tests share
one implementation:

* :func:`reportability` — FuzzingBrain-style gate: ``ready`` / ``needs_review``
  / ``held`` / ``resolved`` with an explicit ``blocked_by`` list. A finding is
  only ``ready`` when it has evidence, independent verification at an
  authoritative level, a clear dedupe, visible content and no known upstream
  issue.
* :func:`score_finding` — Mantis Impact+Likelihood matrix with hard caps and
  a ``stale_evidence`` guard (a source change cannot raise a score).
* :func:`sync_surface_coverage` / :func:`update_coverage` — Cloudflare-style
  coverage ledger persisted next to the bounty artifacts (``coverage.json``).
* :func:`inspection_verdict` — Mantis ``check_change`` semantics for
  continuous sweeps: BLOCK on open HIGH/CRITICAL touching the change, REVIEW
  when coverage/verification is stale, PASS only when everything is current.
* :func:`import_external_findings` / :func:`import_sarif` /
  :func:`export_sarif` — external scanner text is cleaned and treated as
  intent-tier claims (never verdicts).
* :func:`budget_charge` / :func:`should_yield` — per-role caps and plateau
  yielding (FBv3 role budgets + plateau handoff).
"""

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

# Levels that count as an authoritative reproduction for a bounty finding.
AUTHORITATIVE_LEVELS = frozenset({TIER_3_SERVICE, "service", "domain_live"})
HOLD_UPSTREAM = frozenset(
    {"accepted", "fixed", "duplicate", "known_issue", "not_security", "rejected"}
)
RESOLVED_STATUSES = frozenset({"duplicate", "informative", "resolved", "rejected"})
# A finding that has already passed verification keeps that fact when the
# ledger moves it on to submission/triage/closure (its three lenses remain).
VERIFIED_STATUSES = frozenset(
    {"verified", "reported", "triaged", "resolved", "duplicate", "informative"}
)

COVERAGE_FILENAME = "coverage.json"
BUDGET_TABLE = "role_budgets"
SEVERITY_RANK = {
    "info": 0,
    "informational": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _row(conn: sqlite3.Connection, table: str, finding_id: int) -> sqlite3.Row | None:
    return conn.execute(f"SELECT * FROM {table} WHERE id = ?", (finding_id,)).fetchone()


def _latest_dedupe_clear(conn: sqlite3.Connection, finding_id: int) -> bool:
    try:
        row = conn.execute(
            "SELECT verdict FROM dedupe_checks WHERE finding_id = ? ORDER BY id DESC LIMIT 1",
            (finding_id,),
        ).fetchone()
    except sqlite3.Error:
        return False
    return bool(row is not None and row["verdict"] == "clear")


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


def reportability(
    conn: sqlite3.Connection,
    finding_id: int,
    *,
    current_snapshot: str = "",
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """FuzzingBrain-style reportability gate for one ledger finding."""

    ensure_tables(conn)
    row = _row(conn, "findings", finding_id)
    if row is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    data = dict(row)
    status = str(data.get("status") or "new").lower()
    level = str(data.get("verification_level") or "").strip().lower()
    upstream = str(data.get("upstream_status") or "").strip().lower()
    lenses = _latest_lenses(conn, finding_id)

    checks: dict[str, bool] = {
        "evidence": bool(str(data.get("evidence") or "").strip()),
        "visible_content": has_visible_content(data.get("title") or "")
        and has_visible_content(data.get("evidence") or data.get("title") or ""),
        "verified": status in VERIFIED_STATUSES
        and all(lenses.get(lens) == "pass" for lens in ("repro", "impact", "dedupe")),
        "verification_level": level in AUTHORITATIVE_LEVELS,
        "dedupe_clear": _latest_dedupe_clear(conn, finding_id),
        "new_upstream_issue": upstream not in HOLD_UPSTREAM
        and not str(data.get("upstream_url") or "").strip(),
        "not_resolved": status not in RESOLVED_STATUSES,
    }
    snapshot = current_snapshot or str(data.get("snapshot_id") or "")
    checks["snapshot_current"] = (
        not snapshot
        or not str(data.get("snapshot_id") or "")
        or str(data.get("snapshot_id")) == snapshot
    )
    from deepcode_security.bounty_r2_wiring import reportability_extras

    r2 = reportability_extras(conn, finding_id, data, repo_root=repo_root)
    checks.update(r2["checks"])
    blocked_by = [name for name, passed in checks.items() if not passed]
    reportable = not blocked_by
    if reportable:
        readiness = "ready"
    elif status in RESOLVED_STATUSES:
        readiness = "resolved"
    elif not checks["new_upstream_issue"]:
        readiness = "held"
    else:
        readiness = "needs_review"
    return {
        "ok": True,
        "finding_id": finding_id,
        "title": data.get("title") or "",
        "status": status,
        "verification_level": level,
        "readiness": readiness,
        "reportable": reportable,
        "checks": checks,
        "blocked_by": blocked_by,
        "risk": {
            "impact_score": int(data.get("impact_score") or 0),
            "likelihood_score": int(data.get("likelihood_score") or 0),
            "risk_score": float(data.get("risk_score") or 0),
            "stale_evidence": bool(data.get("stale_evidence")),
        },
        "r2": r2["details"],
    }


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


def score_finding(
    conn: sqlite3.Connection,
    finding_id: int,
    *,
    impact: int,
    likelihood: int,
    stale_evidence: bool = False,
    note: str = "",
) -> dict[str, Any]:
    """Mantis Impact(1-5) + Likelihood(1-5) matrix with hard caps.

    Hard rules:
    * likelihood 1 (purely theoretical) caps impact at 1;
    * ``stale_evidence`` never raises the score above the previously stored
      value (source moved on; keep the conservative score and flag it).
    """

    ensure_tables(conn)
    row = _row(conn, "findings", finding_id)
    if row is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    impact = max(1, min(5, int(impact)))
    likelihood = max(1, min(5, int(likelihood)))
    if likelihood == 1:
        impact = 1
    hazard = float(impact + likelihood)
    if stale_evidence:
        previous = float(row["risk_score"] or 0)
        if previous > 0:
            hazard = min(hazard, previous)
    band = _risk_band(hazard)
    conn.execute(
        "UPDATE findings SET impact_score = ?, likelihood_score = ?, risk_score = ?, "
        "stale_evidence = ?, score_note = ?, updated_at = ? WHERE id = ?",
        (
            impact,
            likelihood,
            hazard,
            1 if stale_evidence else 0,
            note,
            _now(),
            finding_id,
        ),
    )
    conn.commit()
    return {
        "ok": True,
        "finding_id": finding_id,
        "impact_score": impact,
        "likelihood_score": likelihood,
        "risk_score": hazard,
        "risk_band": band,
        "stale_evidence": bool(stale_evidence),
    }


def _risk_band(score: float) -> str:
    if score >= 8:
        return "critical"
    if score >= 6:
        return "high"
    if score >= 4:
        return "medium"
    return "low"


# ---------------------------------------------------------------------------
# Coverage ledger (persisted next to artifacts)
# ---------------------------------------------------------------------------


def coverage_path(artifacts_dir: str | Path) -> Path:
    return Path(artifacts_dir) / COVERAGE_FILENAME


def load_coverage(artifacts_dir: str | Path, domain: str = "") -> dict[str, Any] | None:
    path = coverage_path(artifacts_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if domain and data.get("target") != domain:
        return None
    return data


def save_coverage(artifacts_dir: str | Path, ledger: Mapping[str, Any]) -> Path:
    path = coverage_path(artifacts_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def sync_surface_coverage(
    artifacts_dir: str | Path,
    domain: str,
    surface: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create/refresh the domain coverage ledger from surface counts."""

    existing = load_coverage(artifacts_dir, domain) or {}
    fresh = build_domain_ledger(domain, surface)
    existing_units = {
        unit.get("coverage_id"): unit for unit in existing.get("units") or []
    }
    merged_units: list[dict[str, Any]] = []
    for unit in fresh["units"]:
        old = existing_units.get(unit["coverage_id"])
        if old and old.get("status") not in {"not_applicable"}:
            # Keep progress; refresh the asset count.
            old["asset_count"] = unit.get("asset_count", old.get("asset_count", 0))
            merged_units.append(old)
        else:
            merged_units.append(unit)
    ledger = {**fresh, "units": merged_units}
    save_coverage(artifacts_dir, ledger)
    return ledger


def update_coverage(
    artifacts_dir: str | Path,
    domain: str,
    coverage_id: str,
    *,
    status: str,
    agent_id: str | None = None,
    result_fingerprints: Iterable[str] = (),
    unresolved: Iterable[str] = (),
    deferred_reason: str = "",
) -> dict[str, Any]:
    """Update one unit (status transition) in the persisted ledger."""

    ledger = load_coverage(artifacts_dir, domain)
    if ledger is None:
        return {"ok": False, "error": "coverage ledger not found — run sync first"}
    found = None
    for unit in ledger.get("units") or []:
        if unit.get("coverage_id") == coverage_id:
            found = unit
            break
    if found is None:
        return {"ok": False, "error": f"unknown coverage_id {coverage_id!r}"}
    found["status"] = status
    if agent_id is not None:
        found["agent_id"] = agent_id
    if result_fingerprints:
        found["result_fingerprints"] = list(result_fingerprints)
    if unresolved:
        found["unresolved"] = list(unresolved)
    if deferred_reason:
        found["deferred_reason"] = deferred_reason
        found["agent_id"] = None
    if status == "candidate":
        found.setdefault("attempts", []).append(
            {
                "wave": found.get("wave", 1),
                "status": "candidate",
                "agent_id": agent_id or found.get("agent_id"),
                "result_fingerprints": list(result_fingerprints),
                "unresolved": list(unresolved),
            }
        )
    elif status in {"covered", "blocked"}:
        found.setdefault("attempts", []).append(
            {
                "wave": found.get("wave", 1),
                "status": status,
                "agent_id": agent_id or found.get("agent_id"),
                "result_fingerprints": []
                if status == "covered"
                else list(result_fingerprints),
                "unresolved": list(unresolved),
            }
        )
    if status != "candidate":
        found["result_fingerprints"] = []
    save_coverage(artifacts_dir, ledger)
    return {
        "ok": True,
        "coverage_id": coverage_id,
        "status": status,
        "errors": validate_ledger(ledger),
        "summary": ledger_summary(ledger),
    }


def coverage_summary(artifacts_dir: str | Path, domain: str = "") -> dict[str, Any]:
    ledger = load_coverage(artifacts_dir, domain)
    if ledger is None:
        return {"ok": False, "error": "no coverage ledger"}
    return {
        "ok": True,
        "target": ledger.get("target"),
        "errors": validate_ledger(ledger),
        "summary": ledger_summary(ledger),
        "units": ledger.get("units") or [],
    }


# ---------------------------------------------------------------------------
# Continuous inspection verdict (Mantis check_change semantics)
# ---------------------------------------------------------------------------


def _path_intersects(a: str, b: str) -> bool:
    left = str(a or "").replace("\\", "/").strip().lower()
    right = str(b or "").replace("\\", "/").strip().lower()
    if not left or not right:
        return False
    return left == right or left.endswith("/" + right) or right.endswith("/" + left)


def inspection_verdict(
    changed_files: Iterable[str],
    *,
    open_findings: Iterable[Mapping[str, Any]] = (),
    verified_snapshot: str = "",
    current_snapshot: str = "",
    uncovered_change: bool = False,
) -> dict[str, Any]:
    """PASS / REVIEW / BLOCK for a change set in a continuous sweep.

    BLOCK — an open HIGH/CRITICAL finding intersects the change.
    REVIEW — anything is unknown: the change is uncovered, the verification
    snapshot is stale, or lower-severity open findings intersect.
    PASS — every check ran and nothing known intersects the change.
    """

    changed = [str(item) for item in changed_files if str(item).strip()]
    reasons: list[str] = []
    verdict = "PASS"

    def raise_to(level: str, reason: str) -> None:
        nonlocal verdict
        order = {"PASS": 0, "REVIEW": 1, "BLOCK": 2}
        if order[level] > order[verdict]:
            verdict = level
        reasons.append(reason)

    if not changed:
        raise_to("REVIEW", "no changed files given: nothing to check, not a PASS")
    if uncovered_change:
        raise_to("REVIEW", "change is not covered by the audit baseline")
    if current_snapshot and verified_snapshot and verified_snapshot != current_snapshot:
        raise_to("REVIEW", "verification snapshot is stale for this change")

    for finding in open_findings:
        if not isinstance(finding, Mapping):
            continue
        status = str(finding.get("status") or "new").lower()
        if status in RESOLVED_STATUSES:
            continue
        fpath = str(finding.get("file_path") or finding.get("target") or "")
        if not any(_path_intersects(fpath, item) for item in changed):
            continue
        severity = str(finding.get("severity") or "").lower()
        rank = SEVERITY_RANK.get(severity, 0)
        if rank >= SEVERITY_RANK["high"]:
            raise_to(
                "BLOCK",
                f"open {severity} finding #{finding.get('id', '?')} intersects {fpath}",
            )
        else:
            raise_to(
                "REVIEW",
                f"open {severity or 'unknown'} finding #{finding.get('id', '?')} intersects {fpath}",
            )
    return {"verdict": verdict, "reasons": reasons, "changed": changed}


# ---------------------------------------------------------------------------
# External findings / SARIF import (intent tier, cleaned)
# ---------------------------------------------------------------------------


def _clean_text(value: Any) -> str:
    from core.harness.untrusted import clean_untrusted

    return clean_untrusted(str(value if value is not None else ""))


def import_external_findings(
    payload: Any,
    *,
    source: str = "external",
) -> dict[str, Any]:
    """Normalise external scanner findings into intent-tier claims.

    Text is cleaned (ANSI/Unicode/control + delimiter escaping), verdict
    fields are stripped (an external scanner cannot set a verdict), and every
    record must carry a visible title and a known severity.
    """

    if isinstance(payload, Mapping):
        records = payload.get("findings") or payload.get("results") or []
    elif isinstance(payload, list):
        records = payload
    else:
        return {
            "ok": False,
            "error": "payload must be a list or object with findings",
            "accepted": [],
            "rejected": [],
        }
    from deepcode_security.bounty_r2_wiring import sanitize_import_value

    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for index, raw in enumerate(records):
        if not isinstance(raw, Mapping):
            rejected.append({"index": index, "errors": ["record must be an object"]})
            continue
        claim = dict(raw)
        cleaned: dict[str, Any] = {}
        for key, value in claim.items():
            cleaned[key] = (
                sanitize_import_value(value) if isinstance(value, str) else value
            )
        tiered = {k: v for k, v in cleaned.items() if k not in VERDICT_FIELDS}
        title = str(tiered.get("title") or tiered.get("message") or "").strip()
        severity = normalize_severity(
            tiered.get("severity") or tiered.get("level") or "informational"
        )
        errors: list[str] = []
        if not title or not has_visible_content(title):
            errors.append("title/message must have visible content")
        if severity is None:
            errors.append("unknown severity")
        if errors:
            rejected.append({"index": index, "errors": errors})
            continue
        record = {
            "title": title,
            "severity": severity,
            "description": str(
                tiered.get("description") or tiered.get("message") or ""
            ),
            "file_path": str(tiered.get("file_path") or tiered.get("path") or ""),
            "line": int(tiered.get("line") or tiered.get("start_line") or 0)
            if str(tiered.get("line") or tiered.get("start_line") or "0").isdigit()
            else 0,
            "fingerprint": str(
                tiered.get("fingerprint")
                or tiered.get("source_id")
                or f"{source}:{index}"
            ),
            "vuln_type": str(
                tiered.get("vuln_type")
                or tiered.get("rule_id")
                or tiered.get("cwe")
                or ""
            ),
            "source": _clean_text(source),
            "trust_tier": TIER_INTENT,
            "priority_hint": tiered.get("priority_hint") or "",
        }
        accepted.append(record)
    return {
        "ok": not rejected,
        "source": source,
        "accepted": accepted,
        "rejected": rejected,
        "count": len(accepted),
    }


def import_sarif(document: Mapping[str, Any] | str) -> dict[str, Any]:
    """Convert a SARIF 2.1 document into external finding records."""

    from deepcode_security.bounty_r2_wiring import sanitize_import_value

    if isinstance(document, str):
        try:
            document = json.loads(document)
        except ValueError as exc:
            return {"ok": False, "error": f"invalid SARIF JSON: {exc}", "findings": []}
    if not isinstance(document, Mapping):
        return {"ok": False, "error": "SARIF must be an object", "findings": []}
    records: list[dict[str, Any]] = []
    level_to_severity = {"error": "high", "warning": "medium", "note": "low"}
    for run in document.get("runs") or []:
        if not isinstance(run, Mapping):
            continue
        driver = (
            ((run.get("tool") or {}).get("driver") or {})
            if isinstance(run.get("tool"), Mapping)
            else {}
        )
        tool_name = (
            sanitize_import_value(driver.get("name") or "sarif")
            if isinstance(driver, Mapping)
            else "sarif"
        )
        for result in run.get("results") or []:
            if not isinstance(result, Mapping):
                continue
            message = (
                result.get("message")
                if isinstance(result.get("message"), Mapping)
                else {}
            )
            location: Mapping[str, Any] = {}
            first = result.get("locations") or []
            if first and isinstance(first[0], Mapping):
                physical = first[0].get("physicalLocation") or {}
                if isinstance(physical, Mapping):
                    location = physical
            artifact = (
                location.get("artifactLocation")
                if isinstance(location.get("artifactLocation"), Mapping)
                else {}
            )
            region = (
                location.get("region")
                if isinstance(location.get("region"), Mapping)
                else {}
            )
            uri = str(artifact.get("uri") or "")
            uri = uri.removeprefix("file:///")
            records.append(
                {
                    "title": sanitize_import_value(
                        message.get("text") or result.get("ruleId") or "SARIF finding"
                    ),
                    "message": sanitize_import_value(message.get("text") or ""),
                    "severity": level_to_severity.get(
                        str(result.get("level") or "").lower(), "medium"
                    ),
                    "rule_id": sanitize_import_value(result.get("ruleId") or ""),
                    "file_path": sanitize_import_value(uri),
                    "start_line": int(region.get("startLine") or 0),
                    "end_line": int(
                        region.get("endLine") or region.get("startLine") or 0
                    ),
                    "source": sanitize_import_value(tool_name),
                }
            )
    return {"ok": True, "findings": records, "count": len(records)}


def export_sarif(findings: Iterable[Mapping[str, Any]]) -> str:
    """SARIF export using the injection-safe renderer."""

    return render_sarif(findings)


# ---------------------------------------------------------------------------
# Per-role budget + plateau yield
# ---------------------------------------------------------------------------


def budget_charge(
    conn: sqlite3.Connection,
    target: str,
    role: str,
    *,
    tokens: int = 0,
    turns: int = 0,
    seconds: float = 0.0,
    progress: bool = True,
    max_budget: float = 0.0,
    mcp_servers: str = "",
) -> dict[str, Any]:
    """Charge a role's budget; report exhaustion, plateau and one grace turn.

    Accounting goes through ``core.budget_grace.BudgetController`` (the
    per-role row is the persisted ceiling/state) and ``StallDetector`` (the
    consecutive no-progress streak). When the ceiling is crossed the first
    time one **grace turn** is granted so the role can save partial results;
    later over-ceiling charges stay ``ok=False`` with ``grace_turn=False``.
    """

    from core.budget_grace import (
        BudgetController,
        BudgetLimits,
        BudgetState,
        StallDetector,
    )

    ensure_tables(conn)
    defaults = DEFAULT_ROLE_BUDGETS.get(
        role, {"max_turns": 20, "max_tokens": 150_000, "timeout_s": 600}
    )
    row = conn.execute(
        f"SELECT * FROM {BUDGET_TABLE} WHERE target = ? AND role = ?", (target, role)
    ).fetchone()
    if row is None:
        conn.execute(
            f"INSERT INTO {BUDGET_TABLE} (target, role, max_turns, max_tokens, timeout_s, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                target,
                role,
                defaults["max_turns"],
                defaults["max_tokens"],
                defaults["timeout_s"],
                _now(),
            ),
        )
        row = conn.execute(
            f"SELECT * FROM {BUDGET_TABLE} WHERE target = ? AND role = ?",
            (target, role),
        ).fetchone()
    used_turns = int(row["used_turns"]) + int(turns)
    used_tokens = int(row["used_tokens"]) + int(tokens)
    elapsed = float(row["elapsed_s"]) + float(seconds)
    no_progress = 0 if progress else int(row["no_progress_turns"]) + 1
    streak = 0 if progress else int(row["stall_streak"] or 0) + 1
    detector = StallDetector(threshold=3)
    detector.no_progress = streak
    stalled = detector.stalled()
    controller = BudgetController(
        BudgetLimits(
            max_wall_seconds=float(row["timeout_s"]),
            max_tokens=int(row["max_tokens"]),
            max_steps=int(row["max_turns"]),
            max_llm_calls=0,
            max_node_visits=0,
        ),
        BudgetState(
            elapsed_s=elapsed,
            tokens=used_tokens,
            steps=used_turns,
            grace_used=bool(row["grace_used"] or 0),
        ),
    )
    exceeded = controller.exceeded()
    grace_turn = controller.grace_turn() if exceeded else False
    conn.execute(
        f"UPDATE {BUDGET_TABLE} SET used_turns = ?, used_tokens = ?, elapsed_s = ?, "
        "no_progress_turns = ?, stall_streak = ?, grace_used = ?, updated_at = ? WHERE id = ?",
        (
            used_turns,
            used_tokens,
            elapsed,
            no_progress,
            streak,
            1 if controller.state.grace_used else 0,
            _now(),
            row["id"],
        ),
    )
    conn.commit()
    remaining_turns = max(0, int(row["max_turns"]) - used_turns)
    remaining_tokens = max(0, int(row["max_tokens"]) - used_tokens)
    remaining_seconds = max(0, int(row["timeout_s"] - elapsed))
    yield_recommended = no_progress >= 3
    from deepcode_security.bounty_r2_wiring import (
        budget_cost_estimate,
        budget_key_policy,
        record_budget_observation,
    )

    if tokens and progress:
        record_budget_observation(conn, target, role, int(tokens), created_at=_now())
    result = {
        "ok": not exceeded,
        "target": target,
        "role": role,
        "exceeded": exceeded,
        "exceeded_reason": controller.exceeded_reason(),
        "grace_turn": grace_turn,
        "remaining": {
            "turns": remaining_turns,
            "tokens": remaining_tokens,
            "seconds": remaining_seconds,
        },
        "no_progress_turns": no_progress,
        "stalled": stalled,
        "yield_recommended": yield_recommended,
        "cost_model": budget_cost_estimate(conn, target, role),
    }
    if max_budget > 0 or mcp_servers.strip():
        result["key_policy"] = budget_key_policy(max_budget, mcp_servers)
    return result


def should_yield(
    conn: sqlite3.Connection, target: str, role: str, *, threshold: int = 3
) -> bool:
    """True when a role has plateaued and should hand its slot to the next target."""

    ensure_tables(conn)
    row = conn.execute(
        f"SELECT no_progress_turns FROM {BUDGET_TABLE} WHERE target = ? AND role = ?",
        (target, role),
    ).fetchone()
    return bool(row is not None and int(row["no_progress_turns"]) >= threshold)


# ---------------------------------------------------------------------------
# 2026-12-17 wiring: evidence/lifecycle, independent verifier, threat model,
# ranking/scope, claim tiers, patch gate, tiered reproduction, schema check.
# ---------------------------------------------------------------------------

_FINDING_WRITABLE_CLAIM_FIELDS = ("title", "notes", "vuln_type", "severity", "evidence")


def _finding_dict(conn: sqlite3.Connection, finding_id: int) -> dict[str, Any] | None:
    row = _row(conn, "findings", finding_id)
    return dict(row) if row is not None else None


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


def observe_finding(
    conn: sqlite3.Connection,
    finding_id: int,
    *,
    run_id: str = "",
    event_type: str = "SCAN",
    status: str = "",
    snapshot_id: str = "",
    observed_at: str = "",
) -> dict[str, Any]:
    """Record one cross-run occurrence for a ledger finding.

    * persists the fingerprint when the row lacks one;
    * stores the discovery snapshot when none is recorded yet;
    * reports ``reopened=True`` when a FIXED/DISMISSED (resolved / duplicate /
      informative) finding is seen again, or when the code snapshot changed
      after a VERIFIED verdict (Mantis staleness rule — the row is flagged
      ``stale_evidence`` and the new snapshot replaces the old one);
    * appends the audit row to ``finding_occurrences`` (bounty_evidence).
    """

    from deepcode_security import findings_lifecycle as lifecycle
    from deepcode_security.bounty_evidence import record_occurrence

    ensure_tables(conn)
    data = _finding_dict(conn, finding_id)
    if data is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    fp = ensure_fingerprint(conn, finding_id)["fingerprint"]
    current_norm = lifecycle.normalize_status(data.get("status"))
    incoming = lifecycle.normalize_status(status or data.get("status"))
    stored_snapshot = str(data.get("snapshot_id") or "").strip()
    new_snapshot = str(snapshot_id or "").strip()
    reopened = False
    event = str(event_type or "SCAN").upper()
    snap = stored_snapshot or new_snapshot
    if new_snapshot and not stored_snapshot:
        conn.execute(
            "UPDATE findings SET snapshot_id = ? WHERE id = ?",
            (new_snapshot, finding_id),
        )
        conn.commit()
    elif new_snapshot and stored_snapshot and new_snapshot != stored_snapshot:
        if incoming == "VERIFIED":
            reopened = True
            event = "REOPEN"
            incoming = "REOPENED"
        conn.execute(
            "UPDATE findings SET snapshot_id = ?, stale_evidence = ?, updated_at = ? WHERE id = ?",
            (
                new_snapshot,
                1 if reopened else int(data.get("stale_evidence") or 0),
                _now(),
                finding_id,
            ),
        )
        conn.commit()
        snap = new_snapshot
    if (
        not reopened
        and current_norm in ("FIXED", "DISMISSED")
        and incoming
        in (
            "OPEN",
            "REOPENED",
            "VERIFIED",
        )
    ):
        reopened = True
        event = "REOPEN"
        incoming = "REOPENED"
    occurrence_id = record_occurrence(
        conn,
        finding_id,
        run_id=run_id,
        event_type=event,
        status="REOPENED" if reopened else str(status or data.get("status") or ""),
        severity=str(data.get("severity") or ""),
        confidence=int(data.get("risk_score") or 0),
        observed_at=observed_at or _now(),
    )
    return {
        "ok": True,
        "finding_id": finding_id,
        "fingerprint": fp,
        "occurrence_id": occurrence_id,
        "snapshot_id": snap,
        "reopened": reopened,
        "event_type": event,
    }


def finding_occurrences(conn: sqlite3.Connection, finding_id: int) -> dict[str, Any]:
    from deepcode_security.bounty_evidence import occurrence_summary

    ensure_tables(conn)
    return occurrence_summary(conn, finding_id)


def _poc_candidate(
    data: Mapping[str, Any], payload: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    start = data.get("start_line")
    candidate: dict[str, Any] = {
        "title": data.get("title") or "",
        "file_path": data.get("file_path") or data.get("evidence") or "",
        "vulnerability_type": data.get("vuln_type") or "unknown",
        "vulnerability_id": data.get("fingerprint") or f"finding-{data.get('id')}",
        "vulnerable_snippet": data.get("evidence") or data.get("title") or "",
        "analysis": data.get("notes")
        or data.get("evidence")
        or data.get("title")
        or "",
        "severity": str(data.get("severity") or "medium").upper(),
        "start_line": int(start or 1),
        "end_line": int(data.get("end_line") or start or 1),
        "confidence": int(data.get("confidence") or 0),
    }
    if isinstance(payload, Mapping):
        candidate.update(dict(payload))
    return candidate


def poc_gate_finding(
    conn: sqlite3.Connection,
    finding_id: int,
    workspace: str | None,
    *,
    payload: Mapping[str, Any] | None = None,
    timeout: int = 120,
    skip_exploit: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    """Run the executable PoC gate (``.exploit/exploit.sh``) for a finding."""

    from deepcode_security import bounty_evidence as evidence

    ensure_tables(conn)
    data = _finding_dict(conn, finding_id)
    if data is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    if not workspace or not Path(workspace).is_dir():
        return {
            "ok": False,
            "status": "NO_WORKSPACE",
            "reason": "workspace is not a directory",
        }
    candidate = _poc_candidate(data, payload)
    result = evidence.poc_gate(
        str(workspace), candidate, timeout=int(timeout), skip_exploit=bool(skip_exploit)
    )
    from deepcode_security.bounty_r2_wiring import classify_verify_evidence

    exploit = result.get("exploit") if isinstance(result.get("exploit"), dict) else {}
    exit_code = exploit.get("exit_code")
    ev = classify_verify_evidence(
        str(exploit.get("stdout") or ""),
        str(exploit.get("stderr") or ""),
        returncode=exit_code if isinstance(exit_code, int) else None,
    )
    if ev["class"]:
        result["evidence_class"] = ev["class"]
        result["evidence_reason"] = ev["reason"]
        if ev["retry_recommended"]:
            result["retry_recommended"] = True
            conn.execute(
                "UPDATE findings SET evidence_class = ? WHERE id = ?",
                (ev["class"], finding_id),
            )
            conn.commit()
    if apply:
        level_result = None
        if result.get("ok"):
            level_result = set_verification_level(
                conn,
                finding_id,
                TIER_3_SERVICE,
                lens="repro",
                verdict="pass",
                note=str(result.get("reason") or ""),
            )
        occurrence_id = evidence.record_occurrence(
            conn,
            finding_id,
            event_type="POC",
            status=str(result.get("status") or ""),
            severity=str(data.get("severity") or ""),
            confidence=int(result.get("confidence") or 0),
            observed_at=_now(),
        )
        result = {
            **result,
            "applied": {
                "verification_level": level_result,
                "occurrence_id": occurrence_id,
            },
        }
    return result


def load_threat_model_file(directory: str | Path | None) -> Any:
    """Load ``<directory>/THREAT_MODEL.md`` when present; else ``None``."""

    from deepcode_security.threat_model import load_threat_model

    if not directory:
        return None
    path = Path(directory) / "THREAT_MODEL.md"
    if not path.is_file():
        return None
    try:
        return load_threat_model(path)
    except OSError:
        return None


def load_org_context_file(directory: str | Path | None) -> Any:
    """Load ``<directory>/ORG_CONTEXT.md`` when present; else ``None``."""

    from core.org_context import find_org_context

    if not directory:
        return None
    return find_org_context(directory)


def org_veto_finding(
    conn: sqlite3.Connection,
    finding_id: int,
    ctx: Any,
    *,
    source_contradicts: bool = False,
) -> dict[str, Any]:
    """Apply the org context's ``Out of scope`` veto to one ledger finding."""

    from core.org_context import org_veto

    ensure_tables(conn)
    data = _finding_dict(conn, finding_id)
    if data is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    candidate = {
        "title": data.get("title") or "",
        "description": data.get("description")
        or data.get("notes")
        or data.get("evidence")
        or "",
        "root_cause": data.get("root_cause") or data.get("notes") or "",
        "analysis": data.get("notes") or "",
        "vuln_type": data.get("vuln_type") or "",
        "severity": data.get("severity") or "",
    }
    complete_path = bool(
        str(data.get("file_path") or data.get("evidence") or "").strip()
    )
    veto = org_veto(
        candidate,
        ctx,
        source_contradicts=bool(source_contradicts),
        complete_source_path=complete_path,
    )
    return {"ok": True, "finding_id": finding_id, **veto}


def threat_veto_finding(
    conn: sqlite3.Connection,
    finding_id: int,
    model: Any,
    *,
    source_contradicts: bool = False,
) -> dict[str, Any]:
    """Apply the threat model's ``Not wanted`` veto to one ledger finding."""

    from deepcode_security.threat_model import not_wanted_veto, validation_conditions

    ensure_tables(conn)
    data = _finding_dict(conn, finding_id)
    if data is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    candidate = {
        "title": data.get("title") or "",
        "description": data.get("description")
        or data.get("notes")
        or data.get("evidence")
        or "",
        "root_cause": data.get("root_cause") or data.get("notes") or "",
        "analysis": data.get("notes") or "",
        "vuln_type": data.get("vuln_type") or "",
        "severity": data.get("severity") or "",
    }
    complete_path = bool(
        str(data.get("file_path") or data.get("evidence") or "").strip()
    )
    veto = not_wanted_veto(
        candidate,
        model,
        source_contradicts=bool(source_contradicts),
        complete_source_path=complete_path,
    )
    return {
        "ok": True,
        "finding_id": finding_id,
        **veto,
        "validation_conditions": validation_conditions(model),
    }


def gate_extras(
    conn: sqlite3.Connection,
    finding_id: int,
    *,
    adir: str | Path | None = None,
    workspace: str | Path | None = None,
    run_poc: bool = False,
    threat_model: Any = None,
    org_context: Any = None,
    payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Extra evidence-gate blocks wired into ``bounty_finding_gate``.

    Always computes the fingerprint and occurrence summary. When a
    ``THREAT_MODEL.md`` exists next to the artifacts (or ``threat_model`` is
    supplied) the ``Not wanted`` veto is evaluated and a veto adds a blocking
    ``threat_veto`` entry. When an ``ORG_CONTEXT.md`` exists (or ``org_context``
    is supplied) the ``Out of scope`` veto is evaluated and adds a blocking
    ``org_veto`` entry. When an exploit script exists (or ``run_poc``) the
    executable PoC gate runs.
    """

    ensure_tables(conn)
    extras: dict[str, Any] = {
        "fingerprint": ensure_fingerprint(conn, finding_id).get("fingerprint", ""),
        "occurrences": finding_occurrences(conn, finding_id),
    }
    ws = workspace or adir
    blocking: list[str] = []
    model = threat_model if threat_model is not None else load_threat_model_file(adir)
    if model is None:
        model = load_threat_model_file(ws)
    if model is not None:
        veto = threat_veto_finding(conn, finding_id, model)
        extras["threat_model"] = {"present": True, "veto": veto}
        if veto.get("veto"):
            blocking.append("threat_veto")
    ctx = org_context if org_context is not None else load_org_context_file(adir)
    if ctx is None:
        ctx = load_org_context_file(ws)
    if ctx is not None:
        org = org_veto_finding(conn, finding_id, ctx)
        extras["org_context"] = {"present": True, "veto": org}
        if org.get("veto"):
            blocking.append("org_veto")
    if blocking:
        extras["blocking"] = blocking
    exploit_exists = bool(ws and (Path(ws) / ".exploit" / "exploit.sh").is_file())
    if ws and (run_poc or exploit_exists):
        extras["poc"] = poc_gate_finding(
            conn, finding_id, str(ws), payload=payload, skip_exploit=False, apply=False
        )
    return extras


# -- independent verifier ---------------------------------------------------


def verifier_input(
    conn: sqlite3.Connection,
    finding_id: int,
    *,
    threat_model: Any = None,
    org_context: Any = None,
    candidate: Mapping[str, Any] | None = None,
    prior_confirmed: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the independent-verifier input (finder prose stripped)."""

    from deepcode_security.independent_verifier import prepare_verifier_input

    ensure_tables(conn)
    data = _finding_dict(conn, finding_id)
    if data is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    base: dict[str, Any] = {
        "finding_id": finding_id,
        "title": data.get("title") or "",
        "severity": data.get("severity") or "",
        "status": data.get("status") or "",
        "vuln_type": data.get("vuln_type") or "",
        "fingerprint": data.get("fingerprint")
        or ensure_fingerprint(conn, finding_id)["fingerprint"],
        "file_path": data.get("file_path") or "",
        "evidence": data.get("evidence") or "",
    }
    if isinstance(candidate, Mapping):
        base.update(dict(candidate))
    if prior_confirmed is None:
        rows = conn.execute(
            "SELECT fingerprint, title, notes FROM findings "
            "WHERE target_id = ? AND id != ? AND status IN "
            "('verified','reported','triaged','resolved','fixed')",
            (data.get("target_id"), finding_id),
        ).fetchall()
        prior_confirmed = [
            {
                "fingerprint": r["fingerprint"],
                "title": r["title"],
                "root_cause": r["notes"],
            }
            for r in rows
        ]
    tm = None
    if threat_model is not None:
        tm = (
            threat_model.to_dict()
            if hasattr(threat_model, "to_dict")
            else dict(threat_model)
        )
    prepared = prepare_verifier_input(
        base, threat_model=tm, prior_confirmed=prior_confirmed
    )
    if org_context is not None:
        from core.org_context import verifier_context

        prepared["org_context"] = verifier_context(org_context)
    return {"ok": True, "finding_id": finding_id, **prepared}


def apply_verifier_verdict(
    conn: sqlite3.Connection, finding_id: int, payload: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Normalise a verifier reply and apply it to the ledger finding."""

    from deepcode_security.bounty_evidence import record_occurrence
    from deepcode_security.independent_verifier import parse_verifier_verdict, verdict_to_status

    ensure_tables(conn)
    data = _finding_dict(conn, finding_id)
    if data is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    parsed = parse_verifier_verdict(payload)
    decision = str(parsed["decision"])
    status = verdict_to_status(decision).lower()
    conn.execute(
        "INSERT INTO verifications (finding_id, lens, verdict, note, created_at) "
        "VALUES (?,?,?,?,?)",
        (finding_id, "independent", decision, str(parsed.get("reason") or ""), _now()),
    )
    conn.execute(
        "UPDATE findings SET status = ?, updated_at = ? WHERE id = ?",
        (status, _now(), finding_id),
    )
    conn.commit()
    occurrence_id = record_occurrence(
        conn,
        finding_id,
        event_type="VERIFIER",
        status=status,
        severity=str(data.get("severity") or ""),
        observed_at=_now(),
    )
    return {
        "ok": bool(parsed["ok"]),
        "finding_id": finding_id,
        "decision": decision,
        "status": status,
        "reason": parsed.get("reason", ""),
        "record": parsed.get("record", {}),
        "occurrence_id": occurrence_id,
    }


def tiered_verify(
    conn: sqlite3.Connection,
    finding_id: int,
    *,
    structural_reachable: bool | None = None,
    micro: bool | None = None,
    subsystem: bool | None = None,
    service: bool | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Record tiered reproduction (Tier 0-3); only Tier 3 can verify."""

    from deepcode_security.independent_verifier import tiered_reproduction

    ensure_tables(conn)
    data = _finding_dict(conn, finding_id)
    if data is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    result = tiered_reproduction(
        structural_reachable=structural_reachable,
        run_micro=(lambda: bool(micro)) if micro is not None else None,
        run_subsystem=(lambda: bool(subsystem)) if subsystem is not None else None,
        run_service=(lambda: bool(service)) if service is not None else None,
    )
    level = ""
    if service is not None:
        level = TIER_3_SERVICE
    elif subsystem is not None:
        level = TIER_2_SUBSYSTEM
    elif micro is not None:
        level = TIER_1_MICRO
    elif structural_reachable is not None:
        level = TIER_0_STRUCTURAL
    verdict = str(result.verdict)
    conn.execute(
        "INSERT INTO verifications (finding_id, lens, verdict, note, created_at, level) "
        "VALUES (?,?,?,?,?,?)",
        (
            finding_id,
            "tiered_repro",
            verdict.lower(),
            note or result.reason,
            _now(),
            level,
        ),
    )
    conn.execute(
        "UPDATE findings SET status = ?, updated_at = ? WHERE id = ?",
        (verdict.lower(), _now(), finding_id),
    )
    conn.commit()
    level_result = None
    if result.authoritative and verdict == "VERIFIED":
        level_result = set_verification_level(
            conn,
            finding_id,
            TIER_3_SERVICE,
            lens="repro",
            verdict="pass",
            note=note or result.reason,
        )
    return {
        "ok": True,
        "finding_id": finding_id,
        "verdict": verdict,
        "status": verdict.lower(),
        "authoritative": bool(result.authoritative),
        "reason": result.reason,
        "level": level,
        "runs": [run.to_dict() for run in result.runs],
        "level_result": level_result,
    }


def patch_gate_finding(
    conn: sqlite3.Connection,
    finding_id: int,
    *,
    baseline_reproduced: bool,
    patched_reproduced: bool,
    tests_passed: bool,
    build_passed: bool = True,
    source_unchanged_outside_patch: bool = True,
) -> dict[str, Any]:
    """Evaluate the three-gate patch verification and persist its status."""

    from deepcode_security.independent_verifier import patch_gate, patch_status

    ensure_tables(conn)
    data = _finding_dict(conn, finding_id)
    if data is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    gate = patch_gate(
        baseline_reproduced=baseline_reproduced,
        patched_reproduced=patched_reproduced,
        tests_passed=tests_passed,
        build_passed=build_passed,
        source_unchanged_outside_patch=source_unchanged_outside_patch,
    )
    status = patch_status(gate)
    # R2 patch_ladder: mirror the gate outcome into the typed validation enum
    # so callers get a stable machine-readable result next to patch_status.
    from deepcode_security.patch_ladder import ValidationResult

    if not build_passed:
        ladder_result = ValidationResult.BUILD_FAILED
    elif not patched_reproduced:
        ladder_result = ValidationResult.BUG_DETECTED
    elif not tests_passed:
        ladder_result = ValidationResult.FUNCTION_TEST_FAILED
    elif not baseline_reproduced:
        ladder_result = ValidationResult.REPLAY_FAILED
    else:
        ladder_result = ValidationResult.BUG_FREE
    conn.execute(
        "UPDATE findings SET patch_status = ?, updated_at = ? WHERE id = ?",
        (status, _now(), finding_id),
    )
    conn.commit()
    return {
        "finding_id": finding_id,
        "patch_status": status,
        "ladder_result": ladder_result.value,
        **gate.to_dict(),
    }


# -- evidence tiers ---------------------------------------------------------


def apply_claim_to_finding(
    conn: sqlite3.Connection,
    finding_id: int,
    claim: Mapping[str, Any],
    *,
    trust_tier: str = "",
    source_path: str = "",
) -> dict[str, Any]:
    """Apply a tiered claim to a ledger finding (non-code tiers never verdict)."""

    from deepcode_security.evidence_tiers import (
        TIER_INTENT,
        apply_claim,
        filter_claim,
        normalize_tier,
        score_adjustment,
        tier_from_path,
    )

    ensure_tables(conn)
    data = _finding_dict(conn, finding_id)
    if data is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    if str(trust_tier or "").strip():
        tier = normalize_tier(trust_tier)
    elif source_path:
        tier = tier_from_path(source_path)
    else:
        tier = TIER_INTENT  # external claims default to the weakest tier
    stored_tiers: list[dict[str, Any]] = []
    raw_tiers = data.get("claim_tiers") or "[]"
    try:
        parsed = json.loads(raw_tiers) if isinstance(raw_tiers, str) else raw_tiers
        if isinstance(parsed, list):
            stored_tiers = parsed
    except ValueError:
        stored_tiers = []
    current = {**data, "claim_tiers": list(stored_tiers)}
    merged = apply_claim(current, claim, tier)
    filtered = filter_claim(claim, tier)
    updates: dict[str, Any] = {}
    for key in _FINDING_WRITABLE_CLAIM_FIELDS:
        if key in filtered and key in data and filtered[key] != data.get(key):
            updates[key] = filtered[key]
    tiers = list(merged.get("claim_tiers") or [])
    updates["claim_tiers"] = json.dumps(tiers, ensure_ascii=False)
    updates["trust_tier"] = tier
    assignments = ", ".join(f"{key} = ?" for key in updates)
    conn.execute(
        f"UPDATE findings SET {assignments}, updated_at = ? WHERE id = ?",
        [*updates.values(), _now(), finding_id],
    )
    conn.commit()
    return {
        "ok": True,
        "finding_id": finding_id,
        "trust_tier": tier,
        "applied": sorted(key for key in updates if key != "claim_tiers"),
        "claim_tiers": tiers,
        "score_delta": score_adjustment(claim, tier),
    }


# -- findings schema --------------------------------------------------------


def validate_findings_payload(
    payload: Any, *, repo_root: str | None = None
) -> dict[str, Any]:
    """Strict findings-schema validation (deepcode_security.findings_schema)."""

    from deepcode_security.findings_schema import validate_findings

    return validate_findings(payload, repo_root=repo_root)


# -- ranking / scope over a target workspace --------------------------------


def _resolve_workspace(workspace: str | Path | None) -> Path | None:
    if not workspace:
        return None
    path = Path(workspace).expanduser()
    return path.resolve() if path.is_dir() else None


def rank_workspace(
    workspace: str | Path,
    *,
    max_slices: int = 20,
    accept_symlinks: bool = False,
    skip_symlinks: bool = False,
) -> dict[str, Any]:
    """Deterministic 5-signal ranking with symlink policy applied first."""

    from deepcode_security.audit_ranking import rank_targets, scan_target_tree

    root = _resolve_workspace(workspace)
    if root is None:
        return {"ok": False, "error": f"workspace is not a directory: {workspace}"}
    files, report = scan_target_tree(
        root, accept_symlinks=accept_symlinks, skip_symlinks=skip_symlinks
    )
    if report.stopped:
        return {
            "ok": False,
            "error": report.message,
            "exit_code": report.exit_code,
            "symlinks": report.to_dict(),
        }
    payload = rank_targets(root, max_slices=max_slices)
    payload["coverage"]["symlinks"] = report.to_dict()
    payload["ok"] = True
    return payload


def sinks_workspace(
    workspace: str | Path,
    *,
    max_sinks: int = 200,
    accept_symlinks: bool = False,
    skip_symlinks: bool = False,
) -> dict[str, Any]:
    """Entrypoint/sink inventory with the symlink policy applied."""

    from deepcode_security.audit_ranking import scan_target_tree, sink_inventory

    root = _resolve_workspace(workspace)
    if root is None:
        return {"ok": False, "error": f"workspace is not a directory: {workspace}"}
    files, report = scan_target_tree(
        root, accept_symlinks=accept_symlinks, skip_symlinks=skip_symlinks
    )
    if report.stopped:
        return {
            "ok": False,
            "error": report.message,
            "exit_code": report.exit_code,
            "symlinks": report.to_dict(),
        }
    sinks = sink_inventory(root, files=files, max_sinks=max_sinks)
    return {
        "ok": True,
        "sinks": sinks,
        "count": len(sinks),
        "symlinks": report.to_dict(),
    }


def workspace_snapshot(workspace: str | Path) -> dict[str, Any]:
    from deepcode_security.audit_ranking import compute_snapshot_id

    root = _resolve_workspace(workspace)
    if root is None:
        return {"ok": False, "error": f"workspace is not a directory: {workspace}"}
    return {"ok": True, "snapshot_id": compute_snapshot_id(root)}


def arch_profile_workspace(
    workspace: str | Path, *, persist: bool = False
) -> dict[str, Any]:
    from deepcode_security.audit_scope import build_arch_profile

    root = _resolve_workspace(workspace)
    if root is None:
        return {"ok": False, "error": f"workspace is not a directory: {workspace}"}
    profile = build_arch_profile(root, persist=persist)
    return {"ok": True, "profile": profile}


def impact_workspace(
    workspace: str | Path,
    changed_files: Iterable[str],
    *,
    max_neighbors: int = 10,
) -> dict[str, Any]:
    from deepcode_security.audit_scope import impact_candidates

    root = _resolve_workspace(workspace)
    if root is None:
        return {"ok": False, "error": f"workspace is not a directory: {workspace}"}
    result = impact_candidates(root, changed_files, max_neighbors=max_neighbors)
    return {
        "ok": True,
        "changed": result.changed,
        "symbols": result.symbols,
        "neighbors": result.neighbors,
        "truncated": result.truncated,
    }


def prune_workspace(files: Iterable[str]) -> dict[str, Any]:
    from deepcode_security.audit_scope import is_prunable

    decisions = []
    for path in files:
        decision = is_prunable(path)
        decisions.append(
            {
                "path": path,
                "prunable": bool(decision.prunable),
                "reason": decision.reason,
            }
        )
    return {"ok": True, "decisions": decisions}


__all__ = [
    "AUTHORITATIVE_LEVELS",
    "BUDGET_TABLE",
    "COVERAGE_FILENAME",
    "HOLD_UPSTREAM",
    "apply_claim_to_finding",
    "apply_verifier_verdict",
    "arch_profile_workspace",
    "budget_charge",
    "coverage_path",
    "coverage_summary",
    "ensure_fingerprint",
    "ensure_tables",
    "export_sarif",
    "finding_occurrences",
    "gate_extras",
    "impact_workspace",
    "import_external_findings",
    "import_sarif",
    "inspection_verdict",
    "load_coverage",
    "load_org_context_file",
    "load_threat_model_file",
    "observe_finding",
    "org_veto_finding",
    "patch_gate_finding",
    "poc_gate_finding",
    "prune_workspace",
    "rank_workspace",
    "reportability",
    "save_coverage",
    "score_finding",
    "set_verification_level",
    "should_yield",
    "sinks_workspace",
    "sync_surface_coverage",
    "threat_veto_finding",
    "tiered_verify",
    "update_coverage",
    "validate_findings_payload",
    "verifier_input",
    "workspace_snapshot",
]
