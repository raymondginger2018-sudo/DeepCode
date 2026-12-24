"""bounty_mcp — 赏金驾驶舱骨架（target_ledger + recon_pipeline）.

定位（2026-10-08 起）:
    bug-bounty-omnibus 管"怎么想"（方法论），本 server 管"怎么干"（执行与状态），
    cerebellum 管"记住什么"（经验回灌，后续接入）。当前是骨架阶段，先落地两个工具面:

    1. target_ledger —— 目标台账（SQLite 持久化）
       程序(program) → 目标(target, 带 in_scope/authorized 授权标记, kind=domain|repo)
       → 侦察记录(runs) → 发现(findings, 带证据与状态机)。
       target.kind 支持两类目标(2026-10-30 加)：
         - domain：网络目标(裸域名)，recon/takeover 均适用；
         - repo：OSS 代码库/二进制审计目标(git URL 或 host/org/repo，含可选 ref/本地二进制路径)。
           grok-build/ruby 类"审计一个代码库"的目标终于能进台账，不再绕开 ledger 临时建目录。
       会话断了状态不丢：多天多目标的长战役靠它续命。

    2. recon_pipeline —— 侦察流水线（阶段化、授权门控、异步执行）
       subfinder → dnsx → httpx → gau → naabu / katana / js / content / nuclei
       (2026-12-06 扩展 5 个阶段；下游输入自动按 scope_text 过滤，OUT/UNKNOWN 丢弃并记账)
       recon_run 启动一个 stage 立即返回 run_id（subfinder 实测 4min，远超 MCP 60s
       调用超时，绝不同步等待）；recon_status 轮询收尾并汇总产物。
       产物按目标落盘到 BOUNTY_ROOT/artifacts/<domain>/，天然断点续跑。

    3. takeover_recon —— 被动子域接管侦察(2026-10-30 加，移植自 bounty/xai 三脚本)
       CT 双源枚举(crt.sh+certspotter, 零登录) → DNS CNAME 链分类(ALIVE/DANGLING_*)
       → DANGLING 候选 HTTP 签名验证(SIGS)。纯被动、GET/HEAD、不登录不 claim。
       takeover_scan 启动后台线程立即返回 scan_id；takeover_status 轮询。仅 domain 目标。
       proof-of-takeover/claim 是独立的用户批准动作，本工具绝不执行。

合规门控（呼应 bug-bounty-omnibus §0 红线，机器强制而不是靠自觉）:
    * recon 只对台账中 `in_scope=1 AND authorized=1` 且过 bounty_scope_audit 的目标放行；没登记 = 拒绝。
    * 登记 authorized 需显式传 ``authorization_ack=True``，防止顺手默认开。
    * 非破坏性约束：默认低速率、无爆破阶段；nuclei 只跑 high/critical 模板集。

安全边界（工程纪律 §6，动态边界在边缘处理）:
    * domain 只允许裸域名/IP（去 scheme、拒路径），落盘用 slug 化文件名；
    * 子进程全程 list-args + shell=False，超时 kill；
    * 360 杀软可能中途删 exe（见 tool-index.md 2026-10-08 教训），跑完复查并在
      结果里显式提示，不静默。
"""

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

_ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, "") and str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:
    # Script / flat-import mode (the MCP launcher and tests put this
    # directory on sys.path): share the sibling module instances.
    from bounty_gates import report_gate_core, scope_audit_core, target_score_core
    from bounty_plus import (
        RETRO_OUTCOMES,
        VERIFY_LENSES,
        build_surface,
        corpus_search,
        dedupe_search,
        ensure_corpus_schema,
        filter_artifact,
        filter_lines,
        finding_gate,
        known_issues_search,
        latest_dedupe,
        normalize_signature,
        latest_verifications,
        load_program_scope_text,
        refresh_finding_status,
        render_retro_md,
        render_surface_md,
        score_findings,
    )
    from bounty_takeover import _TAKEOVER_RUNNING, takeover_worker
except ImportError:  # package import: import the same modules as siblings
    from deepcode_security.mcp_servers.bounty_gates import (
        report_gate_core,
        scope_audit_core,
        target_score_core,
    )
    from deepcode_security.mcp_servers.bounty_plus import (
        RETRO_OUTCOMES,
        VERIFY_LENSES,
        build_surface,
        corpus_search,
        dedupe_search,
        ensure_corpus_schema,
        filter_artifact,
        filter_lines,
        finding_gate,
        known_issues_search,
        latest_dedupe,
        normalize_signature,
        latest_verifications,
        load_program_scope_text,
        refresh_finding_status,
        render_retro_md,
        render_surface_md,
        score_findings,
    )
    from deepcode_security.mcp_servers.bounty_takeover import (
        _TAKEOVER_RUNNING,
        takeover_worker,
    )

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

# Windows 控制台默认 GBK，统一 UTF-8 输出，防中文/特殊字符崩溃
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

mcp = FastMCP("bounty-mcp")

ROOT = Path(__import__("os").environ.get("BOUNTY_ROOT", str(_ROOT / "bounty" / "mcp")))
DB_PATH = ROOT / "ledger.db"
BIN = Path(
    __import__("os").environ.get(
        "BOUNTY_PENTEST_BIN", str(_ROOT / "tools" / "pentest" / "bin")
    )
)
STAGE_TIMEOUT = int(__import__("os").environ.get("BOUNTY_STAGE_TIMEOUT", "600"))
# 调用方可传更大 timeout_s（如 nuclei 大清单）；CAP 是防呆硬顶，独立于默认值
# (2026-10-09 fix: 旧实现把 CAP 与默认值绑死在同一常量，调用方 timeout_s 被钳到 600)
STAGE_TIMEOUT_CAP = int(
    __import__("os").environ.get("BOUNTY_STAGE_TIMEOUT_CAP", "7200")
)
# 单 stage 硬超时(秒)，与 MCP 调用超时解耦：recon_run 启动即返回，status 轮询

# 进程注册表：run_id -> 启动元信息（server 重启后 _RUNNING 丢失 → status 判 orphaned）
_RUNNING: dict[int, dict] = {}

# 各 stage 的工具候选路径（PATH 优先，BIN 兜底；子目录工具单独指明）
_TOOL_FILES = {
    "subfinder": [BIN / "subfinder.exe"],
    "dnsx": [BIN / "dnsx.exe"],
    "httpx": [BIN / "httpx.exe"],
    "gau": [BIN / "gau.exe"],
    "naabu": [BIN / "naabu.exe"],
    "katana": [BIN / "katana.exe"],
    "js": [BIN / "katana.exe"],
    "content": [BIN / "ffuf.exe"],
    "nuclei": [BIN / "nuclei.exe"],
}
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
# artifact 依赖: 下游阶段吃什么 (scope 过滤的输入契约)
_STAGE_INPUTS = {
    "dnsx": ("subs.txt", "subs_scoped.txt", False),
    "httpx": ("subs.txt", "subs_scoped.txt", False),
    "katana": ("live.txt", "live_scoped.txt", True),
    "js": ("live.txt", "live_scoped.txt", True),
    "content": ("live.txt", "live_scoped.txt", True),
    "nuclei": ("live.txt", "live_scoped.txt", True),
}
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


def _db() -> sqlite3.Connection:
    ROOT.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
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


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ok(**kw) -> str:
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def cnt_summary(ledger: dict) -> dict:
    from deepcode_security.coverage_ledger import ledger_summary

    return ledger_summary(ledger)


def _err(message: str, **kw) -> str:
    return json.dumps({"ok": False, "error": message, **kw}, ensure_ascii=False)


def _find_tool(stage: str) -> Path:
    # js/content 是逻辑阶段, 复用一个二进制: 别让 which("js") 命中系统 JScript
    lookup = {"js": "katana", "content": "ffuf"}.get(stage, stage)
    exe = shutil.which(lookup)
    if exe and Path(exe).exists():  # which() 可能返回被 360 删掉的 stale PATH 条目
        return Path(exe)
    for cand in _TOOL_FILES.get(stage, []):
        if cand.exists():
            return cand
    raise FileNotFoundError(
        f"tool '{stage}' not found (PATH or {BIN}); "
        "see .deepcode/skills/tool-index.md (2026-10-08 fix) and the 360 AV warning"
    )


def _target_row(key: str) -> sqlite3.Row | None:
    with _db() as conn:
        return conn.execute(
            "SELECT t.*, p.name AS program, p.policy_profile AS policy_profile "
            "FROM targets t JOIN programs p ON p.id = t.program_id WHERE t.domain = ?",
            (key,),
        ).fetchone()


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


# ─────────────────────────── policy profile (machine-readable) ───────────────────────────

_POLICY_DEFAULTS: dict = {
    "required_headers": {},
    "user_agent": "",
    "max_rate": 0,
    "max_threads": 0,
    "auto_scan_allowed": True,
    "requires_prior_notice": False,
    "forbidden_stages": [],
}
_POLICY_KEYS = tuple(_POLICY_DEFAULTS)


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


def _split_paths(spec: str) -> list[str]:
    return [item.strip() for item in re.split(r"[\r\n,]+", spec or "") if item.strip()]


def _file_digest(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _evidence_allowed_roots(conn: sqlite3.Connection, finding_id: int) -> list[Path]:
    roots: list[Path] = []
    for base in (ROOT, ROOT.parent):
        try:
            roots.append(base.resolve())
        except OSError:
            pass
    _, adir, ws = _finding_context(conn, finding_id)
    for cand in (adir, ws):
        if cand is not None:
            try:
                roots.append(cand.resolve())
            except OSError:
                pass
    uniq: list[Path] = []
    for r in roots:
        if r not in uniq:
            uniq.append(r)
    return uniq


def _evidence_path_ok(
    conn: sqlite3.Connection, finding_id: int, raw: str
) -> tuple[Path | None, str | None]:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = ROOT / p
    try:
        rp = p.resolve()
    except OSError as exc:
        return None, f"cannot resolve path: {exc}"
    roots = _evidence_allowed_roots(conn, finding_id)
    if not any(rp == root or rp.is_relative_to(root) for root in roots):
        return (
            None,
            "path outside allowed roots (BOUNTY_ROOT / its parent / finding workspace)",
        )
    if not rp.exists():
        return None, "file not found"
    if not rp.is_file():
        return None, "not a regular file"
    return rp, None


def _register_evidence_files(
    conn: sqlite3.Connection, finding_id: int, spec: str, kind: str = "evidence"
) -> tuple[list[dict], list[dict]]:
    entries: list[dict] = []
    rejected: list[dict] = []
    kind_value = (kind or "evidence").strip() or "evidence"
    for raw in _split_paths(spec):
        rp, err = _evidence_path_ok(conn, finding_id, raw)
        if err or rp is None:
            rejected.append({"path": raw, "reason": err or "invalid path"})
            continue
        try:
            digest, size = _file_digest(rp)
        except OSError as exc:
            rejected.append({"path": raw, "reason": f"unreadable: {exc}"})
            continue
        conn.execute(
            "DELETE FROM finding_evidence WHERE finding_id = ? AND path = ?",
            (finding_id, str(rp)),
        )
        cur = conn.execute(
            "INSERT INTO finding_evidence (finding_id, path, sha256, size, kind, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (finding_id, str(rp), digest, size, kind_value, _now()),
        )
        entries.append(
            {
                "id": int(cur.lastrowid),
                "path": str(rp),
                "sha256": digest,
                "size": size,
                "kind": kind_value,
            }
        )
    return entries, rejected


@mcp.tool()
def bounty_evidence_manifest(
    finding_id: int, paths: str = "", kind: str = "evidence", clear: bool = False
) -> str:
    """登记/复核 finding 的证据文件清单（sha256 + size，落 finding_evidence 表）。

    paths: 换行/逗号分隔的文件路径（相对路径按 BOUNTY_ROOT 解析）。只接受
    BOUNTY_ROOT、其父目录（bounty/）或 finding 工作区（artifacts/<domain> 或 repo_ref）下的
    普通文件；越界/不存在记入 rejected。bounty_record_finding(..., evidence_files=...)
    自动调用同一逻辑；bounty_finding_gate 会对清单逐条复核存在性+sha256
    （文件被删/被改 → evidence_integrity 阻塞）。clear=True 先清空该 finding 清单；
    paths 为空且不 clear → 只读列出并校验当前清单。
    """
    with _db() as conn:
        finding = conn.execute(
            "SELECT id FROM findings WHERE id = ?", (finding_id,)
        ).fetchone()
        if finding is None:
            return _err(f"finding #{finding_id} not found")
        if clear:
            conn.execute(
                "DELETE FROM finding_evidence WHERE finding_id = ?", (finding_id,)
            )
        entries: list[dict] = []
        rejected: list[dict] = []
        if paths.strip():
            entries, rejected = _register_evidence_files(
                conn, finding_id, paths, kind=kind
            )
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, path, sha256, size, kind, created_at FROM finding_evidence "
                "WHERE finding_id = ? ORDER BY id",
                (finding_id,),
            )
        ]
        try:
            conn.commit()
        except sqlite3.Error:
            pass
    manifest = []
    for row in rows:
        p = Path(row["path"])
        current = ""
        exists = p.is_file()
        if exists:
            try:
                current, _ = _file_digest(p)
            except OSError:
                exists = False
        manifest.append(
            {
                **row,
                "exists": exists,
                "hash_ok": bool(exists and current == row["sha256"]),
            }
        )
    if rejected and not entries:
        return _err(
            f"no valid evidence paths for finding #{finding_id}",
            rejected=rejected,
        )
    return _ok(
        finding_id=finding_id,
        registered=entries,
        rejected=rejected,
        manifest=manifest,
    )


# ─────────────────────────── target_ledger 工具面 ───────────────────────────


@mcp.tool()
def bounty_register_program(
    name: str,
    platform: str = "",
    url: str = "",
    rules: str = "",
    policy_profile: str = "",
) -> str:
    """登记一个漏洞赏金程序（HackerOne/Bugcrowd/SRC…）。name 幂等，重复调用返回已有记录。

    policy_profile: 可选机器可读策略 JSON 字符串，键: required_headers{name:value} /
    user_agent / max_rate / max_threads / auto_scan_allowed / requires_prior_notice /
    forbidden_stages[]。登记后用 bounty_policy_set / bounty_policy_get 维护与查询；
    bounty_recon_run 会自动按它给工具 argv 注入头/UA/限速并拦截禁止阶段。
    """
    if not name.strip():
        return _err("program name is required")
    try:
        policy, policy_warnings = _normalize_policy(policy_profile or "")
    except ValueError as exc:
        return _err(str(exc))
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM programs WHERE name = ?", (name.strip(),)
        ).fetchone()
        if row:
            return _ok(
                program=dict(row),
                created=False,
                policy=policy,
                policy_warnings=policy_warnings,
            )
        cur = conn.execute(
            "INSERT INTO programs (name, platform, url, rules, policy_profile, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                name.strip(),
                platform,
                url,
                rules,
                json.dumps(policy, ensure_ascii=False),
                _now(),
            ),
        )
        row = conn.execute(
            "SELECT * FROM programs WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _ok(
            program=dict(row),
            created=True,
            policy=policy,
            policy_warnings=policy_warnings,
        )


@mcp.tool()
def bounty_policy_set(program: str, profile: str = "{}") -> str:
    """设置/更新程序的机器可读 policy profile（JSON 字符串，空对象 = 恢复默认）。

    用于 bounty_recon_run 强制注入 required_headers / user_agent / max_rate /
    max_threads，并在 stage ∈ forbidden_stages 时拒绝；auto_scan_allowed=false 或
    requires_prior_notice=true 时需调用方显式 policy_ack=True。
    """
    program = (program or "").strip()
    if not program:
        return _err("program is empty")
    try:
        policy, warnings = _normalize_policy(profile or "{}")
    except ValueError as exc:
        return _err(str(exc))
    with _db() as conn:
        row = conn.execute(
            "SELECT id FROM programs WHERE name = ?", (program,)
        ).fetchone()
        if row is None:
            return _err(
                f"program '{program}' not registered — call bounty_register_program first"
            )
        conn.execute(
            "UPDATE programs SET policy_profile = ? WHERE id = ?",
            (json.dumps(policy, ensure_ascii=False), row["id"]),
        )
        conn.commit()
    return _ok(program=program, policy=policy, warnings=warnings)


@mcp.tool()
def bounty_policy_get(program: str = "") -> str:
    """读取程序 policy profile（空 program → 返回全部程序的 profile 列表）。"""
    program = (program or "").strip()
    with _db() as conn:
        if program:
            row = conn.execute(
                "SELECT name, policy_profile FROM programs WHERE name = ?", (program,)
            ).fetchone()
            if row is None:
                return _err(f"program '{program}' not found")
            try:
                policy, warnings = _normalize_policy(row["policy_profile"] or "")
            except ValueError as exc:
                policy, warnings = _normalize_policy("")
                warnings.append(str(exc))
            return _ok(program=program, policy=policy, warnings=warnings)
        rows = conn.execute(
            "SELECT name, policy_profile FROM programs ORDER BY id"
        ).fetchall()
    out = []
    for row in rows:
        try:
            policy, warnings = _normalize_policy(row["policy_profile"] or "")
        except ValueError as exc:
            policy, warnings = _normalize_policy("")
            warnings.append(str(exc))
        out.append({"program": row["name"], "policy": policy, "warnings": warnings})
    return _ok(programs=out, count=len(out))


@mcp.tool()
def bounty_register_target(
    program: str,
    domain: str,
    kind: str = "domain",
    repo_ref: str = "",
    in_scope: bool = True,
    authorized: bool = False,
    authorization_ack: bool = False,
    notes: str = "",
    scope_text: str = "",
) -> str:
    """登记测试目标。kind=domain（裸域名，默认）或 repo（OSS 代码库/二进制审计，git URL 或 host/org/repo）。

    repo 目标的 domain 参数传 git URL / host/org/repo（规整为 host/org/repo 存台账）；
    repo_ref 可存 git ref（分支/标签/commit）或本地二进制路径。authorized=True 必须同时给
    authorization_ack=True。scope_text = 资产详情层原文（expand 详情层），持久化到台账供
    bounty_scope_audit 复用（空值不覆盖已存内容）。

    语义：你（操作者）已核对程序 policy，确认该资产 in-scope 且允许授权测试。
    没有授权标记的目标，recon/takeover/findings 一律拒绝执行。
    """
    kind = (kind or "domain").strip().lower()
    if kind not in ("domain", "repo"):
        return _err(f"invalid kind {kind!r} (expect 'domain' or 'repo')")
    try:
        d = _clean_domain(domain) if kind == "domain" else _clean_repo(domain)
    except ValueError as exc:
        return _err(str(exc))
    if authorized and not authorization_ack:
        return _err(
            "authorized=True requires authorization_ack=True "
            "(explicit confirmation that the program policy allows testing this asset)"
        )
    with _db() as conn:
        prog = conn.execute(
            "SELECT id FROM programs WHERE name = ?", (program.strip(),)
        ).fetchone()
        if prog is None:
            return _err(
                f"program '{program}' not registered — call bounty_register_program first"
            )
        conn.execute(
            "INSERT INTO targets (program_id, domain, kind, repo_ref, in_scope, authorized, notes, scope_text, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(program_id, domain) DO UPDATE SET "
            "kind=excluded.kind, repo_ref=excluded.repo_ref, in_scope=excluded.in_scope, "
            "authorized=excluded.authorized, notes=excluded.notes, "
            "scope_text=COALESCE(NULLIF(excluded.scope_text,''), targets.scope_text)",
            (
                prog["id"],
                d,
                kind,
                repo_ref,
                int(in_scope),
                int(authorized),
                notes,
                scope_text.strip(),
                _now(),
            ),
        )
    return _ok(
        target=d,
        kind=kind,
        repo_ref=repo_ref,
        in_scope=in_scope,
        authorized=bool(in_scope and authorized),
    )


@mcp.tool()
def bounty_ledger_list(program: str = "", include_runs: bool = True) -> str:
    """读取台账：程序、目标（含授权状态）、最近侦察记录、发现汇总。会话恢复就靠它。"""
    with _db() as conn:
        sql = (
            "SELECT t.*, p.name AS program FROM targets t "
            "JOIN programs p ON p.id = t.program_id"
        )
        args: tuple = ()
        if program:
            sql += " WHERE p.name = ?"
            args = (program.strip(),)
        sql += " ORDER BY t.id"
        targets = [dict(r) for r in conn.execute(sql, args)]
        findings = [
            dict(r)
            for r in conn.execute(
                "SELECT f.id, f.title, f.severity, f.status, t.domain, f.updated_at "
                "FROM findings f JOIN targets t ON t.id = f.target_id ORDER BY f.updated_at DESC LIMIT 50"
            )
        ]
        runs = []
        if include_runs:
            runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT r.id, r.stage, r.status, r.summary, t.domain, r.finished_at "
                    "FROM runs r JOIN targets t ON t.id = r.target_id ORDER BY r.id DESC LIMIT 30"
                )
            ]
        programs = [dict(r) for r in conn.execute("SELECT * FROM programs ORDER BY id")]
    return _ok(programs=programs, targets=targets, runs=runs, findings=findings)


def _tri_state(value: object) -> bool | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in ("1", "true", "yes", "y", "pass", "ok"):
        return True
    if text in ("0", "false", "no", "n", "fail"):
        return False
    return None


@mcp.tool()
def bounty_preflight(
    domain: str,
    signup_self_serve: str = "",
    sandbox_credentials: str = "",
    sandbox_in_scope: str = "",
    security_logic_readable: str = "",
    vpn_required: str = "",
    notes: str = "",
) -> str:
    """目标准入 preflight 评估（三态字符串：'' 未评估 / 'true'|'pass' / 'false'|'fail'）。

    评估可测性 → GO / WATCH / SKIP + blockers/cautions，落 targets.preflight (JSON)：
      SKIP  blocker: 无自助注册且无测试凭证; 有凭证但 sandbox 不在 scope; 安全逻辑不可读
      WATCH caution: 需 VPN; 自助注册（与本项目不登录不注册红线冲突）; 字段未评估完整
    bounty_ledger_list 可直接看到 preflight；bounty_target_score 会附带同一 program 的
    preflight 汇总（如已登记）。
    """
    row = _lookup_target(domain)
    if row is None:
        return _err(
            f"target '{(domain or '').strip()}' not in ledger — register it first with "
            "bounty_register_target"
        )
    states = {
        "signup_self_serve": _tri_state(signup_self_serve),
        "sandbox_credentials": _tri_state(sandbox_credentials),
        "sandbox_in_scope": _tri_state(sandbox_in_scope),
        "security_logic_readable": _tri_state(security_logic_readable),
        "vpn_required": _tri_state(vpn_required),
    }
    blockers: list[str] = []
    cautions: list[str] = []
    if (
        states["signup_self_serve"] is False
        and states["sandbox_credentials"] is not True
    ):
        blockers.append(
            "no self-serve signup and no test credentials — account required to reach target surface"
        )
    if states["sandbox_credentials"] is True and states["sandbox_in_scope"] is False:
        blockers.append("test credentials exist but sandbox is out of scope")
    if states["security_logic_readable"] is False:
        blockers.append(
            "security logic not readable (opaque/closed) — cannot verify impact"
        )
    if states["vpn_required"] is True:
        cautions.append(
            "VPN/private network access required — adds access friction and policy questions"
        )
    if states["signup_self_serve"] is True:
        cautions.append(
            "self-serve signup available, but global red line forbids registering accounts — "
            "treat signup as blocked; test public surface or in-scope sandbox only"
        )
    if states["sandbox_credentials"] is True and states["sandbox_in_scope"] is None:
        cautions.append(
            "sandbox credentials provided but sandbox_in_scope not assessed"
        )
    unknown = [k for k, v in states.items() if v is None]
    if unknown:
        cautions.append("preflight incomplete (not assessed): " + ", ".join(unknown))
    verdict = "SKIP" if blockers else ("WATCH" if cautions else "GO")
    record = {
        "domain": row["domain"],
        "fields": states,
        "verdict": verdict,
        "blockers": blockers,
        "cautions": cautions,
        "notes": (notes or "").strip(),
        "assessed_at": _now(),
    }
    with _db() as conn:
        conn.execute(
            "UPDATE targets SET preflight = ? WHERE id = ?",
            (json.dumps(record, ensure_ascii=False), row["id"]),
        )
        conn.commit()
    return _ok(domain=row["domain"], preflight=record)


_WATCH_KINDS = ("policy", "scope", "known_issues", "disclosed")
_WATCH_STALE_DAYS = 14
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


def _parse_utc(ts: str) -> datetime | None:
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def _watch_snapshot_meta(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "program": row["program"],
        "kind": row["kind"],
        "sha256": row["sha256"],
        "content_len": len(row["content"] or ""),
        "created_at": row["created_at"],
    }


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


@mcp.tool()
def bounty_program_watch(
    action: str = "status",
    program: str = "",
    kind: str = "policy",
    content: str = "",
    content_file: str = "",
) -> str:
    """程序变化监控（policy / scope / known_issues / disclosed 快照 + diff + 新鲜度）。

    action:
      save  — 存快照（program + content 或 content_file），记 sha256；同 hash 返回 changed=false
      diff  — 比较同 program+kind 最近两次快照，返回 added/removed 行与新增域名类资产
      list  — 列快照 meta（program 为空列全部；按 id DESC LIMIT 20）
      status— 新鲜度：每 kind 最新快照 age_days，policy 缺失或 >14 天 → stale=true
    bounty_recon_run 会附带 program_watch_warning（stale 时非阻塞提醒刷新快照）。
    """
    action = (action or "status").strip().lower()
    if action not in ("save", "diff", "list", "status"):
        return _err(f"unknown action {action!r} (save|diff|list|status)")
    program = (program or "").strip()
    kind = (kind or "policy").strip().lower() or "policy"
    if kind not in _WATCH_KINDS:
        return _err(f"invalid kind {kind!r} (expect one of {_WATCH_KINDS})")
    if action == "save":
        if not program:
            return _err("program is empty")
        body = content
        if not body.strip() and content_file:
            fp = Path(content_file).expanduser()
            if not fp.is_file():
                return _err(f"content_file not found: {fp}")
            try:
                body = fp.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                return _err(f"cannot read content_file: {exc}")
        if not body.strip():
            return _err("content is empty (pass content or content_file)")
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        with _db() as conn:
            prev = conn.execute(
                "SELECT id, sha256 FROM program_watch_snapshots WHERE program = ? AND kind = ? "
                "ORDER BY id DESC LIMIT 1",
                (program, kind),
            ).fetchone()
            cur = conn.execute(
                "INSERT INTO program_watch_snapshots (program, kind, content, sha256, created_at) "
                "VALUES (?,?,?,?,?)",
                (program, kind, body, digest, _now()),
            )
            conn.commit()
            row = conn.execute(
                "SELECT id, program, kind, content, sha256, created_at "
                "FROM program_watch_snapshots WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        meta = _watch_snapshot_meta(row)
        changed = prev is None or prev["sha256"] != digest
        return _ok(
            action=action,
            snapshot=meta,
            changed=changed,
            previous_snapshot_id=prev["id"] if prev is not None else None,
        )
    if action == "diff":
        if not program:
            return _err("program is empty")
        with _db() as conn:
            rows = conn.execute(
                "SELECT id, program, kind, content, sha256, created_at "
                "FROM program_watch_snapshots WHERE program = ? AND kind = ? "
                "ORDER BY id DESC LIMIT 2",
                (program, kind),
            ).fetchall()
        if len(rows) < 2:
            return _ok(
                action=action,
                program=program,
                kind=kind,
                snapshots=len(rows),
                changed=False,
                added=[],
                removed=[],
                added_domains=[],
                removed_domains=[],
                hint="need at least two snapshots of this kind (save twice)",
            )
        newer, older = rows[0], rows[1]
        new_lines = [
            ln.strip() for ln in (newer["content"] or "").splitlines() if ln.strip()
        ]
        old_lines = [
            ln.strip() for ln in (older["content"] or "").splitlines() if ln.strip()
        ]
        old_set, new_set = set(old_lines), set(new_lines)
        added = list(dict.fromkeys(ln for ln in new_lines if ln not in old_set))
        removed = list(dict.fromkeys(ln for ln in old_lines if ln not in new_set))
        return _ok(
            action=action,
            program=program,
            kind=kind,
            snapshots=2,
            from_snapshot=_watch_snapshot_meta(older),
            to_snapshot=_watch_snapshot_meta(newer),
            changed=bool(added or removed),
            added=added,
            removed=removed,
            added_domains=_watch_domains(added),
            removed_domains=_watch_domains(removed),
        )
    if action == "list":
        with _db() as conn:
            if program:
                rows = conn.execute(
                    "SELECT id, program, kind, content, sha256, created_at "
                    "FROM program_watch_snapshots WHERE program = ? ORDER BY id DESC LIMIT 20",
                    (program,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, program, kind, content, sha256, created_at "
                    "FROM program_watch_snapshots ORDER BY id DESC LIMIT 20"
                ).fetchall()
        return _ok(
            action=action,
            entries=[_watch_snapshot_meta(r) for r in rows],
            count=len(rows),
        )
    if not program:
        return _err("program is empty")
    with _db() as conn:
        status = _program_watch_status(conn, program)
    return _ok(action=action, **status)


@mcp.tool()
def bounty_record_finding(
    domain: str,
    title: str,
    severity: str = "medium",
    evidence: str = "",
    notes: str = "",
    status: str = "new",
    vuln_type: str = "",
    snapshot_id: str = "",
    evidence_files: str = "",
) -> str:
    """记录一个发现（证据路径/原始响应放 evidence）。severity: critical/high/medium/low/info。
    新发现固定以 status=new 入账；后续状态必须走 bounty_update_finding 的转移校验。
    自动落 stable fingerprint + 首条 occurrence 审计行（finding_occurrences）；
    可传 vuln_type(CWE/漏洞类型) 与 snapshot_id(发现时代码快照) 供 lifecycle/报告门使用。
    evidence_files: 可选换行/逗号分隔的证据文件路径，自动登记到 finding_evidence 清单
    （sha256+size；越界/缺失路径进 evidence_rejected，不影响 finding 落库）。"""
    if severity not in ("critical", "high", "medium", "low", "info"):
        return _err(f"invalid severity {severity!r}")
    status = str(status or "new").strip().lower()
    if status != "new":
        return _err(
            f"new findings must start at status 'new' (got {status!r}); "
            "record first, then use bounty_update_finding after verification"
        )
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    now = _now()
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO findings (target_id, title, severity, status, evidence, notes, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (row["id"], title, severity, "new", evidence, notes, now, now),
        )
        finding_id = int(cur.lastrowid)
        if vuln_type.strip():
            conn.execute(
                "UPDATE findings SET vuln_type = ? WHERE id = ?",
                (vuln_type.strip(), finding_id),
            )
        manifest_entries: list[dict] = []
        manifest_rejected: list[dict] = []
        if evidence_files.strip():
            manifest_entries, manifest_rejected = _register_evidence_files(
                conn, finding_id, evidence_files
            )
        conn.commit()
        fp = _enh.ensure_fingerprint(conn, finding_id).get("fingerprint", "")
        observed = _enh.observe_finding(
            conn, finding_id, event_type="SCAN", snapshot_id=snapshot_id
        )
        handoff = None
        try:
            from core.extension_api.runtime_bridge import send_handoff

            handoff = send_handoff(
                "ledger",
                "finding",
                {
                    "finding_id": finding_id,
                    "domain": row["domain"],
                    "severity": severity,
                    "status": status,
                    "fingerprint": fp,
                    "vuln_type": vuln_type,
                },
                source="bounty_mcp",
            ).to_dict()
        except Exception:  # noqa: BLE001 - handoff telemetry is non-blocking
            handoff = None
        return _ok(
            finding_id=finding_id,
            domain=row["domain"],
            status=status,
            fingerprint=fp,
            occurrence_id=observed.get("occurrence_id"),
            snapshot_id=observed.get("snapshot_id", ""),
            evidence_manifest=manifest_entries,
            evidence_rejected=manifest_rejected,
            handoff=handoff,
        )


# 状态机镜像 — keep in sync with bounty/findings_pipeline.py (TRANSITIONS/TRIAGE_OUTCOMES)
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


@mcp.tool()
def bounty_update_finding(
    finding_id: int,
    status: str,
    notes: str = "",
    report_id: str = "",
    outcome: str = "",
    snapshot_id: str = "",
) -> str:
    """推进发现状态机（带转移校验 + finding_outcomes 回灌，G6 自家历史数据源）：new → verified →
    reported → triaged → resolved / duplicate / informative。非法转移被拒并列出合法集。可显式传
    outcome(na|dup|duplicate|informative|resolved|accepted) 补录结局词，须与 status 映射一致
    （na→informative、accepted→resolved、dup→duplicate）；落终态未给时补默认词。report_id 以
    `report-id: …` 约定并入 notes；同状态调用只并 notes（可显式 outcome 补录）。
    每次更新追加一条 lifecycle occurrence；传 snapshot_id 且与发现快照不同时，VERIFIED 会被
    标为 reopened（Mantis stale 规则）。"""
    if status not in _TRANSITIONS:
        return _err(f"invalid status {status!r} ({'|'.join(_TRANSITIONS)})")
    if outcome and outcome not in _TRIAGE_OUTCOMES:
        return _err(f"invalid outcome {outcome!r} ({'|'.join(_TRIAGE_OUTCOMES)})")
    if outcome and _TRIAGE_OUTCOMES[outcome][0] != status:
        return _err(
            f"outcome {outcome!r} implies {_TRIAGE_OUTCOMES[outcome][0]!r}, not {status!r}"
        )
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM findings WHERE id = ?", (finding_id,)
        ).fetchone()
        if row is None:
            return _err(f"finding #{finding_id} not found")
        old = row["status"]
        allowed = _TRANSITIONS.get(old, _TRANSITIONS["new"])  # legacy 状态按 new 同级
        if status != old and status not in allowed:
            return _err(
                f"illegal transition {old} -> {status} (legal from {old}: "
                f"{', '.join(sorted(allowed)) or '— 终端态, 只可追加 notes'})"
            )
        if report_id:
            notes = (notes + "\n" if notes else "") + f"report-id: {report_id}"
        merged = (
            (row["notes"] + ("\n" if row["notes"] and notes else "") + notes)
            if notes
            else row["notes"]
        )
        conn.execute(
            "UPDATE findings SET status = ?, notes = ?, updated_at = ? WHERE id = ?",
            (status, merged, _now(), finding_id),
        )
        word = ""
        if status != old or outcome:
            word = (
                _TRIAGE_OUTCOMES[outcome][1]
                if outcome
                else _TRIAGE_OUTCOMES.get(status, ("", ""))[1]
            )
        if word:
            conn.execute(
                "INSERT INTO finding_outcomes (finding_id, outcome, note, created_at) VALUES (?,?,?,?)",
                (finding_id, word, notes, _now()),
            )
        conn.commit()
        observed = _enh.observe_finding(
            conn, finding_id, event_type="UPDATE", snapshot_id=snapshot_id
        )
        return _ok(
            finding_id=finding_id,
            old_status=old,
            status=status,
            outcome=word or None,
            occurrence_id=observed.get("occurrence_id"),
            reopened=bool(observed.get("reopened")),
        )


# ─────────────────────────── 2026-11-04: 提交记录一次性落账 (P1-2) ───────────────────────────


@mcp.tool()
def bounty_submit_record(
    finding_id: int,
    platform: str = "",
    report_id: str = "",
    report_url: str = "",
    note: str = "",
) -> str:
    """提交记录一次性工具 — 落 submissions 行 + 联动状态机 finding → reported（P1-2）。

    幂等: 同 (finding_id, report_url) 重复调用返回 created=False 不重复落行;
    report_url 为空时以 report_id 作幂等键, 二者至少给一个。
    联动: 复用 bounty_update_finding 的转移校验 (new/verified → reported 合法, 非法转移/
    终态原样报错不落行), report_id 以 `report-id: …` 约定并入 findings.notes。
    platform=hackerone|bugcrowd|intigriti|…; 返回 {ok, created, submission_id, old_status, status}。
    """
    if not report_url.strip() and not report_id.strip():
        return _err("report_url / report_id 至少给一个")
    with _db() as conn:
        dup = conn.execute(
            "SELECT id FROM submissions WHERE finding_id = ? AND "
            "((? != '' AND report_url = ?) OR (? != '' AND report_id = ?))",
            (
                finding_id,
                report_url.strip(),
                report_url.strip(),
                report_id.strip(),
                report_id.strip(),
            ),
        ).fetchone()
        if dup is not None:
            return _ok(
                created=False,
                submission_id=dup["id"],
                finding_id=finding_id,
                note="already recorded (idempotent)",
            )
        if platform.strip().lower() in ("hackerone", "h1", ""):
            dedupe = latest_dedupe(conn, finding_id)
            if dedupe is None or str(dedupe["verdict"] or "").lower() != "clear":
                return _err(
                    "H1 提交被拦截: finding 最新 dedupe 裁决不是 clear — 先跑 "
                    "bounty_dedupe_check(finding_id, verdict='clear', note='...')",
                    finding_id=finding_id,
                    dedupe=dict(dedupe) if dedupe is not None else None,
                )
    res = json.loads(
        bounty_update_finding(
            finding_id, "reported", notes=note, report_id=report_id.strip()
        )
    )
    if not res.get("ok"):
        return json.dumps(
            res, ensure_ascii=False
        )  # 非法转移/finding 不存在原样透传, 不落行
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO submissions (finding_id, platform, report_id, report_url, note, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                finding_id,
                platform.strip(),
                report_id.strip(),
                report_url.strip(),
                note.strip(),
                _now(),
            ),
        )
        sid = cur.lastrowid
    return _ok(
        created=True,
        submission_id=sid,
        finding_id=finding_id,
        old_status=res.get("old_status"),
        status=res.get("status"),
    )


# ─────────────────────────── recon_pipeline 工具面 ───────────────────────────


def _art_dir(domain: str) -> Path:
    p = ROOT / "artifacts" / _slug(domain)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _read_lines(path: Path, pattern: str = r"https?://\S+") -> list[str]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.search(pattern, line.strip())
        if m:
            out.append(m.group(0))
    return out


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


def _summarize(
    stage: str, adir: Path, status: str, elapsed_s: float, log_tail: str, tool: Path
) -> dict:
    """读产物 → 结构化摘要（行数/样例/360 复查）。stdout-only 阶段的产物就是 log 本身。"""
    art_path = adir / _ARTIFACTS[stage]
    log_path = adir / f"{stage}.log"
    if stage in ("katana", "gau", "js") and not art_path.exists() and log_path.exists():
        # stdout-only：log 即产物（copy 而非 move，log 保留作证据）
        art_path.write_text(
            log_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8"
        )
    lines: list[str] = []
    if art_path.exists():
        raw = art_path.read_text(encoding="utf-8", errors="replace")
        if stage == "content":
            # JSONL: 先按对象解析取 url, 失败再退回 URL 正则
            for ln in raw.splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    obj = json.loads(ln)
                    lines.append(str(obj.get("url") or ln))
                except (json.JSONDecodeError, ValueError):
                    lines.extend(_read_lines(art_path))
                    break
        else:
            lines = _read_lines(art_path) or [
                ln for ln in raw.splitlines() if ln.strip()
            ]
    # Tools can emit the same row twice (naabu connect-scan + retries reported
    # localhost:445/80/135 twice in the 2026-10-08 smoke run) — count/sample
    # must be unique results; the raw artifact on disk is left untouched.
    lines = list(dict.fromkeys(lines))
    summary = {
        "stage": stage,
        "status": status,
        "elapsed_s": round(elapsed_s, 1),
        "artifact": str(art_path) if art_path.exists() else "",
        "count": len(lines),
        "sample": lines[:5],
        "log_tail": log_tail,
        "av_killed": not tool.exists(),
    }
    if summary["av_killed"]:
        summary["av_warning"] = (
            f"AV (360) deleted the tool binary — add {BIN} "
            "to the 360 trust list (see .deepcode/skills/tool-index.md 2026-10-08)"
        )
    if (
        status == "ok"
        and summary["count"] == 0
        and stage
        in (
            "httpx",
            "naabu",
            "gau",
            "js",
            "content",
            "nuclei",
        )
    ):
        # 2026-10-09: run 32/35 间歇性出口故障(DNS/连接全快速失败) → httpx rc=0
        # 静默 0 结果，与"目标真没响应"不可区分（假阴性）。显式告警要求复跑确认。
        summary["warning"] = (
            "0 results with exit 0 — may be a transient DNS/network false "
            "negative; re-run the stage to confirm before trusting empty output"
        )
    return summary


def _finish_run(run_id: int, meta: dict, status: str) -> dict:
    """收尾（幂等）：产物后过滤、汇总、写回 runs 表、注销进程。并发调用返回同一结果。"""
    with _RUN_LOCK:
        if meta.get("finished"):
            return dict(meta.get("result") or {"run_id": run_id, "status": status})
        adir: Path = meta["adir"]
        stage = meta["stage"]
        log_path: Path = meta["log"]
        if stage in ("katana", "gau", "js"):
            art_path = adir / _ARTIFACTS[stage]
            if not art_path.exists() and log_path.exists():
                art_path.write_text(
                    log_path.read_text(encoding="utf-8", errors="replace"),
                    encoding="utf-8",
                )
        post_filter_result = None
        if meta.get("post_filter"):
            try:
                post_filter_result = _apply_post_filter(
                    stage, adir, meta["post_filter"]
                )
            except Exception as exc:  # noqa: BLE001 — post-filter failure must be visible
                post_filter_result = {
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
        log_tail = ""
        if log_path.exists():
            log_tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[
                -500:
            ]
        elapsed = time.monotonic() - meta["t0"]
        summary = _summarize(stage, adir, status, elapsed, log_tail, meta["tool"])
        summary["run_id"] = run_id
        if meta.get("scope_filter"):
            summary["scope_filter"] = meta["scope_filter"]
        if post_filter_result is not None:
            summary["post_filter"] = post_filter_result
        if meta.get("field_scope"):
            summary["field_scope"] = meta["field_scope"]
        if meta.get("policy"):
            summary["policy"] = meta["policy"]
        if meta.get("policy_applied"):
            summary["policy_applied"] = meta["policy_applied"]
        if meta.get("cancel_reason"):
            summary["cancel_reason"] = meta["cancel_reason"]
        if meta.get("timed_out_by"):
            summary["timed_out_by"] = meta["timed_out_by"]
        if meta.get("kill_info"):
            summary["kill_info"] = meta["kill_info"]
        # 覆盖账本摘要与盲区（若 bounty_surface_build 已生成）
        cov = _enh.coverage_summary(adir)
        if cov.get("ok"):
            summary["coverage"] = cov.get("summary")
            summary["coverage_blind_spots"] = [
                unit.get("coverage_id")
                for unit in cov.get("units") or []
                if unit.get("status") not in {"covered", "candidate"}
            ]
        with _db() as conn:
            conn.execute(
                "UPDATE runs SET status=?, summary=?, artifact=?, finished_at=? WHERE id=?",
                (
                    status,
                    json.dumps(summary, ensure_ascii=False),
                    summary.get("artifact", ""),
                    _now(),
                    run_id,
                ),
            )
            conn.commit()
        _RUNNING.pop(run_id, None)
        summary["quiescence"] = quiescence_state(adir, _RUNNING)
        meta["result"] = summary
        meta["finished"] = True
        return dict(summary)


def _scope_text_for(row: sqlite3.Row) -> tuple[str, list[str], str]:
    """取 scope 原文: 台账 scope_text 优先, 空则复用 bounty/scope_audit 的 h1 读取。"""
    text = (row["scope_text"] or "").strip()
    if text:
        return text, [], "ledger"
    text, warnings = load_program_scope_text(row["program"] or "")
    return text.strip(), warnings, "h1_scopes" if text.strip() else "missing"


_RUN_LOCK = threading.RLock()


def _scoped_input(
    row: sqlite3.Row,
    adir: Path,
    stage: str,
    allow_unfiltered: bool = False,
    scope: tuple[str, list[str], str] | None = None,
) -> tuple[Path | None, dict, str | None]:
    """下游阶段的输入按 scope 过滤 → (可用输入路径, 元信息, 错误)。fail-closed。"""
    src_name, dst_name, url_mode = _STAGE_INPUTS[stage]
    src = adir / src_name
    if (
        not src.exists()
        or not src.read_text(encoding="utf-8", errors="replace").strip()
    ):
        return None, {}, f"{src_name} empty/missing — run prerequisite stage first"
    text, warnings, source = scope or _scope_text_for(row)
    if not text:
        meta = {
            "status": "skipped_unfiltered_override" if allow_unfiltered else "refused",
            "reason": "no scope_text in ledger or h1 scopes",
            "input": src_name,
            "source": source,
            "allow_unfiltered": bool(allow_unfiltered),
        }
        if warnings:
            meta["warnings"] = warnings
        if not allow_unfiltered:
            return (
                None,
                meta,
                "no scope_text in ledger or h1 scopes — recon refused (fail-closed); "
                "register the target with scope_text=<expand detail layer>, or pass "
                "allow_unfiltered=True only after manual scope verification",
            )
        return src, meta, None
    res = filter_artifact(src, adir / dst_name, text, row["domain"], url_mode)
    meta = {
        "status": "filtered",
        "input": src_name,
        "output": dst_name,
        "source": source,
        **res["stats"],
        "dropped_sample": res["dropped"],
    }
    if warnings:
        meta["warnings"] = warnings
    if not res["kept"]:
        return (
            None,
            meta,
            f"scope filter kept 0/{res['stats']['input']} lines from {src_name} — "
            "all candidates are OUT/UNKNOWN; widen scope_text or verify the program scope "
            "before testing",
        )
    return adir / dst_name, meta, None


def _apply_post_filter(stage: str, adir: Path, pf: dict) -> dict | None:
    """Post-filter a stage artifact against scope_text; raw kept as <stem>.raw<suffix>."""
    art = adir / _ARTIFACTS[stage]
    if not art.exists():
        return None
    raw_lines = [
        ln
        for ln in art.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    raw_path = art.with_name(f"{art.stem}.raw{art.suffix}")
    raw_path.write_text(
        "\n".join(raw_lines) + ("\n" if raw_lines else ""), encoding="utf-8"
    )
    res = filter_lines(
        raw_lines, pf.get("text", ""), pf.get("domain", ""), pf.get("url_mode", True)
    )
    art.write_text(
        "\n".join(res["kept"]) + ("\n" if res["kept"] else ""), encoding="utf-8"
    )
    dropped_path = art.with_name(f"{art.stem}.dropped.json")
    try:
        dropped_path.write_text(
            json.dumps(res["dropped"][:500], ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
    except OSError:
        pass
    return {
        "status": "filtered",
        "input": art.name,
        "output": art.name,
        "raw": str(raw_path),
        "source": pf.get("source", ""),
        **res["stats"],
        "dropped_sample": res["dropped"][:50],
    }


def _terminate_proc(proc) -> dict:
    """Kill a child process tree and wait for it."""
    info: dict = {}
    pid = getattr(proc, "pid", None)
    poll = getattr(proc, "poll", None)
    try:
        if pid and callable(poll) and poll() is None:
            info["kill_tree"] = kill_tree(int(pid))
    except Exception as exc:  # noqa: BLE001
        info["kill_tree_error"] = f"{type(exc).__name__}: {exc}"
    try:
        proc.kill()
    except Exception as exc:  # noqa: BLE001
        info["kill_error"] = f"{type(exc).__name__}: {exc}"
    try:
        proc.wait(timeout=10)
    except TypeError:
        try:
            proc.wait()
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
    return info


def _watchdog_tick(run_id: int, meta: dict) -> bool:
    """One lifecycle check; returns True when the run is finished/timed out."""
    if meta.get("finished"):
        return True
    proc = meta["proc"]
    rc = proc.poll()
    if rc is not None:
        status = "ok" if rc == 0 else f"exit:{rc}"
        _finish_run(run_id, meta, status)
        return True
    if time.monotonic() - meta["t0"] > meta["timeout"]:
        meta["kill_info"] = _terminate_proc(proc)
        meta["timed_out_by"] = "watchdog"
        _finish_run(run_id, meta, "timeout")
        return True
    return False


def _watchdog_loop(run_id: int, meta: dict) -> None:
    while True:
        try:
            if _watchdog_tick(run_id, meta):
                return
        except Exception:  # noqa: BLE001 — watchdog must never crash the server
            return
        remaining = meta["timeout"] - (time.monotonic() - meta["t0"])
        time.sleep(max(0.05, min(0.5, remaining)))


@mcp.tool()
def bounty_recon_run(
    domain: str,
    stage: str = "subfinder",
    timeout_s: int = STAGE_TIMEOUT,
    allow_unfiltered: bool = False,
    policy_ack: bool = False,
) -> str:
    """启动一个侦察阶段（异步：立即返回 run_id，用 bounty_recon_status 轮询结果）。

    stage 依赖链（2026-12-06 扩展）：
      subfinder → subs.txt；dnsx(读 subs) → dnsx.txt；httpx(读 subs) → live.txt；
      gau(裸域名, 历史 URL) → gau.txt；naabu(裸域名) → ports.txt；
      katana(读 live) → urls.txt；js(读 live, katana -jc -jsl -kf all) → js.txt；
      content(读 live, ffuf 低速率) → content.txt；nuclei(读 live) → nuclei.txt。
    scope fail-closed：ALL 阶段要求台账 scope_text（或 program h1 scopes）非空；为空 →
    拒绝，除非显式 allow_unfiltered=True（须已人工核对 scope，原因记入摘要）。
    dnsx/httpx/katana/js/content/nuclei 输入先按 scope 过滤；subfinder/gau/naabu/katana/js
    的产物在收尾时再按 scope 后过滤（原始保留 *.raw.txt，丢弃样本进 *.dropped.json）。
    katana/js 额外用 -fs regex 限定爬取字段域。
    policy profile：自动注入 required_headers / user_agent / max_rate / max_threads，
    forbidden_stages 直接拒绝；auto_scan_allowed=false 或 requires_prior_notice=true 时需
    policy_ack=True。同一目标同阶段已有运行中的 run → 拒绝（先 cancel/等完成）。
    timeout_s 生效范围 30..STAGE_TIMEOUT_CAP（默认 7200s），默认值 600s；后台 watchdog
    独立强制超时，不依赖轮询。取消用 bounty_recon_cancel(run_id)。
    """
    if stage not in _STAGES:
        return _err(f"unknown stage {stage!r}, expect one of {_STAGES}")
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    if row["kind"] != "domain":
        return _err("recon applies to domain targets only (this is a repo target)")
    if not (row["scope_audited_at"] or "").strip():
        return _err(
            f"target '{row['domain']}' not scope-audited — run bounty_scope_audit first (侦察前 MUST 过 §2)"
        )
    d = row["domain"]
    adir = _art_dir(d)
    timeout_s = max(30, min(int(timeout_s), STAGE_TIMEOUT_CAP))

    policy, policy_warnings = _load_policy(row)
    program = row["program"] if "program" in row.keys() else ""
    if stage in policy["forbidden_stages"]:
        return _err(
            f"stage '{stage}' is forbidden by policy profile of program '{program}'",
            policy=policy,
        )
    if not policy["auto_scan_allowed"] and not policy_ack:
        return _err(
            "program policy disallows automatic scanning (auto_scan_allowed=false) — "
            "set policy_ack=True only after manual approval",
            policy=policy,
        )
    if policy["requires_prior_notice"] and not policy_ack:
        return _err(
            "program policy requires prior notice before testing (requires_prior_notice=true) — "
            "send the required notice first, then set policy_ack=True",
            policy=policy,
        )

    text, warnings, source = _scope_text_for(row)
    scope_meta: dict = {}
    scoped: Path | None = None
    if stage in _STAGE_INPUTS:
        scoped, scope_meta, deny = _scoped_input(
            row,
            adir,
            stage,
            allow_unfiltered=allow_unfiltered,
            scope=(text, warnings, source),
        )
        if deny:
            return _err(deny, scope_filter=scope_meta)
    else:
        if not text:
            override_meta = {
                "status": "skipped_unfiltered_override"
                if allow_unfiltered
                else "refused",
                "reason": "no scope_text in ledger or h1 scopes",
                "source": source,
                "allow_unfiltered": bool(allow_unfiltered),
            }
            if warnings:
                override_meta["warnings"] = warnings
            if not allow_unfiltered:
                return _err(
                    "no scope_text in ledger or h1 scopes — recon refused (fail-closed) for ALL "
                    "stages; register the target with scope_text=<expand detail layer>, or pass "
                    "allow_unfiltered=True only after manual scope verification",
                    scope_filter=override_meta,
                )
            scope_meta = override_meta
        else:
            scope_meta = {
                "status": "post_filtered",
                "source": source,
                "scope_text": True,
                "note": f"{stage} artifact will be post-filtered against scope_text before summary",
            }
            if warnings:
                scope_meta["warnings"] = warnings

    policy_applied: dict = {}
    fs_pattern = (
        _katana_field_scope(text, d) if (text and stage in ("katana", "js")) else ""
    )
    if stage == "subfinder":
        argv = ["-d", d, "-silent", "-nc", "-o", str(adir / "subs.txt")]
    elif stage == "dnsx":
        argv = [
            "-l",
            str(scoped),
            "-silent",
            "-nc",
            "-a",
            "-resp",
            "-o",
            str(adir / "dnsx.txt"),
        ]
    elif stage == "httpx":
        argv = [
            "-l",
            str(scoped),
            "-silent",
            "-status-code",
            "-nc",
            "-retries",
            "2",
            "-o",
            str(adir / "live.txt"),
        ]
    elif stage == "gau":
        # 纯被动历史 URL（wayback/commoncrawl/otx/urlscan）；-subs 含子域
        argv = [
            "--subs",
            "--threads",
            "5",
            "--timeout",
            "30",
            "--o",
            str(adir / "gau.txt"),
            d,
        ]
    elif stage == "naabu":
        argv = ["-host", d, "-silent", "-nc", "-o", str(adir / "ports.txt")]
    elif stage == "katana":
        argv = [
            "-d",
            "2",
            "-silent",
            "-nc",
            "-timeout",
            "10",
            "-o",
            str(adir / "urls.txt"),
        ]
        if fs_pattern:
            argv += ["-fs", fs_pattern]
    elif stage == "js":
        argv = [
            "-d",
            "3",
            "-jc",
            "-jsl",
            "-kf",
            "all",
            "-silent",
            "-nc",
            "-timeout",
            "10",
            "-o",
            str(adir / "js.txt"),
        ]
        if fs_pattern:
            argv += ["-fs", fs_pattern]
    elif stage == "content":
        runner = _SCRIPTS / "recon_content.py"
        wordlist = _SCRIPTS / "wordlists" / "common_paths.txt"
        if not runner.is_file():
            return _err(f"content runner missing: {runner}")
        if not wordlist.is_file():
            return _err(f"content wordlist missing: {wordlist}")
        argv = [
            str(runner),
            "--live",
            str(scoped),
            "--wordlist",
            str(wordlist),
            "--out",
            str(adir / "content.txt"),
            "--max-hosts",
            "5",
            "--rate",
            "10",
            "--per-host-timeout",
            "60",
        ]
        if policy["max_rate"]:
            argv = _clamp_flag(argv, "--rate", int(policy["max_rate"]))
        if policy["max_threads"]:
            argv = _set_flag(argv, "--threads", int(policy["max_threads"]))
        for name, value in (policy["required_headers"] or {}).items():
            argv += ["--header", f"{name}: {value}"]
        if policy["user_agent"]:
            argv += ["--user-agent", policy["user_agent"]]
        policy_applied = {
            "headers": sorted(policy["required_headers"] or {}),
            "user_agent": bool(policy["user_agent"]),
            "max_rate": policy["max_rate"],
            "max_threads": policy["max_threads"],
        }
    else:  # nuclei
        live = _read_lines(scoped)
        if not live:
            return _err(f"{scoped.name} empty — no in-scope live URLs")
        # -l 吃 URL 清单；只跑 high/critical，nc 去色，低并发低速
        live_file = adir / "live_urls.txt"
        live_file.write_text("\n".join(live) + "\n", encoding="utf-8")
        argv = [
            "-l",
            str(live_file),
            "-severity",
            "high,critical",
            "-silent",
            "-nc",
            "-retries",
            "1",
            "-c",
            "10",
            "-rl",
            "50",
            "-o",
            str(adir / "nuclei.txt"),
        ]
    if stage != "content":
        argv, policy_applied = _apply_policy_to_argv(stage, argv, policy)

    try:
        tool = _find_tool(stage)
    except FileNotFoundError as exc:
        return _err(str(exc), scope_filter=scope_meta or None, policy=policy)
    if not tool.exists():  # 360 AV 可能在 which 之后删 exe — fail-fast 不开线程
        return _err(
            f"tool '{stage}' vanished at {tool} (360 AV?) — see .deepcode/skills/tool-index.md",
            scope_filter=scope_meta or None,
            policy=policy,
        )

    input_text = ""
    if stage in ("katana", "js"):
        urls = _read_lines(scoped)
        if not urls:
            return _err(f"{scoped.name} empty — no in-scope live URLs")
        input_text = "\n".join(urls) + "\n"

    # Lifecycle: reap stale DB rows + refuse duplicate running stage.
    with _db() as conn:
        stale_rows = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM runs WHERE target_id = ? AND stage = ? AND status = 'running' "
                "AND COALESCE(finished_at, '') = ''",
                (row["id"], stage),
            )
            if r["id"] not in _RUNNING
        ]
        for sid in stale_rows:
            conn.execute(
                "UPDATE runs SET status = 'stale', summary = ?, finished_at = ? "
                "WHERE id = ? AND status = 'running'",
                (
                    json.dumps(
                        {
                            "status": "stale",
                            "note": "stale running row reaped at new run start "
                            "(server restarted or process lost)",
                        },
                        ensure_ascii=False,
                    ),
                    _now(),
                    sid,
                ),
            )
        if stale_rows:
            conn.commit()
    for rid, existing in list(_RUNNING.items()):
        if (
            existing.get("target_id") == row["id"]
            and existing.get("stage") == stage
            and not existing.get("finished")
        ):
            proc = existing.get("proc")
            try:
                rc = proc.poll() if proc is not None else 0
            except Exception:  # noqa: BLE001
                rc = 0
            if rc is None:
                return _err(
                    f"stage '{stage}' already running for {d} (run_id={rid}); "
                    "poll bounty_recon_status or cancel it with bounty_recon_cancel first",
                    existing_run_id=rid,
                    stage=stage,
                    domain=d,
                    scope_filter=scope_meta or None,
                    policy=policy,
                )

    # content 阶段用 Python runner 驱动 ffuf；spawn 的 exe 与健康检查的 tool 分开
    spawn_exe = Path(sys.executable) if stage == "content" else tool
    started = _now()
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO runs (target_id, stage, status, summary, artifact, started_at, finished_at) "
            "VALUES (?,?,?, '', '', ?, '')",
            (row["id"], stage, "running", started),
        )
        run_id = int(cur.lastrowid)

    log_path = adir / f"{stage}.log"
    log_fh = None
    try:
        # Popen needs an already-open handle to hand the child; we close our
        # copy right after spawn (see below), so no long-lived fd here.
        log_fh = open(log_path, "w", encoding="utf-8", errors="replace")  # noqa: SIM115
        proc = subprocess.Popen(
            [str(spawn_exe), *argv],
            stdin=subprocess.PIPE if input_text else subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
        )
        log_fh.close()  # 父进程关自己的句柄，子进程持有 dup
        log_fh = None
        if input_text:
            proc.stdin.write(input_text)
            proc.stdin.close()
    except OSError as exc:
        if log_fh is not None:
            log_fh.close()
        with _db() as conn:
            conn.execute(
                "UPDATE runs SET status='error', finished_at=? WHERE id=?",
                (_now(), run_id),
            )
        return _err(f"failed to start {stage}: {exc}")

    post_filter = None
    if text and stage in ("subfinder", "gau", "naabu", "katana", "js"):
        post_filter = {
            "text": text,
            "source": source,
            "domain": d,
            "url_mode": stage in ("gau", "katana", "js"),
        }
    meta = {
        "proc": proc,
        "t0": time.monotonic(),
        "timeout": timeout_s,
        "tool": tool,
        "stage": stage,
        "adir": adir,
        "log": log_path,
        "scope_filter": scope_meta or None,
        "target_id": row["id"],
        "domain": d,
        "started_at": started,
        "policy": policy,
        "policy_applied": policy_applied,
        "post_filter": post_filter,
        "field_scope": fs_pattern,
        "finished": False,
    }
    _RUNNING[run_id] = meta
    watchdog = threading.Thread(
        target=_watchdog_loop,
        args=(run_id, meta),
        name=f"bounty-recon-watchdog-{run_id}",
        daemon=True,
    )
    meta["watchdog"] = watchdog
    watchdog.start()
    watch_warning = _program_watch_warning(program)
    result_payload = {
        "run_id": run_id,
        "stage": stage,
        "status": "running",
        "scope_filter": scope_meta or None,
        "policy": policy,
        "policy_applied": policy_applied,
        "quiescence": quiescence_state(adir, _RUNNING),
        "hint": "poll bounty_recon_status(run_id=...) until status != 'running'",
    }
    if policy_warnings:
        result_payload["policy_warnings"] = policy_warnings
    if watch_warning:
        result_payload["program_watch_warning"] = watch_warning
    if fs_pattern:
        result_payload["field_scope"] = fs_pattern
    return _ok(**result_payload)


@mcp.tool()
def bounty_recon_status(run_id: int) -> str:
    """轮询侦察阶段状态；完成后返回产物摘要（count/sample/artifact）并写回台账。"""
    with _db() as conn:
        row = conn.execute(
            "SELECT r.*, t.domain FROM runs r JOIN targets t ON t.id = r.target_id WHERE r.id = ?",
            (run_id,),
        ).fetchone()
    if row is None:
        return _err(f"run #{run_id} not found")

    meta = _RUNNING.get(run_id)
    if meta is None:
        if row["finished_at"]:  # 本 server 生命周期内已完成
            stored = (
                json.loads(row["summary"])
                if row["summary"]
                else {"status": row["status"]}
            )
            payload = dict(stored)
            payload.setdefault("run_id", run_id)
            payload["finished"] = True
            return _ok(**payload)
        return _ok(
            run_id=run_id,
            status="orphaned",
            hint="server restarted while stage was running — rerun the stage "
            "(artifacts are kept, stages are idempotent)",
        )

    rc = meta["proc"].poll()
    if rc is None:
        elapsed = time.monotonic() - meta["t0"]
        if elapsed > meta["timeout"]:
            meta["kill_info"] = _terminate_proc(meta["proc"])
            meta["timed_out_by"] = "status_poll"
            return _ok(**_finish_run(run_id, meta, "timeout"))
        return _ok(
            run_id=run_id,
            stage=meta["stage"],
            status="running",
            elapsed_s=round(elapsed, 1),
            quiescence=quiescence_state(meta["adir"], _RUNNING),
        )
    status = "ok" if rc == 0 else f"exit:{rc}"
    return _ok(**_finish_run(run_id, meta, status))


@mcp.tool()
def bounty_recon_cancel(run_id: int, reason: str = "cancelled by operator") -> str:
    """取消运行中的侦察阶段：杀进程树并收尾（status=cancelled），返回最终摘要。

    watchdog 超时/正常退出同样经 _finish_run 幂等收尾；对已结束的 run 返回错误说明当前状态。
    """
    with _db() as conn:
        row = conn.execute(
            "SELECT id, status, finished_at FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
    if row is None:
        return _err(f"run #{run_id} not found")
    meta = _RUNNING.get(run_id)
    if meta is None:
        if row["finished_at"] or row["status"] != "running":
            return _err(f"run #{run_id} is not running (status={row['status']})")
        with _db() as conn:
            summary = {
                "status": "cancelled",
                "run_id": run_id,
                "cancel_reason": reason,
                "note": "process not tracked by this server (restart?)",
            }
            conn.execute(
                "UPDATE runs SET status='cancelled', summary=?, finished_at=? "
                "WHERE id=? AND status='running'",
                (json.dumps(summary, ensure_ascii=False), _now(), run_id),
            )
            conn.commit()
        return _ok(**summary)
    meta["cancel_reason"] = reason
    meta["kill_info"] = _terminate_proc(meta["proc"])
    summary = _finish_run(run_id, meta, "cancelled")
    return _ok(**summary)


def _probe_tool_version(tool: Path, timeout: float = 5.0) -> dict:
    """Run the tool with -version/--version to prove it is executable."""
    try:
        if not tool.exists():
            return {"ok": False, "error": "missing"}
        if not tool.is_file() or tool.stat().st_size == 0:
            return {"ok": False, "error": "empty or not a regular file"}
    except OSError as exc:
        return {"ok": False, "error": f"stat failed: {exc}"}
    last = "no version output"
    for flag in ("-version", "--version", "-V"):
        try:
            proc = subprocess.run(
                [str(tool), flag],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            last = f"{type(exc).__name__}: {exc}"[:160]
            continue
        out = (proc.stdout or "") + (proc.stderr or "")
        first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
        if proc.returncode == 0 and first:
            return {
                "ok": True,
                "version": first[:160],
                "returncode": proc.returncode,
            }
        last = (
            f"rc={proc.returncode}: {first[:120]}"
            if first
            else f"rc={proc.returncode} with empty output"
        )
    return {"ok": False, "error": last}


@mcp.tool()
def bounty_tool_health() -> str:
    """侦察工具链健康检查：存在性 + 可执行 + -version 探测 + 是否刚被杀软删掉。

    返回每个 stage 的 {path, alive, version, version_ok[, hint]}；跑 recon 前先调它。
    """
    report = {}
    for stage in _STAGES:
        try:
            tool = _find_tool(stage)
            alive = tool.exists()  # 360 删文件是主风险，存在性即核心指标
            report[stage] = {"path": str(tool), "alive": alive}
            if not alive:
                report[stage]["hint"] = (
                    "binary vanished (360 AV?) — restore from zip, see tool-index.md"
                )
            else:
                probe = _probe_tool_version(tool)
                report[stage]["version"] = probe.get("version", "")
                report[stage]["version_ok"] = bool(probe.get("ok"))
                if not probe.get("ok"):
                    report[stage]["hint"] = (
                        f"version probe failed ({probe.get('error', 'unknown')}) — "
                        "binary may be corrupt/blocked; see tool-index.md"
                    )
        except FileNotFoundError:
            report[stage] = {
                "alive": False,
                "hint": "missing — see .deepcode/skills/tool-index.md",
            }
    return _ok(tools=report, bin_dir=str(BIN), bin_exists=BIN.exists())


@mcp.tool()
def bounty_recon_where(domain: str) -> str:
    """战役续跑面板：列出该目标所有产物计数、最近 run、下一步建议与 scope 来源。"""
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    if row["kind"] != "domain":
        return _err("recon_where applies to domain targets only")
    adir = _art_dir(row["domain"])
    artifacts = {}
    missing = []
    for stage, name in _ARTIFACTS.items():
        path = adir / name
        lines = []
        if path.exists():
            lines = [
                ln.strip()
                for ln in path.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
                if ln.strip()
            ]
        artifacts[stage] = {
            "file": str(path),
            "exists": path.exists(),
            "count": len(list(dict.fromkeys(lines))),
        }
        if not lines:
            missing.append(stage)
    next_stage = next((s for s in _NEXT_STAGE if s in missing), "")
    text, warnings, source = _scope_text_for(row)
    with _db() as conn:
        runs = [
            dict(r)
            for r in conn.execute(
                "SELECT id, stage, status, finished_at FROM runs "
                "WHERE target_id = ? ORDER BY id DESC LIMIT 10",
                (row["id"],),
            )
        ]
    return _ok(
        domain=row["domain"],
        artifacts=artifacts,
        missing_stages=missing,
        next_stage=next_stage,
        scope={
            "source": source,
            "has_text": bool(text),
            "chars": len(text),
            "warnings": warnings,
        },
        recent_runs=runs,
        hint="bounty_surface_build 汇总攻击面；bounty_recon_run(stage=next_stage) 继续",
    )


@mcp.tool()
def bounty_scope_filter(
    domain: str, artifact: str = "live.txt", write: bool = False
) -> str:
    """手动 scope 过滤一个产物（recon 已自动做；用于审计/复核 OUT/UNKNOWN 明细）。

    artifact: artifacts/<domain>/ 下的文件名（默认 live.txt）。write=True 时把 IN 行写到
    `<stem>.scoped<suffix>`。返回 {ok, stats, dropped(≤50), output}。
    scope 原文优先台账 scope_text，空则读 program 的 h1 scopes；两者皆空 → 拒绝（不猜）。
    """
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    adir = _art_dir(row["domain"])
    src = adir / Path(artifact).name
    if not src.is_file():
        return _err(f"artifact not found: {src}")
    text, warnings, source = _scope_text_for(row)
    if not text:
        return _err(
            "no scope_text in ledger or h1 scopes — re-register the target with "
            "scope_text=<expand detail-layer text> before filtering",
            warnings=warnings,
        )
    url_mode = src.suffix == ".txt" and artifact not in (
        "subs.txt",
        "dnsx.txt",
        "ports.txt",
    )
    lines = [
        ln.strip()
        for ln in src.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    res = filter_lines(lines, text, row["domain"], url_mode)
    payload = {
        "source": source,
        "stats": res["stats"],
        "dropped": res["dropped"][:50],
        "warnings": warnings,
        "scope_chars": len(text),
        "output": "",
    }
    if write:
        dst = src.with_name(f"{src.stem}.scoped{src.suffix}")
        dst.write_text(
            "\n".join(res["kept"]) + ("\n" if res["kept"] else ""), encoding="utf-8"
        )
        payload["output"] = str(dst)
    return _ok(**payload)


# ─────────────── 2026-12-06: 攻击面 / 假设 / 查重 / 对抗验证 / 复盘 ───────────────

HYPOTHESIS_CATEGORIES = ("web", "api", "js", "content", "ports", "repo")
_JOURNAL = Path(
    __import__("os").environ.get(
        "BOUNTY_JOURNAL",
        str(_ROOT / ".deepcode" / "skills" / "field-journal" / "precedent-pentest.md"),
    )
)


@mcp.tool()
def bounty_surface_build(domain: str, write: bool = True, enrich: bool = True) -> str:
    """汇总本地 artifacts 为结构化攻击面（surface.md + surface.json），不发起新请求。

    六类入口: web(live)/ports/historical(gau)/js/content/nuclei；另列带 query 参数的 URL。
    scope_text 可用时逐类过滤，计数只反映 IN 资产，过滤统计进 scope_filters。
    write=False 只返回内容不落盘。下一步用 bounty_hypothesis_add 最多写 3 条可证伪假设。
    enrich=True（默认）时在返回的 audit 里附带 artifacts/ 的确定性排序（rank）、
    入口/sink 清单（sinks，含符号链接策略）与 THREAT_MODEL.md（存在时）。"""
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    if row["kind"] != "domain":
        return _err(
            "surface build applies to domain targets (repo 目标用 codegraph/verifier)"
        )
    adir = _art_dir(row["domain"])
    text, warnings, source = _scope_text_for(row)
    surface = build_surface(adir, text, row["domain"])
    surface["domain"] = row["domain"]
    surface["scope_source"] = source
    md = render_surface_md(surface, row["domain"], row["repo_ref"] or "")
    payload = {
        "domain": row["domain"],
        "counts": surface["counts"],
        "top_params": surface["params"],
        "scope_source": source,
        "scope_filters": surface["scope_filters"],
        "warnings": warnings,
        "surface": surface,
        "markdown": md if not write else "",
    }
    # R2: artifact safety (symlinks are never followed) + content-hash coverage
    # against the previous build so changed recon inputs are visible.
    current_hashes = artifact_snapshot(adir)
    payload["artifact_safety"] = artifact_safety_report(adir)
    payload["artifact_coverage"] = artifact_coverage(
        load_surface_hashes(adir), current_hashes
    )
    if enrich:
        audit: dict = {}
        try:
            audit["rank"] = _enh.rank_workspace(adir)
        except Exception as exc:
            audit["rank"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        try:
            audit["sinks"] = _enh.sinks_workspace(adir)
        except Exception as exc:
            audit["sinks"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        tm = _enh.load_threat_model_file(adir)
        if tm is None and (row["repo_ref"] or "").strip():
            tm = _enh.load_threat_model_file(row["repo_ref"])
        audit["threat_model"] = tm.to_dict() if tm is not None else None
        org_ctx = _enh.load_org_context_file(adir)
        if org_ctx is None and (row["repo_ref"] or "").strip():
            org_ctx = _enh.load_org_context_file(row["repo_ref"])
        audit["org_context"] = org_ctx.to_dict() if org_ctx is not None else None
        payload["audit"] = audit
    if write:
        md_path = adir / "surface.md"
        json_path = adir / "surface.json"
        md_path.write_text(md, encoding="utf-8")
        json_path.write_text(
            json.dumps(surface, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        save_surface_hashes(adir, current_hashes)
        ledger = _enh.sync_surface_coverage(adir, row["domain"], surface)
        payload["md_path"] = str(md_path)
        payload["json_path"] = str(json_path)
        payload["coverage"] = {
            "path": str(_enh.coverage_path(adir)),
            "summary": cnt_summary(ledger),
        }
    return _ok(**payload)


@mcp.tool()
def bounty_hypothesis_add(
    domain: str,
    category: str,
    title: str,
    request: str,
    expected: str,
    impact: str,
    cost: str,
    refutation: str,
) -> str:
    """记录一条可证伪假设（每个目标最多 3 条 active，逼先做最有价值的）。

    category: web|api|js|content|ports|repo。七个字段全必填 — 尤其 refutation
    （什么观察结果会证明假设错），没有证伪条件的假设不许进队列。
    返回 {ok, hypothesis_id, active_count, max_active}。
    """
    category = (category or "").strip().lower()
    if category not in HYPOTHESIS_CATEGORIES:
        return _err(f"invalid category {category!r} (expect {HYPOTHESIS_CATEGORIES})")
    fields = {
        "title": title,
        "request": request,
        "expected": expected,
        "impact": impact,
        "cost": cost,
        "refutation": refutation,
    }
    empty = [k for k, v in fields.items() if not (v or "").strip()]
    if empty:
        return _err(f"missing required fields: {', '.join(empty)}")
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    with _db() as conn:
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM hypotheses WHERE target_id = ? AND status = 'active'",
            (row["id"],),
        ).fetchone()["n"]
        if active >= 3:
            return _err(
                f"{row['domain']} already has 3 active hypotheses — refute/close one first",
                active_count=active,
            )
        now = _now()
        cur = conn.execute(
            "INSERT INTO hypotheses (target_id, category, title, request, expected, impact, "
            "cost, refutation, status, note, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                row["id"],
                category,
                title.strip(),
                request.strip(),
                expected.strip(),
                impact.strip(),
                cost.strip(),
                refutation.strip(),
                "active",
                "",
                now,
                now,
            ),
        )
    return _ok(
        hypothesis_id=cur.lastrowid,
        active_count=active + 1,
        max_active=3,
        domain=row["domain"],
    )


@mcp.tool()
def bounty_hypothesis_list(domain: str = "", status: str = "") -> str:
    """列出假设（可按目标/状态过滤）；返回 hypotheses + active counts per target。"""
    with _db() as conn:
        sql = "SELECT h.*, t.domain FROM hypotheses h JOIN targets t ON t.id = h.target_id"
        conds, args = [], []
        if domain.strip():
            row = _lookup_target(domain)
            if row is None:
                return _err(f"target '{domain}' not in ledger")
            conds.append("h.target_id = ?")
            args.append(row["id"])
        if status.strip():
            conds.append("h.status = ?")
            args.append(status.strip())
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY h.id DESC LIMIT 100"
        rows = [dict(r) for r in conn.execute(sql, args)]
    return _ok(hypotheses=rows, count=len(rows))


@mcp.tool()
def bounty_hypothesis_update(hypothesis_id: int, status: str, note: str = "") -> str:
    """推进假设状态: active → passed / refuted / abandoned。note 记观察结果。"""
    if status not in ("active", "passed", "refuted", "abandoned"):
        return _err("status must be active|passed|refuted|abandoned")
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM hypotheses WHERE id = ?", (hypothesis_id,)
        ).fetchone()
        if row is None:
            return _err(f"hypothesis #{hypothesis_id} not found")
        merged = (row["note"] + ("\n" if row["note"] and note else "") + note).strip()
        conn.execute(
            "UPDATE hypotheses SET status = ?, note = ?, updated_at = ? WHERE id = ?",
            (status, merged, _now(), hypothesis_id),
        )
    return _ok(hypothesis_id=hypothesis_id, old_status=row["status"], status=status)


@mcp.tool()
def bounty_dedupe_check(
    finding_id: int,
    keywords: str = "",
    verdict: str = "review",
    note: str = "",
    program: str = "",
) -> str:
    """提交前查重闸门 — 查询 h1/bugcrowd 已披露库，人工裁决 clear/dup/review 落台账。

    首次 verdict=review 只返回候选（h1 + bugcrowd 命中，同程序命中优先）；确认不重复后
    调用 verdict=clear（命中 >0 时必须给 note 说明差异），确认撞车用 verdict=dup。
    keywords 为空时自动拼 finding.title + vuln_type + domain；program 为空时从
    finding→target→program 自动取，并按同程序优先排序。查重索引报错（errors 非空）时
    拒绝 clear（避免在索引缺失/损坏时误清）。bounty_finding_gate 只认最新 verdict=clear。
    """
    verdict = (verdict or "review").strip().lower()
    if verdict not in ("review", "clear", "dup"):
        return _err("verdict must be review|clear|dup")
    with _db() as conn:
        finding = conn.execute(
            "SELECT f.*, t.domain AS domain, p.name AS program_name "
            "FROM findings f JOIN targets t ON t.id = f.target_id "
            "JOIN programs p ON p.id = t.program_id WHERE f.id = ?",
            (finding_id,),
        ).fetchone()
        if finding is None:
            return _err(f"finding #{finding_id} not found")
        explicit_keywords = bool(keywords.strip())
        evidence_text = str(finding["evidence"] or "")[:600]
        notes_text = str(finding["notes"] or "")[:400]
        signature = normalize_signature(
            " ".join(
                [
                    finding["title"] or "",
                    finding["vuln_type"] or "",
                    finding["domain"] or "",
                    evidence_text,
                    notes_text,
                ]
            )
        )
        if explicit_keywords:
            kw = keywords.strip()
        else:
            parts = [
                finding["title"] or "",
                finding["vuln_type"] or "",
                finding["domain"] or "",
            ]
            sig_terms = (
                list(signature["paths"][:4])
                + list(signature["params"][:6])
                + [c.replace("_", " ") for c in signature["vuln_classes"][:3]]
            )
            joined = " ".join(parts).lower()
            for term in sig_terms:
                if term and term.lower() not in joined:
                    parts.append(term)
                    joined += " " + term.lower()
            kw = " ".join(p for p in parts if p).strip()
        prog = program.strip() or (finding["program_name"] or "")
        internal = internal_duplicate_check(conn, finding_id)
        matches = dedupe_search(kw, program=prog)
        search_kw = kw
        for extra in list(signature["paths"][:4]) + list(signature["params"][:6]):
            if extra and extra not in search_kw:
                search_kw += " " + extra
        try:
            corpus_hits = corpus_search(search_kw, program=prog, ledger_db=DB_PATH)
        except Exception:  # corpus lookup must not break the dedupe gate
            corpus_hits = []
        try:
            known_hits = known_issues_search(prog, search_kw, ledger_db=DB_PATH)
        except Exception:  # known issues lookup must not break the dedupe gate
            known_hits = []
        baseline_hits = int(matches.get("hits") or 0)
        total_hits = baseline_hits + len(corpus_hits) + len(known_hits)
        if verdict == "clear" and matches.get("errors"):
            return _err(
                "dedupe search incomplete (lookup errors) — cannot clear while index "
                "errors exist; fix H1_BRAIN_DB/BC_BRAIN_DB paths and re-run",
                errors=matches["errors"],
                sources=matches.get("sources", {}),
            )
        if verdict == "clear" and (total_hits > 0 or internal) and not note.strip():
            return _err(
                "dedupe hits exist — clearing requires note explaining why this is distinct",
                hits=baseline_hits,
                hits_total=total_hits,
                h1=matches.get("h1", []),
                bugcrowd=matches.get("bugcrowd", []),
                corpus=corpus_hits,
                known_issues=known_hits,
                internal_duplicates=internal,
                sources=matches.get("sources", {}),
            )
        stored = {
            **matches,
            "corpus": corpus_hits,
            "known_issues": known_hits,
            "signature": signature,
            "hits_total": total_hits,
        }
        conn.execute(
            "INSERT INTO dedupe_checks (finding_id, keywords, result, verdict, note, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                finding_id,
                kw,
                json.dumps(stored, ensure_ascii=False),
                verdict,
                note.strip(),
                _now(),
            ),
        )
        conn.commit()
    same_program_hits = sum(1 for row in corpus_hits if row.get("same_program"))
    return _ok(
        finding_id=finding_id,
        verdict=verdict,
        program=prog,
        keywords=kw,
        auto_keywords=not explicit_keywords,
        hits=baseline_hits,
        hits_total=total_hits,
        h1=matches.get("h1", []),
        bugcrowd=matches.get("bugcrowd", []),
        corpus=corpus_hits,
        known_issues=known_hits,
        signature=signature,
        same_program_hits=same_program_hits,
        sources=matches.get("sources", {}),
        internal_duplicates=internal,
        deterministic_hits=len(internal),
        short_circuit=bool(
            verdict == "review" and (internal or corpus_hits or known_hits)
        ),
        errors=matches.get("errors", []),
        hint=(
            "hits_total>0 → 逐条对比同项目 endpoint/漏洞类/known_issues；"
            "确认不同再 verdict=clear 并写 note"
        ),
    )


@mcp.tool()
def bounty_verify_finding(
    finding_id: int,
    lens: str,
    verdict: str,
    note: str = "",
    level: str = "",
    output: str = "",
    expected_nonce: str = "",
    returncode: int = -1,
    witness_json: str = "",
) -> str:
    """对抗验证三视角之一（repro / impact / dedupe），append-only，任一 fail → rejected。

    repro: 能否按证据原样复现（失败即 reject）；impact: 影响是否落 G2 信任边界且可被
    拒绝模板打回（NA 模拟）；dedupe: 与 bounty_dedupe_check 结论一致。
    三视角全部 pass 后 findings.status 自动置 verified；之后仍须过 bounty_finding_gate。

    output/expected_nonce/returncode 传入本次复现的输出时先做证据分类：
    harness/env 失败或输出截断不会把 finding 判死（stored_verdict=retry），
    可用 witness_json（JSON 字符串/数组）登记内容寻址 witness。
    """
    lens = (lens or "").strip().lower()
    verdict = (verdict or "").strip().lower()
    if lens not in VERIFY_LENSES:
        return _err(f"lens must be one of {VERIFY_LENSES}")
    if verdict not in ("pass", "fail"):
        return _err("verdict must be pass|fail")
    evidence = classify_verify_evidence(
        output,
        note,
        expected_nonce=expected_nonce,
        returncode=returncode if returncode >= 0 else None,
    )
    stored_verdict = effective_verdict(verdict, evidence["class"])
    if verdict == "fail" and not note.strip() and stored_verdict == verdict:
        return _err("fail verdict requires note explaining the refutation")
    note_body = note.strip() or evidence["reason"]
    stored_note = (
        note_with_class(note_body, evidence["class"])
        if stored_verdict == RETRY_VERDICT
        else note_body
    )
    witness_ids: list[str] = []
    with _db() as conn:
        finding = conn.execute(
            "SELECT * FROM findings WHERE id = ?", (finding_id,)
        ).fetchone()
        if finding is None:
            return _err(f"finding #{finding_id} not found")
        conn.execute(
            "INSERT INTO verifications (finding_id, lens, verdict, note, created_at) "
            "VALUES (?,?,?,?,?)",
            (finding_id, lens, stored_verdict, stored_note, _now()),
        )
        if evidence["class"]:
            conn.execute(
                "UPDATE findings SET evidence_class = ? WHERE id = ?",
                (evidence["class"], finding_id),
            )
        elif stored_verdict == "pass":
            conn.execute(
                "UPDATE findings SET evidence_class = '' WHERE id = ?", (finding_id,)
            )
        status = refresh_finding_status(conn, finding_id)
        latest = latest_verifications(conn, finding_id)
        level_result = None
        if level.strip() and stored_verdict == verdict:
            level_result = _enh.set_verification_level(
                conn,
                finding_id,
                level.strip().lower(),
                lens=lens,
                verdict=verdict,
                note=note_body,
            )
            refreshed = conn.execute(
                "SELECT status FROM findings WHERE id = ?", (finding_id,)
            ).fetchone()
            status = refreshed["status"] if refreshed else status
        for item in parse_witness_payload(witness_json):
            recorded = witness_record(
                conn, finding_id, item["kind"], item["content"], created_at=_now()
            )
            if recorded.get("ok"):
                witness_ids.append(recorded["witness_id"])
        observed = _enh.observe_finding(conn, finding_id, event_type="VERIFY")
    return _ok(
        finding_id=finding_id,
        lens=lens,
        verdict=verdict,
        stored_verdict=stored_verdict,
        status=status,
        latest=latest,
        remaining=[l for l in VERIFY_LENSES if l not in latest],
        level_result=level_result,
        occurrence_id=observed.get("occurrence_id"),
        evidence_class=evidence["class"],
        evidence_reason=evidence["reason"],
        retry_recommended=evidence["retry_recommended"],
        witness_ids=witness_ids,
    )


def _finding_context(
    conn: sqlite3.Connection, finding_id: int
) -> tuple[sqlite3.Row | None, Path | None, Path | None]:
    """Resolve (target row, artifacts dir, workspace dir) for a ledger finding."""
    row = conn.execute(
        "SELECT t.* FROM findings f JOIN targets t ON t.id = f.target_id WHERE f.id = ?",
        (finding_id,),
    ).fetchone()
    if row is None:
        return None, None, None
    adir = ROOT / "artifacts" / _slug(row["domain"])
    ws: Path | None = None
    ref = (row["repo_ref"] or "").strip()
    if ref:
        candidate = Path(ref).expanduser()
        if candidate.is_dir():
            ws = candidate
    if ws is None and adir.is_dir():
        ws = adir
    return row, adir, ws


@mcp.tool()
def bounty_finding_gate(
    finding_id: int, run_poc: bool = False, current_snapshot: str = ""
) -> str:
    """提交前证据门（本地）：三视角 pass + dedupe clear + evidence 非空 + 指纹/occurrence
    + 威胁模型 Not wanted 否决（artifacts 或 repo_ref 下的 THREAT_MODEL.md）+ 可执行 PoC
    门（workspace/.exploit/exploit.sh，run_poc=True 或脚本存在时跑；不过门 → blocking 加
    poc_gate）。current_snapshot 传入时按 Mantis stale 规则重算 reportability。

    与 bounty_report_gate（报告文本 G1-G8）互补：本门看台账证据链，报告门看文本质量。
    reportability.blocked_by（Tier 3 复现级别、stale snapshot、R2 证据/引用/witness 完整性等）
    会并入顶层 blocking；因此 ok=true 同时意味着 reportability.reportable=true。
    返回 {ok, gates, blocking, dedupe, reportability, evidence}；blocking 非空 = 不许提交。
    """
    with _db() as conn:
        res = finding_gate(conn, finding_id)
        _, adir, ws = _finding_context(conn, finding_id)
        reportability = _enh.reportability(
            conn,
            finding_id,
            current_snapshot=current_snapshot,
            repo_root=str(ws) if ws else None,
        )
        res["reportability"] = reportability
        try:
            extras = _enh.gate_extras(
                conn, finding_id, adir=adir, workspace=ws, run_poc=run_poc
            )
        except Exception as exc:  # 证据扩展失败不得拖垮主门，但要可见
            extras = {"error": f"{type(exc).__name__}: {exc}"}
        res["evidence"] = extras
        blocking = list(res.get("blocking") or [])
        for item in reportability.get("blocked_by") or []:
            if item not in blocking:
                blocking.append(item)
        for item in extras.get("blocking") or []:
            if item not in blocking:
                blocking.append(item)
        poc = extras.get("poc")
        if (
            isinstance(poc, dict)
            and poc.get("ok") is False
            and poc.get("status") != "NO_WORKSPACE"
        ):
            if "poc_gate" not in blocking:
                blocking.append("poc_gate")
        res["blocking"] = blocking
        res["ok"] = bool(res.get("ok")) and not blocking
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_retro_record(
    program: str,
    target: str,
    outcome: str,
    missed_signal: str = "",
    dup_reason: str = "",
    root_cause: str = "",
    predictive_signal: str = "",
    lesson: str = "",
    append_journal: bool = False,
) -> str:
    """战役复盘闭环 — 落 retros 台账 + retros/<date>-<slug>.md，可选追加 field-journal。

    outcome: miss|dup|reject|na|triaged|paid|informative。至少给 root_cause 或 lesson
    （否则复盘无沉淀价值）。predictive_signal = 下次可观测、可提前预警的信号。
    append_journal=True 时在 field-journal/precedent-pentest.md 追加一条（幂等：同 id 不重复）。
    """
    outcome = (outcome or "").strip().lower()
    if outcome not in RETRO_OUTCOMES:
        return _err(f"outcome must be one of {RETRO_OUTCOMES}")
    if not program.strip() or not target.strip():
        return _err("program and target are required")
    if not (root_cause.strip() or lesson.strip()):
        return _err("at least root_cause or lesson is required")
    now = _now()
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO retros (program, target, outcome, missed_signal, dup_reason, "
            "root_cause, predictive_signal, lesson, artifact, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                program.strip(),
                target.strip(),
                outcome,
                missed_signal.strip(),
                dup_reason.strip(),
                root_cause.strip(),
                predictive_signal.strip(),
                lesson.strip(),
                "",
                now,
            ),
        )
        retro_id = int(cur.lastrowid)
    record = {
        "id": retro_id,
        "program": program.strip(),
        "target": target.strip(),
        "outcome": outcome,
        "missed_signal": missed_signal.strip(),
        "dup_reason": dup_reason.strip(),
        "root_cause": root_cause.strip(),
        "predictive_signal": predictive_signal.strip(),
        "lesson": lesson.strip(),
        "created_at": now,
    }
    retros_dir = ROOT / "retros"
    retros_dir.mkdir(parents=True, exist_ok=True)
    path = (
        retros_dir
        / f"{now[:10]}-{retro_id}-{_slug(record['program'])}-{_slug(record['target'])}.md"
    )
    path.write_text(render_retro_md(record), encoding="utf-8")
    journal = {"appended": False}
    if append_journal and _JOURNAL.is_file():
        marker = f"retro #{retro_id}"
        text = _JOURNAL.read_text(encoding="utf-8", errors="replace")
        if marker not in text:
            bullet = (
                f"- {now[:10]} [{record['program']}/{record['target']}] {outcome}: "
                f"{record['lesson'] or record['root_cause']}"
                f"（signal: {record['predictive_signal'] or '—'}，{marker}）\n"
            )
            if "## 赏金复盘（自动追加）" not in text:
                text = text.rstrip() + "\n\n## 赏金复盘（自动追加）\n\n"
            text += bullet
            _JOURNAL.write_text(text, encoding="utf-8")
            journal = {"appended": True, "path": str(_JOURNAL)}
        else:
            journal = {
                "appended": False,
                "reason": "already present",
                "path": str(_JOURNAL),
            }
    with _db() as conn:
        conn.execute(
            "UPDATE retros SET artifact = ? WHERE id = ?", (str(path), retro_id)
        )
    return _ok(retro_id=retro_id, artifact=str(path), journal=journal)


# ─────────────────────────── bounty-gym 本地靶场 ───────────────────────────

_GYM: dict = {"proc": None, "port": 0, "log": None}


def _gym_running(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.6)
        return s.connect_ex(("127.0.0.1", int(port))) == 0


@mcp.tool()
def bounty_gym(
    action: str = "status",
    port: int = 3999,
    findings_path: str = "",
    out_path: str = "",
) -> str:
    """bounty-gym 本地受控靶场（127.0.0.1）— 练攻击面/假设/PoC/证据门，不碰外部资产。

    action:
      status = 探测端口 + 已启动 pid；
      start = 启动 gym/server.py（默认 3999，后台、无控制台窗口）；
      stop = 停止本 server 启动的靶场；
      scenarios = 列出 ground truth（scenarios.json）；
      score = 用 findings_path 的 JSON 对照 scenarios 计分（recall/precision/FP/gate），
              可选 out_path 写结果文件。
    """
    action = (action or "status").strip().lower()
    gym = _SCRIPTS / "gym"
    if action not in ("status", "start", "stop", "scenarios", "score"):
        return _err(f"unknown action {action!r} (status|start|stop|scenarios|score)")
    if action == "scenarios":
        path = gym / "scenarios.json"
        if not path.is_file():
            return _err(f"scenarios missing: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        return _ok(count=len(data), scenarios=data, path=str(path))
    if action == "status":
        running = _gym_running(port)
        return _ok(
            running=running,
            port=port,
            url=f"http://127.0.0.1:{port}" if running else "",
            pid=(_GYM.get("proc").pid if _GYM.get("proc") and running else None),
        )
    if action == "start":
        if _gym_running(port):
            return _ok(started=False, running=True, port=port, note="already listening")
        server = gym / "server.py"
        if not server.is_file():
            return _err(f"gym server missing: {server}")
        log = gym / "gym.log"
        try:
            flags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if sys.platform == "win32"
                else 0
            )
            fh = open(log, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
            proc = subprocess.Popen(
                [sys.executable, str(server), "--port", str(int(port))],
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                creationflags=flags,
                shell=False,
            )
            fh.close()
        except OSError as exc:
            return _err(f"failed to start gym: {exc}")
        for _ in range(20):
            time.sleep(0.15)
            if _gym_running(port):
                break
        _GYM.update({"proc": proc, "port": int(port), "log": str(log)})
        return _ok(
            started=True,
            running=_gym_running(port),
            port=port,
            pid=proc.pid,
            url=f"http://127.0.0.1:{port}",
            log=str(log),
        )
    if action == "stop":
        proc = _GYM.get("proc")
        if proc is None or proc.poll() is not None:
            return _ok(stopped=False, note="not started by this server process")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        _GYM.update({"proc": None})
        return _ok(stopped=True, port=port)
    # score
    if not findings_path.strip():
        return _err("findings_path is required for action=score")
    fpath = Path(findings_path)
    spath = gym / "scenarios.json"
    if not fpath.is_file():
        return _err(f"findings file missing: {fpath}")
    if not spath.is_file():
        return _err(f"scenarios missing: {spath}")
    raw = json.loads(fpath.read_text(encoding="utf-8"))
    findings = raw.get("findings", raw) if isinstance(raw, dict) else raw
    scenarios = json.loads(spath.read_text(encoding="utf-8"))
    score = score_findings(findings, scenarios)
    if out_path.strip():
        Path(out_path).write_text(
            json.dumps(score, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        score["out_path"] = out_path
    return _ok(**score)


# ─────────────────────────── takeover_recon（被动子域接管） ───────────────────────────

# 引擎层 (CT 枚举/DNS 分类/HTTP 探测/worker) 2026-11-04 拆分到同目录 bounty_takeover.py
# (文件大小纪律); _TAKEOVER_RUNNING 注册表在该模块, 工具面只保留包装与轮询。


@mcp.tool()
def bounty_takeover_scan(domain: str, timeout_s: int = 900) -> str:
    """被动子域接管侦察（CT 枚举 → DNS 掉线分类 → HTTP 签名验证）。零登录、GET/HEAD、合规门控。

    只对台账中 in_scope+authorized 的 domain 目标执行；纯被动，不登录、不 claim、不利用。
    proof-of-takeover / claim 是独立的、需用户批准的动作，本工具绝不执行。
    依赖 dnspython + requests（缺失时返回明确错误）。立即返回 scan_id，用
    bounty_takeover_status(scan_id=...) 轮询。产物落盘 BOUNTY_ROOT/artifacts/<domain>/。
    """
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    if row["kind"] != "domain":
        return _err(
            "takeover scan applies to domain targets only (this is a repo target)"
        )
    missing = [n for n in ("dns", "requests") if importlib.util.find_spec(n) is None]
    if missing:
        return _err(
            f"missing deps for takeover scan: {missing} (pip install dnspython requests)"
        )
    d = row["domain"]
    adir = _art_dir(d)
    timeout_s = max(1, int(timeout_s))
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO runs (target_id, stage, status, summary, artifact, started_at, finished_at) "
            "VALUES (?,?,?, '', '', ?, '')",
            (row["id"], "takeover_passive", "running", _now()),
        )
        scan_id = int(cur.lastrowid)
    cancel_event = threading.Event()
    meta = {
        "t0": time.monotonic(),
        "timeout": timeout_s,
        "thread": None,
        "cancel_event": cancel_event,
    }
    _TAKEOVER_RUNNING[scan_id] = meta
    t = threading.Thread(
        target=takeover_worker,
        args=(scan_id, d, adir, _db, _now, cancel_event),
        daemon=True,
    )
    meta["thread"] = t
    t.start()
    return _ok(
        scan_id=scan_id,
        stage="takeover_passive",
        status="running",
        hint="poll bounty_takeover_status(scan_id=...) until status != 'running'",
    )


@mcp.tool()
def bounty_takeover_status(scan_id: int) -> str:
    """轮询被动接管扫描状态；超时会请求取消 worker（不再继续调度新查询）。"""
    with _db() as conn:
        row = conn.execute(
            "SELECT r.*, t.domain FROM runs r JOIN targets t ON t.id = r.target_id WHERE r.id = ?",
            (scan_id,),
        ).fetchone()
    if row is None:
        return _err(f"scan #{scan_id} not found")
    meta = _TAKEOVER_RUNNING.get(scan_id)
    if meta is None:
        if row["finished_at"]:
            stored = (
                json.loads(row["summary"])
                if row["summary"]
                else {"status": row["status"]}
            )
            return _ok(scan_id=scan_id, finished=True, **stored)
        return _ok(
            scan_id=scan_id,
            status="orphaned",
            hint="server restarted while scan was running — rerun bounty_takeover_scan",
        )
    thread = meta.get("thread")
    if thread is not None and thread.is_alive():
        if time.monotonic() - meta["t0"] > meta["timeout"]:
            event = meta.get("cancel_event")
            if event is not None:
                event.set()
            return _ok(
                scan_id=scan_id,
                status="timeout",
                cancel_requested=True,
                hint="scan exceeded timeout_s; cancellation requested — poll again for final status",
            )
        return _ok(
            scan_id=scan_id,
            stage="takeover_passive",
            status="running",
            elapsed_s=round(time.monotonic() - meta["t0"], 1),
        )
    stored = json.loads(row["summary"]) if row["summary"] else {"status": row["status"]}
    return _ok(scan_id=scan_id, finished=True, **stored)


# ────────────────────────── 2026-11-01: 范围审计 / 提交门禁 / 选题记分卡 ──────────────────────────
# RIPE NCC excluding 教训 (排除条款藏 expand 详情层) + 元教训 "缺的不是工具是接线" —
# 三个已存在独立脚本的 MCP 关键路径接线。脚本: bounty/{scope_audit,report_check,target_score}.py
# 2026-11-04 P3-1: 引擎体拆到 bounty_gates.py (scope_audit_core/report_gate_core/target_score_core),
#   本文件只留 @mcp.tool() 薄包装; _run_script 留在本文件 = mock 接缝 (冒烟 patch bm._run_script)。
_SCRIPTS = Path(
    __import__("os").environ.get(
        "BOUNTY_SCRIPTS", str(Path(__file__).resolve().parents[2] / "bounty")
    )
)


def _run_script(name: str, args: list[str], timeout: int = 120) -> tuple[int, str, str]:
    """跑 bounty/ 下的独立脚本 → (rc, stdout, stderr); 启动失败 rc=-1."""
    try:
        proc = subprocess.run(
            [sys.executable, str(_SCRIPTS / name), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            # 2026-11-05: stdin 必须断开 — 子进程继承的是 MCP JSON-RPC 管道,
            # 某些环境 (本机 node CLI stdio 管道) 下解释器启动期 stdio 定位阻塞,
            # 脚本 60s 无输出 → 客户端超时; DEVNULL 后 0.23s 完成。脚本均不读 stdin。
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, "", str(e)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


@mcp.tool()
def bounty_scope_audit(
    targets: list[str], scope_text: str = "", scope_file: str = "", program: str = ""
) -> str:
    """资产详情层范围审计 (scope_audit.py 接线) — RIPE NCC excluding 教训工具化, 侦察前 MUST 过。

    对每个 target 输出 OUT/IN/UNKNOWN + 原文引用; 排除一票否决 (§0): OUT = 命中
    excluding/except/not eligible 排除条款, UNKNOWN = 需人工复核不得当 IN 用。
    scope 来源可叠加: scope_text = 浏览器抓的 expand 详情层原文; scope_file = 保存的页面;
    program = H1 handle, 自动读 h1_data.db scopes (资产行 + instruction 详情层)。
    返回 {ok, targets[], exclusions[], warnings[], detail_layer}。detail_layer=suspected_missing
    表示输入像裸表行 — IN 不可信, 先逐资产展开详情再审。
    """
    return scope_audit_core(
        targets,
        scope_text,
        scope_file,
        program,
        run_script=_run_script,
        db_factory=_db,
        lookup_target=_lookup_target,
        now_fn=_now,
    )


@mcp.tool()
def bounty_report_gate(
    report_path: str,
    program: str = "",
    attachments: str = "",
    sim_ack: bool = False,
    known_issues_ack: bool = False,
    sim_artifact: str = "",
    known_issues_artifact: str = "",
) -> str:
    """G1-G8 提交门禁 (report_check.py 接线) — 提交前 MUST 调用, 机器强制不靠自觉。

    G1 付费先例 / G2 信任边界红线 / G3 证据三件套 / G4 对抗性 NA 模拟 / G5 撞车先例 +
    G5b Known issues / G6 自家历史 / G7 low-info 增量能力 / G8 policy 合规。
    任何 FAIL → ok=false + blocking (G5/G6 WARN 不拦);
    exit 0=PASS 1=FAIL 2=报告缺失。
    sim_ack=true 声明已完成 G4 (拿两份 NA 模板原文攻击报告, 改到写不出 NA 为止);
    known_issues_ack=true 声明已核对 Known issues 面板 (G5b, 未核=FAIL)。
    sim_artifact / known_issues_artifact 可选：提供工件路径时 G4/G5b 校验存在、非空与 sha256。
    返回 {ok, exit_code, overall, blocking[], gates{}, artifact, known_issues_baseline};
    artifact = <report>.check.md 工件路径 (含 G1 证据 + G4 模拟提示词 + 五条铁律);
    known_issues_baseline = G5b 离线 diff 基线 (最新面板快照 meta, 无快照 null)。
    """
    policy_profile = ""
    pname = (program or "").strip()
    if pname:
        try:
            with _db() as conn:
                prow = conn.execute(
                    "SELECT policy_profile FROM programs WHERE name = ?", (pname,)
                ).fetchone()
            if prow is not None and (prow["policy_profile"] or "").strip() not in (
                "",
                "{}",
            ):
                policy_profile = prow["policy_profile"]
        except sqlite3.Error:
            policy_profile = ""
    raw = report_gate_core(
        report_path,
        program,
        attachments,
        sim_ack,
        known_issues_ack,
        run_script=_run_script,
        known_issues_baseline=_known_issues_baseline(program),
        policy_profile=policy_profile,
        sim_artifact=sim_artifact,
        known_issues_artifact=known_issues_artifact,
    )
    result = augment_report_gate(raw, report_path)
    try:
        from core.extension_api.runtime_bridge import send_handoff

        data = json.loads(result)
        if isinstance(data, dict):
            data["handoff"] = send_handoff(
                "report",
                "report_gate",
                {
                    "report_path": report_path,
                    "program": program,
                    "ok": bool(data.get("ok")),
                    "blocking": list(data.get("blocking") or [])[:20],
                },
                source="bounty_mcp",
            ).to_dict()
            return json.dumps(data, ensure_ascii=False)
    except Exception:  # noqa: BLE001 - handoff telemetry is non-blocking
        pass
    return result


# ───────────── 2026-11-04: H1 Signal trial 配额台账 (P1-1) ─────────────
TRIAL_MAX = (
    3  # H1 Signal trial 上限; keep in sync: target_score.py gates 文案 "trial=N/3"
)


def _trial_left() -> int:
    """当前 trial 配额 = clamp(TRIAL_MAX + SUM(delta), 0, TRIAL_MAX)。"""
    with _db() as conn:
        raw = conn.execute(
            "SELECT COALESCE(SUM(delta), 0) AS s FROM trial_ledger"
        ).fetchone()["s"]
    return max(0, min(TRIAL_MAX, TRIAL_MAX + int(raw)))


@mcp.tool()
def bounty_trial_ledger(
    action: str = "status", program: str = "", note: str = ""
) -> str:
    """H1 Signal trial 配额台账 — bounty_target_score --trial-left 的数据源 (每次 signal 申请消耗 1)。

    action: use = 消耗 1 (配额 0 时拒绝); grant = 回补 1 (已满 TRIAL_MAX=3 时拒绝);
    reset = 回满到 3; status = 只读查询。全部动作落 append-only 流水表 trial_ledger,
    余额 = clamp(3 + SUM(delta), 0, 3)。program/note 仅作备注。
    返回 {ok, action, trial_left, trial_max, entries} (entries=最近 20 条流水)。
    """
    action = action.strip().lower()
    if action not in ("use", "grant", "reset", "status"):
        return _err(f"unknown action {action!r} (use|grant|reset|status)")
    with _db() as conn:
        raw = int(
            conn.execute(
                "SELECT COALESCE(SUM(delta), 0) AS s FROM trial_ledger"
            ).fetchone()["s"]
        )
        left = max(0, min(TRIAL_MAX, TRIAL_MAX + raw))
        if action == "use":
            if left <= 0:
                return _err(
                    f"trial 配额已耗尽 (0/{TRIAL_MAX}) — 等回补或走 signal-free 提交"
                )
            delta = -1
        elif action == "grant":
            if left >= TRIAL_MAX:
                return _err(f"trial 配额已满 ({TRIAL_MAX}/{TRIAL_MAX})")
            delta = 1
        elif action == "reset":
            delta = -raw  # 令 SUM(delta)=0 → 余额回到 TRIAL_MAX
        else:
            delta = 0
        if action != "status":
            conn.execute(
                "INSERT INTO trial_ledger (action, delta, program, note, created_at) VALUES (?,?,?,?,?)",
                (action, delta, program.strip(), note.strip(), _now()),
            )
        left = max(0, min(TRIAL_MAX, TRIAL_MAX + raw + delta))
        entries = [
            dict(r)
            for r in conn.execute(
                "SELECT id, action, delta, program, note, created_at "
                "FROM trial_ledger ORDER BY id DESC LIMIT 20"
            )
        ]
    return _ok(action=action, trial_left=left, trial_max=TRIAL_MAX, entries=entries)


@mcp.tool()
def bounty_target_score(program: str, weakness: str = "", trial_left: int = -1) -> str:
    """选题记分卡 (target_score.py 接线) — SKILL §1 资格筛查机械化, 投入侦察前先打分。

    付费先例 (0-45, H1+BC 已披露付费率) × 竞争度 (0-30, 披露密度+自家 dup 率) ×
    自家失败史 (0-25, h1_data 状态+台账 self_history) → total/100 + GO/WATCH/SKIP
    (>=70 GO / >=45 WATCH / 否则 SKIP); gates 输出账户约束 (不注册账号 + trial 配额)。
    trial_left: -1 (默认) 自动查 bounty_trial_ledger 台账余额; 显式 0..3 可覆盖。
    分数是排序信号不是判决 — 提交前仍过 bounty_report_gate G1-G8。
    返回 {ok, total, verdict, dimensions{paid,competition,own}, gates[]}。
    """
    raw = target_score_core(
        program, weakness, trial_left, run_script=_run_script, trial_left_fn=_trial_left
    )
    try:
        data = json.loads(raw)
        if data.get("ok"):
            with _db() as conn:
                rows = conn.execute(
                    "SELECT t.domain, t.preflight FROM targets t "
                    "JOIN programs p ON p.id = t.program_id "
                    "WHERE p.name = ? AND COALESCE(t.preflight, '') != '' ORDER BY t.id",
                    (program.strip(),),
                ).fetchall()
            if rows:
                data["preflight"] = [
                    {
                        "domain": r["domain"],
                        **{
                            k: v
                            for k, v in (json.loads(r["preflight"]) or {}).items()
                            if k in ("verdict", "blockers", "cautions")
                        },
                    }
                    for r in rows
                ]
            return json.dumps(data, ensure_ascii=False)
    except (ValueError, sqlite3.Error, TypeError):
        pass
    return raw


# ───────────── 2026-11-04: G5b Known issues 面板快照 (P3-2) ─────────────
def _known_issues_baseline(program: str) -> dict | None:
    """G5b 离线 diff 基线 = program 最新面板快照 meta (id/program/source/created_at); 无快照 → None."""
    p = (program or "").strip()
    if not p:
        return None
    with _db() as conn:
        row = conn.execute(
            "SELECT id, program, source, created_at FROM known_issues_snapshots "
            "WHERE program = ? ORDER BY id DESC LIMIT 1",
            (p,),
        ).fetchone()
    return dict(row) if row is not None else None


@mcp.tool()
def bounty_known_issues_snapshot(
    action: str = "list", program: str = "", source: str = "", content: str = ""
) -> str:
    """G5b Known issues 面板快照台账 — engagement_known_issues.json 的离线 diff 基线 (P3-2)。

    Bugcrowd Known issues 面板藏在登录车道后、无匿名 API, 核对成本高 — 提交前把面板 JSON
    逐行全展开后存快照 (save), 之后 bounty_report_gate 输出 known_issues_baseline (最新快照
    meta) 作离线 diff 基线: 复审时 get 取全文 diff 新面板 vs 基线, 新增 known issue = 潜在
    撞车, 写进 G5 证据 (SKILL §17.4b)。
    action: save = 存快照 (program+content 必填, source 记抓取途径如
    'bsk:engagement_known_issues.json'); get = 取最新快照 (含 content 全文);
    list = 列快照 meta (ORDER BY id DESC LIMIT 20)。
    返回 {ok, action, snapshot|entries}。
    """
    if action not in ("save", "get", "list"):
        return _err(f"unknown action {action!r} (save|get|list)")
    program = program.strip()
    if action in ("save", "get") and not program:
        return _err("program is empty")
    if action == "save":
        if not content.strip():
            return _err("content is empty")
        with _db() as conn:
            cur = conn.execute(
                "INSERT INTO known_issues_snapshots (program, source, content, created_at) "
                "VALUES (?,?,?,?)",
                (program, source.strip(), content, _now()),
            )
            row = conn.execute(
                "SELECT id, program, source, LENGTH(content) AS content_len, created_at "
                "FROM known_issues_snapshots WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        return _ok(action=action, snapshot=dict(row))
    with _db() as conn:
        if action == "get":
            row = conn.execute(
                "SELECT id, program, source, content, created_at "
                "FROM known_issues_snapshots WHERE program = ? ORDER BY id DESC LIMIT 1",
                (program,),
            ).fetchone()
            return _ok(action=action, snapshot=dict(row) if row is not None else None)
        if program:
            cur = conn.execute(
                "SELECT id, program, source, LENGTH(content) AS content_len, created_at "
                "FROM known_issues_snapshots WHERE program = ? ORDER BY id DESC LIMIT 20",
                (program,),
            )
        else:
            cur = conn.execute(
                "SELECT id, program, source, LENGTH(content) AS content_len, created_at "
                "FROM known_issues_snapshots ORDER BY id DESC LIMIT 20"
            )
        entries = [dict(r) for r in cur]
    return _ok(action=action, entries=entries)


@mcp.tool()
def bounty_reportability(finding_id: int, current_snapshot: str = "") -> str:
    """FuzzingBrain 式 reportability 门：ready / needs_review / held / resolved + blocked_by。

    只有 evidence + 三视角 verified + 权威复现级别（full_service/domain_live）+
    dedupe clear + 可见内容 + 非已知上游问题 才 ready；上游已知问题 → held。"""
    with _db() as conn:
        _, _, ws = _finding_context(conn, finding_id)
        res = _enh.reportability(
            conn,
            finding_id,
            current_snapshot=current_snapshot,
            repo_root=str(ws) if ws else None,
        )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_score_finding(
    finding_id: int,
    impact: int,
    likelihood: int,
    stale_evidence: bool = False,
    note: str = "",
) -> str:
    """Mantis 风险校准：Impact(1-5)+Likelihood(1-5)，likelihood=1 时 impact 降为 1；
    stale_evidence 时分数不得高于上次（只降不升）。"""
    with _db() as conn:
        res = _enh.score_finding(
            conn,
            finding_id,
            impact=impact,
            likelihood=likelihood,
            stale_evidence=stale_evidence,
            note=note,
        )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_coverage(
    domain: str,
    action: str = "summary",
    coverage_id: str = "",
    status: str = "",
    agent_id: str = "",
    deferred_reason: str = "",
    fingerprints: str = "",
) -> str:
    """覆盖账本：action=summary|sync|update。sync 由 surface 计数生成；update 改单个
    单元状态（planned/in_progress/covered/candidate/blocked/deferred/not_applicable/out_of_scope）。"""
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    adir = _art_dir(row["domain"])
    action = (action or "summary").strip().lower()
    if action == "summary":
        res = _enh.coverage_summary(adir, row["domain"])
    elif action == "sync":
        text, _warnings, _source = _scope_text_for(row)
        surface = build_surface(adir, text, row["domain"])
        ledger = _enh.sync_surface_coverage(adir, row["domain"], surface)
        res = {"ok": True, "summary": cnt_summary(ledger)}
    elif action == "update":
        if not coverage_id or not status:
            return _err("update requires coverage_id and status")
        fps = [item.strip() for item in (fingerprints or "").split(",") if item.strip()]
        res = _enh.update_coverage(
            adir,
            row["domain"],
            coverage_id,
            status=status,
            agent_id=agent_id or None,
            result_fingerprints=fps,
            deferred_reason=deferred_reason,
        )
    else:
        return _err(f"unknown action {action!r} (summary|sync|update)")
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_inspection_verdict(
    domain: str,
    changed_files: str,
    verified_snapshot: str = "",
    current_snapshot: str = "",
) -> str:
    """持续巡检模式：未覆盖/快照过期的变更一律 REVIEW，不给 PASS；开放 HIGH/CRITICAL
    命中改动 → BLOCK。changed_files 为逗号/换行分隔路径。"""
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    changed = [p.strip() for p in re.split(r"[,\n]", changed_files or "") if p.strip()]
    with _db() as conn:
        findings = [
            dict(r)
            for r in conn.execute(
                "SELECT id, title, severity, status, evidence, notes FROM findings WHERE target_id = ?",
                (row["id"],),
            )
        ]
    open_findings = []
    for item in findings:
        entry = dict(item)
        entry["file_path"] = item.get("evidence") or ""
        open_findings.append(entry)
    res = _enh.inspection_verdict(
        changed,
        open_findings=open_findings,
        verified_snapshot=verified_snapshot,
        current_snapshot=current_snapshot,
    )
    return _ok(**res)


@mcp.tool()
def bounty_import_findings(
    payload: str,
    source: str = "external",
    triage: bool = True,
    min_confidence: int = 80,
) -> str:
    """导入外部扫描器 findings（JSON 字符串）：清洗不可见字符/边界标记，按 intent 层
    剥离 verdict 字段，校验可见标题与 severity；默认再走 deepcode_security.bounty_triage
    （硬排除 / confidence 门槛 / 签名去重），triage=False 可跳过。"""
    try:
        data = json.loads(payload)
    except ValueError as exc:
        return _err(f"invalid JSON payload: {exc}")
    res = _enh.import_external_findings(data, source=source)
    if triage and isinstance(res.get("accepted"), list):
        from deepcode_security.bounty_triage import triage_findings

        triaged = triage_findings(res["accepted"], min_confidence=min_confidence)
        res["raw_count"] = len(res["accepted"])
        res["accepted"] = triaged.kept
        res["filtered"] = triaged.excluded
        res["duplicates"] = triaged.duplicates
        res["triage"] = triaged.summary()
        res["count"] = len(res["accepted"])
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_import_sarif(
    document: str,
    triage: bool = True,
    min_confidence: int = 80,
) -> str:
    """导入 SARIF 2.1 文档（JSON 字符串）为外部 findings 列表（未落库）；默认再走
    deepcode_security.bounty_triage（硬排除 / confidence 门槛 / 签名去重），triage=False 可跳过。"""
    res = _enh.import_sarif(document)
    if triage and res.get("ok") and isinstance(res.get("findings"), list):
        from deepcode_security.bounty_triage import triage_findings

        triaged = triage_findings(res["findings"], min_confidence=min_confidence)
        res["raw_count"] = len(res["findings"])
        res["findings"] = triaged.kept
        res["filtered"] = triaged.excluded
        res["duplicates"] = triaged.duplicates
        res["triage"] = triaged.summary()
        res["count"] = len(res["findings"])
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_export_sarif(domain: str) -> str:
    """把 ledger 中该目标的 findings 导出为 SARIF 2.1 JSON 字符串。"""
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    with _db() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, title, severity, status, evidence AS message, "
                "vuln_type FROM findings WHERE target_id = ?",
                (row["id"],),
            )
        ]
    return _ok(domain=row["domain"], sarif=_enh.export_sarif(rows), count=len(rows))


@mcp.tool()
def bounty_budget(
    target: str,
    role: str,
    tokens: int = 0,
    turns: int = 0,
    seconds: float = 0.0,
    progress: bool = True,
    max_budget: float = 0.0,
    mcp_servers: str = "",
) -> str:
    """per-role 预算扣减与 plateau 让位建议（连续 3 轮无进展 -> yield_recommended）。

    同时给出 cost_model（seed/observed 自校准）与可选 key_policy
    （max_budget + mcp_servers 白名单，给该目标/角色发受限 LLM key）。"""
    with _db() as conn:
        res = _enh.budget_charge(
            conn,
            target,
            role,
            tokens=tokens,
            turns=turns,
            seconds=seconds,
            progress=progress,
            max_budget=max_budget,
            mcp_servers=mcp_servers,
        )
    return json.dumps(res, ensure_ascii=False)


# ─────────────────── 2026-12-17: 证据层/独立验证/生命周期/审计排序接线 ───────────────────


def _tri(value: str) -> bool | None:
    """三态布尔：'' (或 None 字面量) → None；true/1/pass → True；false/0/fail → False。"""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in ("1", "true", "yes", "y", "pass", "ok"):
        return True
    if text in ("0", "false", "no", "n", "fail"):
        return False
    return None


def _parse_json_arg(raw: str, what: str) -> tuple[object | None, str | None]:
    try:
        return json.loads(raw), None
    except ValueError as exc:
        return None, f"invalid JSON for {what}: {exc}"


@mcp.tool()
def bounty_poc_gate(
    finding_id: int,
    workspace: str = "",
    timeout: int = 120,
    skip_exploit: bool = False,
    apply: bool = False,
) -> str:
    """可执行 PoC 门（deepcode_security.bounty_evidence.poc_gate）：在 workspace/.exploit/exploit.sh 跑
    复现脚本；apply=True 且过门 → verification_level 升到 Tier 3 service 并记一条 POC
    occurrence。workspace 为空时取该 finding 对应目标的 repo_ref 本地目录，否则
    artifacts/<domain>/。"""
    with _db() as conn:
        ws = workspace.strip()
        if not ws:
            _, _, ctx_ws = _finding_context(conn, finding_id)
            ws = str(ctx_ws) if ctx_ws else ""
        res = _enh.poc_gate_finding(
            conn,
            finding_id,
            ws or None,
            timeout=timeout,
            skip_exploit=skip_exploit,
            apply=apply,
        )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_verifier_input(finding_id: int, use_threat_model: bool = True) -> str:
    """构造独立验证器输入（prepare_verifier_input：剥离发现者散文，带威胁模型
    validation 条件、ORG_CONTEXT.md 偏好/约束切片与同目标已确认发现作为
    prior_confirmed 防重复）。"""
    with _db() as conn:
        model = None
        org_ctx = None
        if use_threat_model:
            _, adir, ws = _finding_context(conn, finding_id)
            model = _enh.load_threat_model_file(ws) or _enh.load_threat_model_file(adir)
            org_ctx = _enh.load_org_context_file(ws) or _enh.load_org_context_file(adir)
        res = _enh.verifier_input(
            conn, finding_id, threat_model=model, org_context=org_ctx
        )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_verifier_verdict(finding_id: int, payload: str) -> str:
    """应用独立验证器结论（JSON 字符串，如 {"decision":"confirmed|rejected|needs_info",
    "reason":"…"}）：写 verifications(lens=independent) + findings.status + occurrence。"""
    with _db() as conn:
        data, err = _parse_json_arg(payload, "payload")
        if err:
            return _err(err)
        res = _enh.apply_verifier_verdict(
            conn, finding_id, data if isinstance(data, dict) else None
        )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_tiered_verify(
    finding_id: int,
    structural_reachable: str = "",
    micro: str = "",
    subsystem: str = "",
    service: str = "",
    note: str = "",
    output: str = "",
    expected_nonce: str = "",
    returncode: int = -1,
    witness_json: str = "",
) -> str:
    """分层复现（Tier 0 structural / 1 micro / 2 subsystem / 3 service）。各参数三态字符串：
    '' 未测、'true'/'pass' 通过、'false'/'fail' 失败。只有 Tier 3 通过才能 VERIFIED。
    output 给定时先做证据分类：harness/env 失败或输出截断不算 Tier 3 失败（保持
    NEEDS_VALIDATION + retry_recommended），避免把环境问题误判成 exploit_failed。"""
    evidence = classify_verify_evidence(
        output,
        note,
        expected_nonce=expected_nonce,
        returncode=returncode if returncode >= 0 else None,
    )
    service_value = _tri(service)
    infra_failure = bool(evidence["retry_recommended"] and service_value is False)
    with _db() as conn:
        res = _enh.tiered_verify(
            conn,
            finding_id,
            structural_reachable=_tri(structural_reachable),
            micro=_tri(micro),
            subsystem=_tri(subsystem),
            service=None if infra_failure else service_value,
            note=note,
        )
        if infra_failure:
            conn.execute(
                "UPDATE findings SET evidence_class = ? WHERE id = ?",
                (evidence["class"], finding_id),
            )
            conn.commit()
            refreshed = conn.execute(
                "SELECT status FROM findings WHERE id = ?", (finding_id,)
            ).fetchone()
            res["status"] = refreshed["status"] if refreshed else res.get("verdict", "")
            res["infrastructure_failure"] = True
            res["retry_recommended"] = True
            res["evidence_class"] = evidence["class"]
            res["evidence_reason"] = evidence["reason"]
        witness_ids: list[str] = []
        for item in parse_witness_payload(witness_json):
            recorded = witness_record(
                conn, finding_id, item["kind"], item["content"], created_at=_now()
            )
            if recorded.get("ok"):
                witness_ids.append(recorded["witness_id"])
        if witness_ids:
            res["witness_ids"] = witness_ids
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_patch_gate(
    finding_id: int,
    baseline_reproduced: bool,
    patched_reproduced: bool,
    tests_passed: bool,
    build_passed: bool = True,
    source_unchanged_outside_patch: bool = True,
) -> str:
    """修复验证三门（patch_gate）：baseline 仍复现 + patch 后不复现 + 测试通过（+ build 通过
    + 补丁外源码未变）。结果落 findings.patch_status。"""
    with _db() as conn:
        res = _enh.patch_gate_finding(
            conn,
            finding_id,
            baseline_reproduced=baseline_reproduced,
            patched_reproduced=patched_reproduced,
            tests_passed=tests_passed,
            build_passed=build_passed,
            source_unchanged_outside_patch=source_unchanged_outside_patch,
        )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def bounty_apply_claim(
    finding_id: int, claim: str, trust_tier: str = "", source_path: str = ""
) -> str:
    """按证据层级 apply 一条 claim（JSON 字符串）：非 code 层（intent/docs/…）剥离 verdict
    字段并降权；trust_tier 空时按 source_path 推断；结果落 claim_tiers/trust_tier。"""
    with _db() as conn:
        data, err = _parse_json_arg(claim, "claim")
        if err:
            return _err(err)
        res = _enh.apply_claim_to_finding(
            conn,
            finding_id,
            data if isinstance(data, dict) else {},
            trust_tier=trust_tier,
            source_path=source_path,
        )
    return json.dumps(res, ensure_ascii=False)


def _meta_set(key: str, value: object) -> None:
    with _db() as conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )
        conn.commit()


def _meta_get(key: str) -> object | None:
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        return json.loads(row["value"])
    except (TypeError, ValueError):
        return row["value"]


@mcp.tool()
def bounty_outcome_sync(
    dry_run: bool = True, report_id: str = "", timeout: int = 60
) -> str:
    """H1 结局回写工具（bounty/tools/h1_outcome_sync.py --json 接线）。

    默认 dry_run=True 只读预览；确认后 dry_run=False 把 H1 的
    triaged/resolved/duplicate/informative/not-applicable 回写台账。report_id 可选限定
    单个报告。结果落 meta.outcome_sync_last（时间/rc/参数）。
    """
    budget = max(5, min(int(timeout), 300))
    args = ["--json"]
    if dry_run:
        args.append("--dry-run")
    rid = str(report_id or "").strip()
    if rid:
        if not rid.isdigit():
            return _err(f"report_id must be numeric, got {report_id!r}")
        args += ["--report-id", rid]
    rc, out, err = _run_script("tools/h1_outcome_sync.py", args, timeout=budget)
    last = {
        "at": _now(),
        "rc": rc,
        "dry_run": dry_run,
        "report_id": rid,
    }
    try:
        parsed: object = json.loads(out) if out.strip() else None
    except ValueError:
        parsed = None
    last["ok"] = rc == 0
    try:
        _meta_set("outcome_sync_last", last)
    except sqlite3.Error:
        pass
    payload = {
        "rc": rc,
        "exit_code": rc,
        "dry_run": dry_run,
        "report_id": rid,
        "result": parsed if parsed is not None else out.strip()[:4000],
        "stderr": err.strip()[:1000],
        "last_run": last,
    }
    if rc != 0:
        return _err(
            f"h1_outcome_sync failed (rc={rc}): {(err or out).strip()[:300]}",
            **payload,
        )
    return _ok(**payload)


@mcp.tool()
def bounty_pending_watch(timeout: int = 60, report_ids: str = "") -> str:
    """轮询待跟进 H1 报告的 triage/resolved 状态（bounty/tools/h1_watch_pending.py 接线）。

    默认轮询台账 submissions 中仍为 reported 的报告；report_ids 可传逗号/空格分隔的
    报告 ID 显式指定。返回脚本输出原文 + ready 标志（出现 READY: 行 = 至少一份报告已
    triaged/resolved）；结果落 meta.pending_watch_last。timeout 受 MCP 工具超时上限约束。
    """
    budget = max(5, min(int(timeout), 300))
    args: list[str] = []
    for rid in str(report_ids or "").replace(",", " ").split():
        if not rid.isdigit():
            return _err(f"report id must be numeric, got {rid!r}")
        args += ["--report-id", rid]
    rc, out, err = _run_script("tools/h1_watch_pending.py", args, timeout=budget)
    ready = "READY:" in (out or "")
    last = {"at": _now(), "rc": rc, "ready": ready, "ok": rc == 0}
    try:
        _meta_set("pending_watch_last", last)
    except sqlite3.Error:
        pass
    payload = {
        "rc": rc,
        "exit_code": rc,
        "ready": ready,
        "output": (out or "").strip()[:4000],
        "stderr": (err or "").strip()[:1000],
        "last_run": last,
    }
    if rc != 0:
        return _err(
            f"h1_watch_pending failed (rc={rc}): {(err or out).strip()[:300]}",
            **payload,
        )
    return _ok(**payload)


# Auxiliary tools (validation / threat model / ranking / witness / fan-out)
# Tool-surface control (P2-12): BOUNTY_DISABLE_TOOL_GROUPS=aux,r3,r4,r5,r6,r7 skips
# registering low-frequency groups on demand (default: all groups enabled). All MCP
# tools are deferred by DEEPCODE regardless (core/mcp/tools.py McpToolAdapter.deferred).
_TOOL_GROUPS = ("aux", "r4", "r3", "r5", "r6", "r7")
_DISABLED_TOOL_GROUPS = {
    item.strip().lower()
    for item in __import__("os")
    .environ.get("BOUNTY_DISABLE_TOOL_GROUPS", "")
    .split(",")
    if item.strip()
}
ENABLED_TOOL_GROUPS = tuple(g for g in _TOOL_GROUPS if g not in _DISABLED_TOOL_GROUPS)

if "aux" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_aux_tools import (
        register as _register_aux_tools,
    )

    _register_aux_tools(mcp, globals())
    from deepcode_security.mcp_servers.bounty_aux_tools import (
        _FUNCTIONS as _AUX_FUNCTIONS,
    )
    import deepcode_security.mcp_servers.bounty_aux_tools as _bounty_aux_mod

    for _name in _AUX_FUNCTIONS:
        globals()[_name] = getattr(_bounty_aux_mod, _name)

# R3 capabilities (harness surface / challenge corpus / dspy signatures /
# invariant mining / code model / libCRS checks) live in their own module so
# this file does not grow further.
if "r3" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_r3_tools import (
        register as _register_r3_tools,
    )

    _register_r3_tools(mcp)

if "r4" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_r4_tools import (
        register as _register_r4_tools,
    )

    _register_r4_tools(mcp)

if "r5" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_r5_tools import (
        register as _register_r5_tools,
    )

    _register_r5_tools(mcp)

if "r6" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_r6_tools import (
        register as _register_r6_tools,
    )

    _register_r6_tools(mcp)

if "r7" in ENABLED_TOOL_GROUPS:
    from deepcode_security.mcp_servers.bounty_r7_tools import (
        register as _register_r7_tools,
    )

    _register_r7_tools(mcp)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
