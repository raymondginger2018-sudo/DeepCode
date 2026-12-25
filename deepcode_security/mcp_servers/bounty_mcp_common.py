"""Shared constants/types for bounty_mcp and its split modules."""

from __future__ import annotations

from .bounty_plus import ensure_corpus_schema


import sys as _sys


def _parent_attr(name: str):
    parent = _sys.modules.get(
        "deepcode_security.mcp_servers.bounty_mcp"
    ) or _sys.modules.get("bounty_mcp")
    if parent is None:
        main = _sys.modules.get("__main__")
        if main is not None and str(getattr(main, "__file__", "")).replace(
            "\\", "/"
        ).endswith("/bounty_mcp.py"):
            parent = main
    if parent is None:
        raise RuntimeError("bounty_mcp parent module is not loaded")
    return getattr(parent, name)


import hashlib
import importlib.util
import json
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from deepcode_security.mcp_servers.bounty_helpers import (
    _clean_domain,
    _clean_repo,
    _slug,
)
from deepcode_security.mcp_servers.bounty_recon_args import (
    _apply_policy_to_argv,
    _clamp_flag,
    _katana_field_scope,
    _set_flag,
)
from mcp.server.fastmcp import FastMCP
from deepcode_security import bounty_enhance as _enh
from deepcode_security.bounty_r2_wiring import (
    RETRY_VERDICT,
    artifact_coverage,
    artifact_safety_report,
    artifact_snapshot,
    augment_report_gate,
    classify_verify_evidence,
    effective_verdict,
    internal_duplicate_check,
    load_surface_hashes,
    note_with_class,
    parse_witness_payload,
    quiescence_state,
    save_surface_hashes,
    witness_record,
    witness_verify,  # noqa: F401 - injected into bounty_aux_tools via globals()
)
from core.fanout_guard import (
    FanoutPlan,  # noqa: F401 - injected into bounty_aux_tools via globals()
    evaluate_self_test,  # noqa: F401 - injected into bounty_aux_tools via globals()
    forbidden_calls,  # noqa: F401 - injected into bounty_aux_tools via globals()
    kill_tree,
    pending_packets,  # noqa: F401 - injected into bounty_aux_tools via globals()
)


HYPOTHESIS_CATEGORIES = ("web", "api", "js", "content", "ports", "repo")


STAGE_TIMEOUT_CAP = int(
    __import__("os").environ.get("BOUNTY_STAGE_TIMEOUT_CAP", "7200")
)


TRIAL_MAX = (
    3  # H1 Signal trial 上限; keep in sync: target_score.py gates 文案 "trial=N/3"
)


_ARTIFACTS = {
    "subfinder": "subs.txt",
    "dnsx": "dnsx.txt",
    "httpx": "live.txt",
    "gau": "gau.txt",
    "naabu": "ports.txt",
    "katana": "urls.txt",
    "js": "js.txt",
    "content": "content.txt",
    "nuclei": "nuclei.txt",
}


_GYM: dict = {"proc": None, "port": 0, "log": None}


_NEXT_STAGE = {
    "subfinder": "dnsx",
    "dnsx": "httpx",
    "httpx": "gau",
    "gau": "katana",
    "katana": "js",
    "js": "content",
    "content": "naabu",
    "naabu": "nuclei",
    "nuclei": "",
}


_RUNNING: dict[int, dict] = {}


_RUN_LOCK = threading.RLock()


_SCRIPTS = Path(
    __import__("os").environ.get(
        "BOUNTY_SCRIPTS", str(Path(__file__).resolve().parents[2] / "bounty")
    )
)


_STAGES = (
    "subfinder",
    "dnsx",
    "httpx",
    "gau",
    "naabu",
    "katana",
    "js",
    "content",
    "nuclei",
)


_STAGE_INPUTS = {
    "dnsx": ("subs.txt", "subs_scoped.txt", False),
    "httpx": ("subs.txt", "subs_scoped.txt", False),
    "katana": ("live.txt", "live_scoped.txt", True),
    "js": ("live.txt", "live_scoped.txt", True),
    "content": ("live.txt", "live_scoped.txt", True),
    "nuclei": ("live.txt", "live_scoped.txt", True),
}


_TRANSITIONS = {
    "new": {"verified", "reported", "resolved", "duplicate", "informative"},
    "verified": {"reported", "resolved", "duplicate", "informative"},
    "reported": {"triaged", "resolved", "duplicate", "informative"},
    "triaged": {"resolved", "duplicate", "informative"},
    "resolved": set(),
    "duplicate": set(),
    "informative": set(),
}


_TRIAGE_OUTCOMES = {
    "na": ("informative", "na"),
    "dup": ("duplicate", "dup"),
    "duplicate": ("duplicate", "dup"),
    "informative": ("informative", "informative"),
    "resolved": ("resolved", "resolved"),
    "accepted": ("resolved", "accepted"),
}


_WATCH_KINDS = ("policy", "scope", "known_issues", "disclosed")


def _db() -> sqlite3.Connection:
    _parent_attr("ROOT").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_parent_attr("DB_PATH"), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    try:
        conn.execute("PRAGMA foreign_keys=ON")
    except sqlite3.Error:
        pass
    conn.executescript(_SCHEMA)
    ensure_corpus_schema(conn)
    _migrate(conn)
    return conn


def _err(message: str, **kw) -> str:
    return json.dumps({"ok": False, "error": message, **kw}, ensure_ascii=False)


def _load_policy(row: sqlite3.Row) -> tuple[dict, list[str]]:
    """Read policy profile off a target row (joined programs.policy_profile)."""
    try:
        raw = row["policy_profile"] or ""
    except (KeyError, IndexError):
        raw = ""
    try:
        return _normalize_policy(raw)
    except ValueError as exc:
        defaults, _ = _normalize_policy("")
        return defaults, [str(exc)]


def _lookup_target(raw_key: str) -> sqlite3.Row | None:
    """按键找目标：先精确匹配（已规整键），再尝试规整成域名或 repo 后匹配。"""
    key = (raw_key or "").strip()
    if not key:
        return None
    cands = [key]
    try:
        cands.append(_clean_domain(key))
    except ValueError:
        pass
    try:
        cands.append(_clean_repo(key))
    except ValueError:
        pass
    for cand in dict.fromkeys(cands):  # 去重保序
        row = _target_row(cand)
        if row is not None:
            return row
    return None


def _normalize_policy(raw: object) -> tuple[dict, list[str]]:
    """Validate/normalize a policy profile (JSON string or dict) → (profile, warnings)."""
    warnings: list[str] = []
    data: object = {}
    if isinstance(raw, str):
        if raw.strip():
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise ValueError(f"policy_profile invalid JSON: {exc}") from exc
    elif isinstance(raw, dict):
        data = raw
    elif raw is not None:
        raise ValueError("policy_profile must be a JSON object")
    if not isinstance(data, dict):
        raise ValueError("policy_profile must be a JSON object")
    out: dict = {
        "required_headers": {},
        "user_agent": "",
        "max_rate": 0,
        "max_threads": 0,
        "auto_scan_allowed": True,
        "requires_prior_notice": False,
        "forbidden_stages": [],
    }
    for key, value in data.items():
        if key not in _POLICY_KEYS:
            warnings.append(f"unknown policy key {key!r} ignored")
            continue
        out[key] = value
    headers = out.get("required_headers")
    if isinstance(headers, str):
        try:
            headers = json.loads(headers) if headers.strip() else {}
        except ValueError as exc:
            raise ValueError(f"required_headers invalid JSON: {exc}") from exc
    if not isinstance(headers, dict):
        raise ValueError(
            "policy_profile.required_headers must be an object {name: value}"
        )
    out["required_headers"] = {
        str(k).strip(): str(v) for k, v in headers.items() if str(k).strip()
    }
    if not isinstance(out["user_agent"], str):
        raise ValueError("policy_profile.user_agent must be a string")
    out["user_agent"] = out["user_agent"].strip()
    for key in ("max_rate", "max_threads"):
        try:
            val = int(out[key] or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"policy_profile.{key} must be an integer") from exc
        if val < 0:
            raise ValueError(f"policy_profile.{key} must be >= 0")
        out[key] = val
    for key in ("auto_scan_allowed", "requires_prior_notice"):
        out[key] = bool(out[key])
    stages = out.get("forbidden_stages") or []
    if isinstance(stages, str):
        stages = [s.strip() for s in stages.split(",") if s.strip()]
    if not isinstance(stages, list):
        raise ValueError("policy_profile.forbidden_stages must be a list")
    out["forbidden_stages"] = [str(s).strip() for s in stages if str(s).strip()]
    unknown_stages = [s for s in out["forbidden_stages"] if s not in _STAGES]
    if unknown_stages:
        warnings.append(f"forbidden_stages contains unknown stages: {unknown_stages}")
    return out, warnings


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ok(**kw) -> str:
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _program_watch_status(conn: sqlite3.Connection, program: str) -> dict:
    program = (program or "").strip()
    if not program:
        return {
            "program": "",
            "kinds": [],
            "stale": True,
            "stale_days": _WATCH_STALE_DAYS,
            "reason": "program empty",
        }
    rows = conn.execute(
        "SELECT id, program, kind, content, sha256, created_at FROM program_watch_snapshots "
        "WHERE program = ? ORDER BY id DESC",
        (program,),
    ).fetchall()
    by_kind: dict[str, list] = {}
    for r in rows:
        by_kind.setdefault(r["kind"], []).append(r)
    now_dt = datetime.now(UTC)
    kinds: list[dict] = []
    for kind, items in sorted(by_kind.items()):
        latest = items[0]
        created = _parse_utc(latest["created_at"])
        age_days = (
            round((now_dt - created).total_seconds() / 86400, 1) if created else None
        )
        stale = age_days is None or age_days > _WATCH_STALE_DAYS
        kinds.append(
            {
                "kind": kind,
                "latest": _watch_snapshot_meta(latest),
                "snapshots": len(items),
                "age_days": age_days,
                "stale": stale,
            }
        )
    policy_kinds = [k for k in kinds if k["kind"] == "policy"]
    if not kinds:
        stale, reason = True, "no watch snapshots for program"
    elif not policy_kinds:
        stale, reason = True, "no policy snapshot for program"
    elif policy_kinds[0]["stale"]:
        stale = True
        reason = (
            f"policy snapshot is {policy_kinds[0]['age_days']} days old "
            f"(> {_WATCH_STALE_DAYS}d)"
        )
    else:
        stale, reason = False, ""
    return {
        "program": program,
        "kinds": kinds,
        "stale": stale,
        "stale_days": _WATCH_STALE_DAYS,
        "reason": reason,
    }


def _program_watch_warning(program: str) -> dict | None:
    program = (program or "").strip()
    if not program:
        return None
    try:
        with _db() as conn:
            status = _program_watch_status(conn, program)
    except Exception:  # noqa: BLE001 — watch check must never block recon
        return None
    if not status.get("stale"):
        return None
    return {
        "stale": True,
        "reason": status.get("reason", ""),
        "hint": "re-read the program policy/scope and save a fresh snapshot via "
        "bounty_program_watch(action='save', program=..., kind='policy', content=...)",
    }


def _require_authorized(raw_key: str) -> tuple[sqlite3.Row | None, str | None]:
    """授权门：未登记 / out-of-scope / 未授权 → (None, 拒绝原因)。domain 与 repo 目标通用。"""
    row = _lookup_target(raw_key)
    if row is None:
        return None, (
            f"target '{(raw_key or '').strip()}' not in ledger — register it first with "
            "bounty_register_target (testing only runs on registered, in-scope, "
            "explicitly authorized targets)"
        )
    if not row["in_scope"]:
        return (
            None,
            f"target '{row['domain']}' is marked OUT OF SCOPE — testing refused",
        )
    if not row["authorized"]:
        return None, (
            f"target '{row['domain']}' not authorized — re-register with "
            "authorization_ack=True after confirming the program policy allows it"
        )
    return row, None


def _split_paths(spec: str) -> list[str]:
    return [item.strip() for item in re.split(r"[\r\n,]+", spec or "") if item.strip()]


def _watch_domains(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        for tok in _DOMAIN_TOKEN_RE.findall(line.lower()):
            tld = tok.rsplit(".", 1)[-1]
            if tld in _FILE_TLD_NOISE:
                continue
            if tok not in out:
                out.append(tok)
    return out


def _watch_snapshot_meta(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "program": row["program"],
        "kind": row["kind"],
        "sha256": row["sha256"],
        "content_len": len(row["content"] or ""),
        "created_at": row["created_at"],
    }


def cnt_summary(ledger: dict) -> dict:
    from deepcode_security.coverage_ledger import ledger_summary

    return ledger_summary(ledger)


_DOMAIN_TOKEN_RE = re.compile(
    r"(?<![a-z0-9-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}(?![a-z0-9-])"
)


_FILE_TLD_NOISE = {
    "md",
    "txt",
    "json",
    "yaml",
    "yml",
    "html",
    "htm",
    "js",
    "css",
    "png",
    "jpg",
    "jpeg",
    "gif",
    "pdf",
    "py",
    "sh",
    "exe",
    "zip",
    "xml",
    "csv",
    "log",
    "toml",
}


_ROOT = Path(__file__).resolve().parents[2]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS programs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    platform TEXT DEFAULT '',
    url TEXT DEFAULT '',
    rules TEXT DEFAULT '',
    policy_profile TEXT DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    program_id INTEGER NOT NULL REFERENCES programs(id),
    domain TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'domain',
    repo_ref TEXT DEFAULT '',
    in_scope INTEGER NOT NULL DEFAULT 1,
    authorized INTEGER NOT NULL DEFAULT 0,
    notes TEXT DEFAULT '',
    scope_audited_at TEXT DEFAULT '',
    scope_text TEXT DEFAULT '',
    preflight TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(program_id, domain)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER NOT NULL REFERENCES targets(id),
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT DEFAULT '',
    artifact TEXT DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER NOT NULL REFERENCES targets(id),
    title TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'medium',
    status TEXT NOT NULL DEFAULT 'new',
    evidence TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS finding_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, finding_id INTEGER NOT NULL,
    outcome TEXT NOT NULL, note TEXT DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trial_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    delta INTEGER NOT NULL,
    program TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id INTEGER NOT NULL REFERENCES findings(id),
    platform TEXT DEFAULT '',
    report_id TEXT DEFAULT '',
    report_url TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS known_issues_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    program TEXT DEFAULT '',
    source TEXT DEFAULT '',
    content TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dedupe_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id INTEGER NOT NULL,
    keywords TEXT DEFAULT '',
    result TEXT DEFAULT '',
    verdict TEXT DEFAULT 'review',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id INTEGER NOT NULL,
    lens TEXT NOT NULL,
    verdict TEXT NOT NULL,
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hypotheses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER NOT NULL REFERENCES targets(id),
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    request TEXT DEFAULT '',
    expected TEXT DEFAULT '',
    impact TEXT DEFAULT '',
    cost TEXT DEFAULT '',
    refutation TEXT DEFAULT '',
    status TEXT DEFAULT 'active',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retros (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    program TEXT DEFAULT '',
    target TEXT DEFAULT '',
    outcome TEXT NOT NULL,
    missed_signal TEXT DEFAULT '',
    dup_reason TEXT DEFAULT '',
    root_cause TEXT DEFAULT '',
    predictive_signal TEXT DEFAULT '',
    lesson TEXT DEFAULT '',
    artifact TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS finding_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT DEFAULT '',
    size INTEGER DEFAULT 0,
    kind TEXT DEFAULT 'evidence',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS program_watch_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    program TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'policy',
    content TEXT DEFAULT '',
    sha256 TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT DEFAULT ''
);
"""


_WATCH_STALE_DAYS = 14


def _migrate(conn: sqlite3.Connection) -> None:
    """存量库补列：CREATE TABLE IF NOT EXISTS 不会给已有表加列，这里按 PRAGMA 守卫式 ALTER。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(targets)")}
    if "kind" not in cols:
        conn.execute(
            "ALTER TABLE targets ADD COLUMN kind TEXT NOT NULL DEFAULT 'domain'"
        )
    if "repo_ref" not in cols:
        conn.execute("ALTER TABLE targets ADD COLUMN repo_ref TEXT DEFAULT ''")
    if "scope_audited_at" not in cols:
        conn.execute("ALTER TABLE targets ADD COLUMN scope_audited_at TEXT DEFAULT ''")
    if "scope_text" not in cols:
        conn.execute("ALTER TABLE targets ADD COLUMN scope_text TEXT DEFAULT ''")
    if "preflight" not in cols:
        conn.execute("ALTER TABLE targets ADD COLUMN preflight TEXT DEFAULT ''")
    pcols = {row[1] for row in conn.execute("PRAGMA table_info(programs)")}
    if "policy_profile" not in pcols:
        conn.execute("ALTER TABLE programs ADD COLUMN policy_profile TEXT DEFAULT '{}'")
    _enh.ensure_tables(conn)
    conn.commit()


def _parse_utc(ts: str) -> datetime | None:
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def _target_row(key: str) -> sqlite3.Row | None:
    with _db() as conn:
        return conn.execute(
            "SELECT t.*, p.name AS program, p.policy_profile AS policy_profile "
            "FROM targets t JOIN programs p ON p.id = t.program_id WHERE t.domain = ?",
            (key,),
        ).fetchone()


_POLICY_DEFAULTS: dict = {
    "required_headers": {},
    "user_agent": "",
    "max_rate": 0,
    "max_threads": 0,
    "auto_scan_allowed": True,
    "requires_prior_notice": False,
    "forbidden_stages": [],
}


BIN = Path(
    __import__("os").environ.get(
        "BOUNTY_PENTEST_BIN", str(_ROOT / "tools" / "pentest" / "bin")
    )
)


ROOT = Path(__import__("os").environ.get("BOUNTY_ROOT", str(_ROOT / "bounty" / "mcp")))


_POLICY_KEYS = tuple(_POLICY_DEFAULTS)


DB_PATH = ROOT / "ledger.db"
