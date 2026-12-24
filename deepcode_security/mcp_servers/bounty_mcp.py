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


# ─────────────────────────── target_ledger 工具面 ───────────────────────────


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


# ─────────────────────────── 2026-11-04: 提交记录一次性落账 (P1-2) ───────────────────────────


# ─────────────────────────── recon_pipeline 工具面 ───────────────────────────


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


_RUN_LOCK = threading.RLock()


# ─────────────── 2026-12-06: 攻击面 / 假设 / 查重 / 对抗验证 / 复盘 ───────────────

HYPOTHESIS_CATEGORIES = ("web", "api", "js", "content", "ports", "repo")
_JOURNAL = Path(
    __import__("os").environ.get(
        "BOUNTY_JOURNAL",
        str(_ROOT / ".deepcode" / "skills" / "field-journal" / "precedent-pentest.md"),
    )
)


# ─────────────────────────── bounty-gym 本地靶场 ───────────────────────────

_GYM: dict = {"proc": None, "port": 0, "log": None}


# ─────────────────────────── takeover_recon（被动子域接管） ───────────────────────────

# 引擎层 (CT 枚举/DNS 分类/HTTP 探测/worker) 2026-11-04 拆分到同目录 bounty_takeover.py
# (文件大小纪律); _TAKEOVER_RUNNING 注册表在该模块, 工具面只保留包装与轮询。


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


# ───────────── 2026-11-04: H1 Signal trial 配额台账 (P1-1) ─────────────
TRIAL_MAX = (
    3  # H1 Signal trial 上限; keep in sync: target_score.py gates 文案 "trial=N/3"
)


# ───────────── 2026-11-04: G5b Known issues 面板快照 (P3-2) ─────────────


# ─────────────────── 2026-12-17: 证据层/独立验证/生命周期/审计排序接线 ───────────────────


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


from deepcode_security.mcp_servers.bounty_report_tools import (
    _FUNCTIONS as _BOUNTY_REPORT_TOOLS_FUNCTIONS,
    register as _register_bounty_report_tools,
)
import deepcode_security.mcp_servers.bounty_report_tools as _bounty_report_tools_module

_register_bounty_report_tools(mcp, globals())
for _name in _BOUNTY_REPORT_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_report_tools_module, _name)


from deepcode_security.mcp_servers.bounty_audit_tools import (
    _FUNCTIONS as _BOUNTY_AUDIT_TOOLS_FUNCTIONS,
    register as _register_bounty_audit_tools,
)
import deepcode_security.mcp_servers.bounty_audit_tools as _bounty_audit_tools_module

_register_bounty_audit_tools(mcp, globals())
for _name in _BOUNTY_AUDIT_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_audit_tools_module, _name)


from deepcode_security.mcp_servers.bounty_gate_tools import (
    _FUNCTIONS as _BOUNTY_GATE_TOOLS_FUNCTIONS,
    register as _register_bounty_gate_tools,
)
import deepcode_security.mcp_servers.bounty_gate_tools as _bounty_gate_tools_module

_register_bounty_gate_tools(mcp, globals())
for _name in _BOUNTY_GATE_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_gate_tools_module, _name)

from deepcode_security.mcp_servers.bounty_recon_tools import (
    _FUNCTIONS as _BOUNTY_RECON_TOOLS_FUNCTIONS,
    register as _register_bounty_recon_tools,
)
import deepcode_security.mcp_servers.bounty_recon_tools as _bounty_recon_tools_module

_register_bounty_recon_tools(mcp, globals())
for _name in _BOUNTY_RECON_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_recon_tools_module, _name)


from deepcode_security.mcp_servers.bounty_ledger_tools import (
    _FUNCTIONS as _BOUNTY_LEDGER_TOOLS_FUNCTIONS,
    register as _register_bounty_ledger_tools,
)
import deepcode_security.mcp_servers.bounty_ledger_tools as _bounty_ledger_tools_module

_register_bounty_ledger_tools(mcp, globals())
for _name in _BOUNTY_LEDGER_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_ledger_tools_module, _name)


from deepcode_security.mcp_servers.bounty_surface_tools import (
    _FUNCTIONS as _BOUNTY_SURFACE_TOOLS_FUNCTIONS,
    register as _register_bounty_surface_tools,
)
import deepcode_security.mcp_servers.bounty_surface_tools as _bounty_surface_tools_module

_register_bounty_surface_tools(mcp, globals())
for _name in _BOUNTY_SURFACE_TOOLS_FUNCTIONS:
    globals()[_name] = getattr(_bounty_surface_tools_module, _name)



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
