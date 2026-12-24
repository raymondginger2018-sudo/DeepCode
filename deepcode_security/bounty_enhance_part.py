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

try:
    from .bounty_enhance_common import (
        _FINDING_WRITABLE_CLAIM_FIELDS,
        _finding_dict,
        _now,
        ensure_fingerprint,
        ensure_tables,
        finding_occurrences,
        set_verification_level,
    )
except ImportError:
    from bounty_enhance import (
        _FINDING_WRITABLE_CLAIM_FIELDS,
        _finding_dict,
        _now,
        ensure_fingerprint,
        ensure_tables,
        finding_occurrences,
        set_verification_level,
    )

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


def validate_findings_payload(
    payload: Any, *, repo_root: str | None = None
) -> dict[str, Any]:
    """Strict findings-schema validation (deepcode_security.findings_schema)."""

    from deepcode_security.findings_schema import validate_findings

    return validate_findings(payload, repo_root=repo_root)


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
