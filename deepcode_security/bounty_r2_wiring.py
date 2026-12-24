"""Bounty R2 wiring: glue between the R2 evidence/context modules and the
bounty MCP ledger.

Each helper is called from ``bounty_mcp`` / ``bounty_enhance`` so the bounty
pipeline actually exercises the R2 capabilities:

* verify/tiered-verify classification of infrastructure failures and witness
  capture (sandbox_evidence, WitnessLedger, citation_verify);
* reportability checks for citation validity, witness integrity, and
  infrastructure failures (bounty_enhance.reportability);
* deterministic internal duplicate short-circuit (review_protocol);
* surface-build artifact safety + content-hash coverage (safe_read, cost_model);
* import sanitization (llm_egress);
* budget cost-model calibration + key policy (cost_model, llm_key_policy);
* report-gate egress scan + prompt-guard clauses (llm_egress, prompt_guards);
* recon quiescence (agent_lifecycle.QuiescenceGate).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from core.agent_lifecycle import QuiescenceGate
from deepcode_security.citation_verify import check_citations, parse_citation
from core.cost_model import (
    MIN_CREDIBLE_OBSERVATION,
    CostModel,
    CoverageIndex,
    content_fingerprint,
)
from deepcode_security.llm_egress import sanitize_egress, scan_egress, scrub_secrets
from deepcode_security.llm_key_policy import LLMKeyPolicy
from deepcode_security.prompt_guards import ANTI_PATCH_HACK_CLAUSE, ATTRIBUTION_RULES
from deepcode_security.review_protocol import deterministic_dedupe
from core.safe_read import MAX_FILE_BYTES
from core.sandbox_evidence import (
    ENV_FAILURE,
    EVIDENCE_TRUNCATED,
    HARNESS_FAILURE,
    classify_sandbox_output,
)
from deepcode_security.witness_ledger import WitnessEntry, WitnessLedger, content_hash

RETRY_VERDICT = "retry"
INFRA_CLASSES: frozenset[str] = frozenset(
    {HARNESS_FAILURE, ENV_FAILURE, EVIDENCE_TRUNCATED}
)

WITNESS_TABLE = "finding_witnesses"
BUDGET_OBS_TABLE = "budget_observations"

_SURFACE_SKIP = frozenset(
    {"surface.md", "surface.json", "coverage.json", ".surface_hashes.json"}
)


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------


def ensure_r2_tables(conn: sqlite3.Connection) -> None:
    """Create the R2 tables (idempotent; safe on minimal test schemas)."""

    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {WITNESS_TABLE} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            finding_id INTEGER NOT NULL,
            witness_id TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT '',
            sha256 TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {BUDGET_OBS_TABLE} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT '',
            tokens INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT ''
        )
        """
    )


# ---------------------------------------------------------------------------
# 1. Verify / evidence classification
# ---------------------------------------------------------------------------


def classify_verify_evidence(
    output: str = "",
    note: str = "",
    *,
    expected_nonce: str = "",
    returncode: int | None = None,
) -> dict[str, Any]:
    """Classify a verification run's output; infra/truncation suggests retry."""

    text = (output or "").strip()
    if not text:
        return {"class": "", "retry_recommended": False, "reason": ""}
    res = classify_sandbox_output(
        output,
        note or "",
        expected_nonce=expected_nonce,
        returncode=returncode,
    )
    return {
        "class": res["class"],
        "retry_recommended": res["class"] in INFRA_CLASSES,
        "reason": res["reason"],
    }


def effective_verdict(verdict: str, evidence_class: str) -> str:
    """A 'fail' caused by infrastructure/truncation is stored as ``retry``."""

    value = (verdict or "").strip().lower()
    if value == "fail" and evidence_class in INFRA_CLASSES:
        return RETRY_VERDICT
    return value


def note_with_class(note: str, evidence_class: str) -> str:
    body = (note or "").strip()
    if not evidence_class or evidence_class not in INFRA_CLASSES:
        return body
    prefix = f"[infra:{evidence_class}]"
    return f"{prefix} {body}".strip()


# ---------------------------------------------------------------------------
# Witness ledger
# ---------------------------------------------------------------------------


def parse_witness_payload(
    payload: Any, *, kind_default: str = "evidence"
) -> list[dict[str, str]]:
    """Accept JSON string / list of strings / list of {kind, content}."""

    if payload is None or payload == "":
        return []
    data = payload
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except ValueError:
            return [{"kind": kind_default, "content": text}]
    if isinstance(data, Mapping):
        data = [data]
    out: list[dict[str, str]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, str) and item.strip():
                out.append({"kind": kind_default, "content": item})
            elif isinstance(item, Mapping):
                content = str(item.get("content") or item.get("text") or "").strip()
                if content:
                    out.append(
                        {
                            "kind": str(item.get("kind") or kind_default),
                            "content": content,
                        }
                    )
    return out


def witness_record(
    conn: sqlite3.Connection,
    finding_id: int,
    kind: str,
    content: str,
    *,
    created_at: str = "",
) -> dict[str, Any]:
    """Persist one witness (content addressed) for a finding."""

    ensure_r2_tables(conn)
    text = (content or "").strip()
    if not text:
        return {"ok": False, "error": "witness content is empty"}
    ledger = WitnessLedger(input_id=str(finding_id))
    witness_id = ledger.add(kind or "evidence", text, context=str(finding_id))
    entry = ledger.get(witness_id)
    conn.execute(
        f"INSERT INTO {WITNESS_TABLE} "
        "(finding_id, witness_id, kind, sha256, content, created_at) VALUES (?,?,?,?,?,?)",
        (
            finding_id,
            witness_id,
            entry.kind if entry else (kind or "evidence"),
            entry.sha256 if entry else content_hash(text),
            text,
            created_at,
        ),
    )
    conn.commit()
    return {
        "ok": True,
        "finding_id": finding_id,
        "witness_id": witness_id,
        "sha256": entry.sha256 if entry else content_hash(text),
    }


def witness_verify(conn: sqlite3.Connection, finding_id: int) -> dict[str, Any]:
    """Recompute hashes for every stored witness; any mismatch fails closed."""

    ensure_r2_tables(conn)
    rows = conn.execute(
        f"SELECT witness_id, kind, sha256, content FROM {WITNESS_TABLE} "
        "WHERE finding_id = ? ORDER BY id",
        (finding_id,),
    ).fetchall()
    if not rows:
        return {"ok": True, "count": 0, "intact": True, "problems": []}
    ledger = WitnessLedger(input_id=str(finding_id))
    ids: list[str] = []
    for row in rows:
        wid = str(row["witness_id"])
        ledger.entries[wid] = WitnessEntry(
            witness_id=wid,
            kind=str(row["kind"]),
            content=str(row["content"]),
            context=str(finding_id),
            sha256=str(row["sha256"]),
        )
        ids.append(wid)
    res = ledger.verify_citations(ids)
    return {
        "ok": bool(res["ok"]),
        "count": len(rows),
        "intact": bool(res["ok"]),
        "problems": res["problems"],
    }


# ---------------------------------------------------------------------------
# Citation helpers
# ---------------------------------------------------------------------------

_LOCATOR_SPLIT = re.compile(r"[\s,;]+")


def extract_locators(*texts: Any) -> list[str]:
    """Pull ``path:line[:symbol]`` tokens out of free text fields."""

    out: list[str] = []
    for text in texts:
        if not text:
            continue
        for token in _LOCATOR_SPLIT.split(str(text)):
            cleaned = token.strip("`'\"()[]{}.,;")
            if cleaned and parse_citation(cleaned) and cleaned not in out:
                out.append(cleaned)
    return out


def check_finding_evidence_citations(
    finding: Mapping[str, Any],
    repo_root: str | os.PathLike[str] | None,
    *,
    max_problems: int = 5,
) -> dict[str, Any]:
    """Validate citations appearing in a finding's evidence/notes against disk."""

    locators = extract_locators(
        finding.get("evidence"), finding.get("notes"), finding.get("file_path")
    )
    if not locators:
        return {
            "ok": True,
            "checked": 0,
            "problems": [],
            "unverifiable": [],
            "skipped": "no locators",
        }
    if not repo_root or not Path(repo_root).is_dir():
        return {
            "ok": True,
            "checked": 0,
            "problems": [],
            "unverifiable": [],
            "skipped": "no repo root",
        }
    return check_citations(locators, repo_root, max_problems=max_problems)


def _repo_root_for(conn: sqlite3.Connection, finding_id: int) -> str | None:
    try:
        row = conn.execute(
            "SELECT t.repo_ref FROM findings f JOIN targets t ON t.id = f.target_id "
            "WHERE f.id = ?",
            (finding_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    ref = str(row["repo_ref"] or "").strip()
    return ref if ref and Path(ref).is_dir() else None


# ---------------------------------------------------------------------------
# 2. Reportability checks
# ---------------------------------------------------------------------------


def reportability_extras(
    conn: sqlite3.Connection,
    finding_id: int,
    data: Mapping[str, Any],
    *,
    repo_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Compute the R2 checks merged into ``bounty_enhance.reportability``."""

    evidence_class = str(data.get("evidence_class") or "").strip()
    witness = witness_verify(conn, finding_id)
    root = repo_root if repo_root is not None else _repo_root_for(conn, finding_id)
    citation = check_finding_evidence_citations(data, root)
    checks = {
        "no_infrastructure_failure": evidence_class not in INFRA_CLASSES,
        "witness_intact": bool(witness["intact"]),
        "citation_valid": bool(citation["ok"]),
    }
    details = {
        "evidence_class": evidence_class,
        "witness": witness,
        "citation": citation,
    }
    return {"checks": checks, "details": details}


# ---------------------------------------------------------------------------
# 3. Deterministic internal dedupe
# ---------------------------------------------------------------------------


def internal_duplicate_check(
    conn: sqlite3.Connection, finding_id: int
) -> list[dict[str, Any]]:
    """Compare a finding against same-target findings with the dedupe chain."""

    try:
        rows = conn.execute(
            "SELECT id, title, evidence FROM findings WHERE target_id = "
            "(SELECT target_id FROM findings WHERE id = ?) AND id != ? ORDER BY id",
            (finding_id, finding_id),
        ).fetchall()
    except sqlite3.Error:
        return []
    if not rows:
        return []
    current = conn.execute(
        "SELECT id, title, evidence FROM findings WHERE id = ?", (finding_id,)
    ).fetchone()
    if current is None:
        return []
    candidate = {
        "crash_output": f"{current['title']}\n{current['evidence'] or ''}",
        "pov_bytes": str(current["evidence"] or ""),
    }
    hits: list[dict[str, Any]] = []
    for row in rows:
        item = {
            "crash_output": f"{row['title']}\n{row['evidence'] or ''}",
            "pov_bytes": str(row["evidence"] or ""),
        }
        decision = deterministic_dedupe(candidate, [item])
        if decision.duplicate:
            hits.append({"finding_id": int(row["id"]), "reason": decision.reason})
    return hits


# ---------------------------------------------------------------------------
# 4. Surface artifact safety + hash coverage + recon quiescence
# ---------------------------------------------------------------------------


def safe_artifact_lines(
    path: str | os.PathLike[str], *, max_bytes: int = MAX_FILE_BYTES
) -> list[str]:
    """Read artifact lines without following symlinks; bounded size, NUL-safe."""

    p = Path(path)
    try:
        st = os.lstat(p)
    except OSError:
        return []
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return []
    try:
        with open(p, "rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError:
        return []
    if b"\x00" in data:
        return []
    text = data[:max_bytes].decode("utf-8", errors="replace")
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def artifact_snapshot(adir: str | os.PathLike[str]) -> dict[str, str]:
    """Content fingerprints of recon artifacts (excludes generated reports)."""

    base = Path(adir)
    out: dict[str, str] = {}
    if not base.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
        for name in filenames:
            path = Path(dirpath) / name
            if name in _SURFACE_SKIP or name.endswith(".log"):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rel = str(path.relative_to(base)).replace("\\", "/")
            out[rel] = content_fingerprint(text)
    return out


def load_surface_hashes(adir: str | os.PathLike[str]) -> dict[str, str]:
    path = Path(adir) / ".surface_hashes.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


def save_surface_hashes(
    adir: str | os.PathLike[str], hashes: Mapping[str, str]
) -> Path:
    path = Path(adir) / ".surface_hashes.json"
    path.write_text(
        json.dumps(dict(hashes), ensure_ascii=False, sort_keys=True, indent=2),
        encoding="utf-8",
    )
    return path


def artifact_coverage(
    previous: Mapping[str, str], current: Mapping[str, str]
) -> dict[str, list[str]]:
    """covered / mismatched (changed content) / uncovered (new) / removed."""

    idx = CoverageIndex()
    for name, digest in previous.items():
        idx.record(name, content_hash=digest, harness_fingerprint="surface")
    buckets: dict[str, list[str]] = {
        "covered": [],
        "mismatched": [],
        "uncovered": [],
        "removed": sorted(set(previous) - set(current)),
    }
    for name, digest in sorted(current.items()):
        if name in previous and previous[name] != digest:
            buckets["mismatched"].append(name)
            continue
        verdict = idx.verdict(name, content_hash=digest, harness_fingerprint="surface")
        if verdict == "covered":
            buckets["covered"].append(name)
        else:
            buckets["uncovered"].append(name)
    return buckets


def artifact_safety_report(adir: str | os.PathLike[str]) -> dict[str, Any]:
    """Report symlinks in the artifacts tree (they are never followed)."""

    base = Path(adir)
    symlinks: list[str] = []
    files = 0
    if base.is_dir():
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            for dirname in list(dirnames):
                p = Path(dirpath) / dirname
                if p.is_symlink():
                    symlinks.append(str(p.relative_to(base)).replace("\\", "/"))
                    dirnames.remove(dirname)
            for name in filenames:
                p = Path(dirpath) / name
                rel = str(p.relative_to(base)).replace("\\", "/")
                if p.is_symlink():
                    symlinks.append(rel)
                else:
                    files += 1
    return {"safe": not symlinks, "symlinks": symlinks, "files": files}


def quiescence_state(
    adir: str | os.PathLike[str], registry: Mapping[int, Mapping[str, Any]]
) -> dict[str, Any]:
    """Build a QuiescenceGate state for all stages sharing ``adir``."""

    base = Path(adir)
    watched: list[str] = []
    running: list[str] = []
    for run_id, meta in registry.items():
        try:
            same = Path(meta.get("adir", "")) == base
        except TypeError:
            same = False
        if not same:
            continue
        stage = str(meta.get("stage") or f"run{run_id}")
        key = f"{stage}#{run_id}"
        watched.append(key)
        proc = meta.get("proc")
        poll = getattr(proc, "poll", None)
        if callable(poll) and poll() is None:
            running.append(key)
    gate = QuiescenceGate(watched=tuple(watched))
    gate.mark_started(0.0)
    for key in watched:
        if key not in running:
            gate.mark_exited(key)
    state = gate.state()
    state["watched"] = watched
    return state


# ---------------------------------------------------------------------------
# 5. Import sanitization
# ---------------------------------------------------------------------------


def sanitize_import_value(value: Any) -> str:
    """Clean external scanner text: untrusted-boundary + secrets + egress."""

    from core.harness.untrusted import clean_untrusted

    cleaned = clean_untrusted(str(value if value is not None else ""))
    return sanitize_egress(scrub_secrets(cleaned))


# ---------------------------------------------------------------------------
# 6. Budget cost model + key policy
# ---------------------------------------------------------------------------


def record_budget_observation(
    conn: sqlite3.Connection,
    target: str,
    role: str,
    tokens: int,
    *,
    created_at: str = "",
) -> bool:
    ensure_r2_tables(conn)
    value = int(tokens or 0)
    if value < MIN_CREDIBLE_OBSERVATION:
        return False
    conn.execute(
        f"INSERT INTO {BUDGET_OBS_TABLE} (target, role, tokens, created_at) VALUES (?,?,?,?)",
        (target, role, value, created_at),
    )
    conn.commit()
    return True


def budget_cost_estimate(
    conn: sqlite3.Connection, target: str, role: str
) -> dict[str, Any]:
    ensure_r2_tables(conn)
    rows = conn.execute(
        f"SELECT tokens FROM {BUDGET_OBS_TABLE} WHERE target = ? AND role = ? "
        "ORDER BY id DESC LIMIT 50",
        (target, role),
    ).fetchall()
    obs = [
        int(r["tokens"]) for r in rows if int(r["tokens"]) >= MIN_CREDIBLE_OBSERVATION
    ]
    model = CostModel(observations=obs)
    return model.estimate()


def budget_key_policy(
    max_budget: float | None, mcp_servers: str | tuple[str, ...] = ""
) -> dict[str, Any]:
    if isinstance(mcp_servers, str):
        servers = tuple(s.strip() for s in mcp_servers.split(",") if s.strip())
    else:
        servers = tuple(str(s).strip() for s in mcp_servers if str(s).strip())
    budget = None
    if max_budget is not None and float(max_budget) > 0:
        budget = float(max_budget)
    policy = LLMKeyPolicy(max_budget=budget, mcp_servers=servers)
    return {"spec": policy.to_key_spec(), "summary": policy.summary()}


# ---------------------------------------------------------------------------
# 7. Report gate egress scan
# ---------------------------------------------------------------------------


def augment_report_gate(raw_payload: str, report_path: str) -> str:
    """Add R2 egress findings + prompt-guard clauses to report_gate output."""

    try:
        payload = json.loads(raw_payload)
    except (TypeError, ValueError):
        return raw_payload
    if not isinstance(payload, dict):
        return raw_payload
    text = ""
    path = Path(report_path)
    try:
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    egress = scan_egress(text)
    payload["egress"] = egress
    payload["prompt_guards"] = {
        "attribution": ATTRIBUTION_RULES,
        "anti_patch_hack": ANTI_PATCH_HACK_CLAUSE,
    }
    if egress["secrets"]:
        blocking = list(payload.get("blocking") or [])
        if "egress_secret" not in blocking:
            blocking.append("egress_secret")
        payload["blocking"] = blocking
        payload["ok"] = False
        payload["overall"] = "FAIL"
    return json.dumps(payload, ensure_ascii=False)
