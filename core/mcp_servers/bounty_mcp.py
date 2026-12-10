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

from bounty_gates import report_gate_core, scope_audit_core, target_score_core
from bounty_plus import (
    RETRO_OUTCOMES,
    VERIFY_LENSES,
    build_surface,
    dedupe_search,
    filter_artifact,
    filter_lines,
    finding_gate,
    latest_verifications,
    load_program_scope_text,
    refresh_finding_status,
    render_retro_md,
    render_surface_md,
    score_findings,
)
from bounty_takeover import _TAKEOVER_RUNNING, takeover_worker
from mcp.server.fastmcp import FastMCP

# Windows 控制台默认 GBK，统一 UTF-8 输出，防中文/特殊字符崩溃
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

mcp = FastMCP("bounty-mcp")

ROOT = Path(__import__("os").environ.get("BOUNTY_ROOT", "C:/deepcode/bounty/mcp"))
DB_PATH = ROOT / "ledger.db"
BIN = Path(
    __import__("os").environ.get("BOUNTY_PENTEST_BIN", "C:/deepcode/tools/pentest/bin")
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
    conn.commit()


def _db() -> sqlite3.Connection:
    ROOT.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    _migrate(conn)
    return conn


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ok(**kw) -> str:
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _err(message: str, **kw) -> str:
    return json.dumps({"ok": False, "error": message, **kw}, ensure_ascii=False)


def _clean_domain(raw: str) -> str:
    """边缘规整：只收裸域名/IPv4，拒绝 scheme/路径/凭据（§6 动态边界）。"""
    d = (raw or "").strip().lower()
    d = re.sub(r"^[a-z][a-z0-9+.-]*://", "", d)  # 去 scheme
    d = d.split("/")[0].split("@")[-1]  # 去路径与凭据
    d = d.split(":")[0]  # 去端口
    if not d or not re.fullmatch(r"[a-z0-9.-]+", d) or ".." in d:
        raise ValueError(f"invalid domain: {raw!r} (expect bare domain or IPv4)")
    return d


def _slug(domain: str) -> str:
    return re.sub(r"[^a-z0-9.-]+", "_", domain)


def _looks_like_repo(s: str) -> bool:
    """启发式：含 scheme / git@ / 多于一个斜杠 => repo 候选（域名不含斜杠）。"""
    s = (s or "").strip()
    return bool(
        re.match(r"^(https?|git|ssh)://", s) or s.startswith("git@") or "/" in s
    )


def _clean_repo(raw: str) -> str:
    """边缘规整 OSS 代码库标识为 host/org/repo（保留 org/repo 大小写，host 小写）。

    接受 https://github.com/org/repo(.git) / git@github.com:org/repo.git / host/org/repo。
    存为台账 domain 列的自然键（repo 与域名不冲突，因 repo 含斜杠）。
    """
    s = (raw or "").strip()
    if not s:
        raise ValueError("empty repo")
    m = re.match(r"^git@([^:]+):(.+?)(\.git)?$", s)
    if m:
        host, path = m.group(1), m.group(2)
    else:
        s2 = re.sub(r"^(https?|git|ssh)://", "", s)
        s2 = re.sub(r"\.git$", "", s2).strip("/")
        if "/" not in s2:
            raise ValueError(
                f"invalid repo {raw!r} (expect host/org/repo or a git URL)"
            )
        host, path = s2.split("/", 1)
    host, path = host.strip().lower(), path.strip().strip("/")
    if not host or not path or not re.fullmatch(r"[a-z0-9.-]+", host):
        raise ValueError(f"invalid repo {raw!r} (bad host)")
    if not re.fullmatch(r"[A-Za-z0-9._\-]+(/[A-Za-z0-9._\-]+)*", path) or ".." in path:
        raise ValueError(f"invalid repo {raw!r} (bad org/repo path)")
    return f"{host}/{path}"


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
            "SELECT t.*, p.name AS program FROM targets t "
            "JOIN programs p ON p.id = t.program_id WHERE t.domain = ?",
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


# ─────────────────────────── target_ledger 工具面 ───────────────────────────


@mcp.tool()
def bounty_register_program(
    name: str, platform: str = "", url: str = "", rules: str = ""
) -> str:
    """登记一个漏洞赏金程序（HackerOne/Bugcrowd/SRC…）。name 幂等，重复调用返回已有记录。"""
    if not name.strip():
        return _err("program name is required")
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM programs WHERE name = ?", (name.strip(),)
        ).fetchone()
        if row:
            return _ok(program=dict(row), created=False)
        cur = conn.execute(
            "INSERT INTO programs (name, platform, url, rules, created_at) VALUES (?,?,?,?,?)",
            (name.strip(), platform, url, rules, _now()),
        )
        row = conn.execute(
            "SELECT * FROM programs WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _ok(program=dict(row), created=True)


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


@mcp.tool()
def bounty_record_finding(
    domain: str,
    title: str,
    severity: str = "medium",
    evidence: str = "",
    notes: str = "",
    status: str = "new",
) -> str:
    """记录一个发现（证据路径/原始响应放 evidence）。severity: critical/high/medium/low/info。"""
    if severity not in ("critical", "high", "medium", "low", "info"):
        return _err(f"invalid severity {severity!r}")
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    now = _now()
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO findings (target_id, title, severity, status, evidence, notes, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (row["id"], title, severity, status, evidence, notes, now, now),
        )
        return _ok(finding_id=cur.lastrowid, domain=row["domain"], status=status)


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
) -> str:
    """推进发现状态机（带转移校验 + finding_outcomes 回灌，G6 自家历史数据源）：new → verified →
    reported → triaged → resolved / duplicate / informative。非法转移被拒并列出合法集。可显式传
    outcome(na|dup|duplicate|informative|resolved|accepted) 补录结局词，须与 status 映射一致
    （na→informative、accepted→resolved、dup→duplicate）；落终态未给时补默认词。report_id 以
    `report-id: …` 约定并入 notes；同状态调用只并 notes（可显式 outcome 补录）。"""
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
        return _ok(
            finding_id=finding_id, old_status=old, status=status, outcome=word or None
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
            "AV (360) deleted the tool binary — add C:/deepcode/tools/pentest/bin "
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
    """收尾：汇总产物、写回 runs 表、注销进程。"""
    log_path: Path = meta["log"]
    log_tail = ""
    if log_path.exists():
        log_tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-500:]
    elapsed = time.monotonic() - meta["t0"]
    summary = _summarize(
        meta["stage"], meta["adir"], status, elapsed, log_tail, meta["tool"]
    )
    summary["run_id"] = run_id
    if meta.get("scope_filter"):
        summary["scope_filter"] = meta["scope_filter"]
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
    _RUNNING.pop(run_id, None)
    return summary


def _scope_text_for(row: sqlite3.Row) -> tuple[str, list[str], str]:
    """取 scope 原文: 台账 scope_text 优先, 空则复用 bounty/scope_audit 的 h1 读取。"""
    text = (row["scope_text"] or "").strip()
    if text:
        return text, [], "ledger"
    text, warnings = load_program_scope_text(row["program"] or "")
    return text.strip(), warnings, "h1_scopes" if text.strip() else "missing"


def _scoped_input(
    row: sqlite3.Row, adir: Path, stage: str
) -> tuple[Path | None, dict, str | None]:
    """下游阶段的输入按 scope 过滤 → (可用输入路径, 元信息, 错误)。"""
    src_name, dst_name, url_mode = _STAGE_INPUTS[stage]
    src = adir / src_name
    if (
        not src.exists()
        or not src.read_text(encoding="utf-8", errors="replace").strip()
    ):
        return None, {}, f"{src_name} empty/missing — run prerequisite stage first"
    text, warnings, source = _scope_text_for(row)
    if not text:
        meta = {
            "status": "skipped",
            "reason": "no scope_text in ledger or h1 scopes — running on unfiltered input",
            "input": src_name,
            "source": source,
        }
        if warnings:
            meta["warnings"] = warnings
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


@mcp.tool()
def bounty_recon_run(
    domain: str, stage: str = "subfinder", timeout_s: int = STAGE_TIMEOUT
) -> str:
    """启动一个侦察阶段（异步：立即返回 run_id，用 bounty_recon_status 轮询结果）。

     stage 依赖链（2026-12-06 扩展）：
       subfinder → subs.txt；dnsx(读 subs) → dnsx.txt；httpx(读 subs) → live.txt；
       gau(裸域名, 历史 URL) → gau.txt；naabu(裸域名) → ports.txt；
       katana(读 live) → urls.txt；js(读 live, katana -jc -jsl -kf all) → js.txt；
       content(读 live, ffuf 低速率) → content.txt；nuclei(读 live) → nuclei.txt。
     自动 scope 过滤：dnsx/httpx/katana/js/content/nuclei 的输入先按台账 scope_text
    （或 program 的 h1 scopes）过滤，只有 IN 进入工具；OUT/UNKNOWN 丢弃并在摘要里记账。
     产物落盘 BOUNTY_ROOT/artifacts/<domain>/，记录写入台账 runs 表。
     只对台账中 in_scope+authorized 且已过 bounty_scope_audit（scope_audited_at 非空）的目标放行。
     timeout_s 生效范围 30..STAGE_TIMEOUT_CAP（默认 7200s），默认值 600s。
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

    scope_meta: dict = {}
    scoped: Path | None = None
    if stage in _STAGE_INPUTS:
        scoped, scope_meta, deny = _scoped_input(row, adir, stage)
        if deny:
            return _err(deny, scope_filter=scope_meta)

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

    try:
        tool = _find_tool(stage)
    except FileNotFoundError as exc:
        return _err(str(exc), scope_filter=scope_meta or None)
    if not tool.exists():  # 360 AV 可能在 which 之后删 exe — fail-fast 不开线程
        return _err(
            f"tool '{stage}' vanished at {tool} (360 AV?) — see .deepcode/skills/tool-index.md",
            scope_filter=scope_meta or None,
        )

    input_text = ""
    if stage in ("katana", "js"):
        urls = _read_lines(scoped)
        if not urls:
            return _err(f"{scoped.name} empty — no in-scope live URLs")
        input_text = "\n".join(urls) + "\n"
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

    _RUNNING[run_id] = {
        "proc": proc,
        "t0": time.monotonic(),
        "timeout": timeout_s,
        "tool": tool,
        "stage": stage,
        "adir": adir,
        "log": log_path,
        "scope_filter": scope_meta or None,
    }
    return _ok(
        run_id=run_id,
        stage=stage,
        status="running",
        scope_filter=scope_meta or None,
        hint="poll bounty_recon_status(run_id=...) until status != 'running'",
    )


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
            return _ok(run_id=run_id, finished=True, **stored)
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
            meta["proc"].kill()
            meta["proc"].wait()
            return _ok(**_finish_run(run_id, meta, "timeout"))
        return _ok(
            run_id=run_id,
            stage=meta["stage"],
            status="running",
            elapsed_s=round(elapsed, 1),
        )
    status = "ok" if rc == 0 else f"exit:{rc}"
    return _ok(**_finish_run(run_id, meta, status))


@mcp.tool()
def bounty_tool_health() -> str:
    """侦察工具链健康检查：存在性 + 可执行 + 是否刚被杀软删掉。跑 recon 前先调它。"""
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
_JOURNAL = Path("C:/deepcode/.deepcode/skills/field-journal/precedent-pentest.md")


@mcp.tool()
def bounty_surface_build(domain: str, write: bool = True) -> str:
    """汇总本地 artifacts 为结构化攻击面（surface.md + surface.json），不发起新请求。

    六类入口: web(live)/ports/historical(gau)/js/content/nuclei；另列带 query 参数的 URL。
    scope_text 可用时逐类过滤，计数只反映 IN 资产，过滤统计进 scope_filters。
    write=False 只返回内容不落盘。下一步用 bounty_hypothesis_add 最多写 3 条可证伪假设。
    """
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
    if write:
        md_path = adir / "surface.md"
        json_path = adir / "surface.json"
        md_path.write_text(md, encoding="utf-8")
        json_path.write_text(
            json.dumps(surface, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        payload["md_path"] = str(md_path)
        payload["json_path"] = str(json_path)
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
    finding_id: int, keywords: str = "", verdict: str = "review", note: str = ""
) -> str:
    """提交前查重闸门 — 查询 h1/bugcrowd 已披露库，人工裁决 clear/dup/review 落台账。

    首次 verdict=review 只返回候选（h1 + bugcrowd 命中）；确认不重复后调用
    verdict=clear（命中 >0 时必须给 note 说明差异），确认撞车用 verdict=dup。
    bounty_finding_gate 只认最新一条 verdict=clear。
    """
    verdict = (verdict or "review").strip().lower()
    if verdict not in ("review", "clear", "dup"):
        return _err("verdict must be review|clear|dup")
    with _db() as conn:
        finding = conn.execute(
            "SELECT * FROM findings WHERE id = ?", (finding_id,)
        ).fetchone()
        if finding is None:
            return _err(f"finding #{finding_id} not found")
        kw = (keywords or finding["title"] or "").strip()
        matches = dedupe_search(kw)
        if verdict == "clear" and matches["hits"] > 0 and not note.strip():
            return _err(
                "dedupe hits exist — clearing requires note explaining why this is distinct",
                hits=matches["hits"],
                h1=matches["h1"],
                bugcrowd=matches["bugcrowd"],
            )
        conn.execute(
            "INSERT INTO dedupe_checks (finding_id, keywords, result, verdict, note, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                finding_id,
                kw,
                json.dumps(matches, ensure_ascii=False),
                verdict,
                note.strip(),
                _now(),
            ),
        )
    return _ok(
        finding_id=finding_id,
        verdict=verdict,
        hits=matches["hits"],
        h1=matches["h1"],
        bugcrowd=matches["bugcrowd"],
        errors=matches["errors"],
        hint="hits>0 → 逐条对比 title/asset；确认不同再 verdict=clear 并写 note",
    )


@mcp.tool()
def bounty_verify_finding(
    finding_id: int, lens: str, verdict: str, note: str = ""
) -> str:
    """对抗验证三视角之一（repro / impact / dedupe），append-only，任一 fail → rejected。

    repro: 能否按证据原样复现（失败即 reject）；impact: 影响是否落 G2 信任边界且可被
    拒绝模板打回（NA 模拟）；dedupe: 与 bounty_dedupe_check 结论一致。
    三视角全部 pass 后 findings.status 自动置 verified；之后仍须过 bounty_finding_gate。
    """
    lens = (lens or "").strip().lower()
    verdict = (verdict or "").strip().lower()
    if lens not in VERIFY_LENSES:
        return _err(f"lens must be one of {VERIFY_LENSES}")
    if verdict not in ("pass", "fail"):
        return _err("verdict must be pass|fail")
    if verdict == "fail" and not note.strip():
        return _err("fail verdict requires note explaining the refutation")
    with _db() as conn:
        finding = conn.execute(
            "SELECT * FROM findings WHERE id = ?", (finding_id,)
        ).fetchone()
        if finding is None:
            return _err(f"finding #{finding_id} not found")
        conn.execute(
            "INSERT INTO verifications (finding_id, lens, verdict, note, created_at) "
            "VALUES (?,?,?,?,?)",
            (finding_id, lens, verdict, note.strip(), _now()),
        )
        status = refresh_finding_status(conn, finding_id)
        latest = latest_verifications(conn, finding_id)
    return _ok(
        finding_id=finding_id,
        lens=lens,
        verdict=verdict,
        status=status,
        latest=latest,
        remaining=[l for l in VERIFY_LENSES if l not in latest],
    )


@mcp.tool()
def bounty_finding_gate(finding_id: int) -> str:
    """提交前证据门（本地）：三视角 pass + dedupe clear + evidence 非空。

    与 bounty_report_gate（报告文本 G1-G6）互补：本门看台账证据链，报告门看文本质量。
    返回 {ok, gates, blocking, dedupe}；blocking 非空 = 不许提交。
    """
    with _db() as conn:
        res = finding_gate(conn, finding_id)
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
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO runs (target_id, stage, status, summary, artifact, started_at, finished_at) "
            "VALUES (?,?,?, '', '', ?, '')",
            (row["id"], "takeover_passive", "running", _now()),
        )
        scan_id = int(cur.lastrowid)
    t = threading.Thread(
        target=takeover_worker, args=(scan_id, d, adir, _db, _now), daemon=True
    )
    t.start()
    _TAKEOVER_RUNNING[scan_id] = {
        "t0": time.monotonic(),
        "timeout": timeout_s,
        "thread": t,
    }
    return _ok(
        scan_id=scan_id,
        stage="takeover_passive",
        status="running",
        hint="poll bounty_takeover_status(scan_id=...) until status != 'running'",
    )


@mcp.tool()
def bounty_takeover_status(scan_id: int) -> str:
    """轮询被动接管扫描状态；完成后返回分类计数 + 掉线候选 + 签名命中（hits）并已写回台账。"""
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
    if meta["thread"].is_alive():
        if time.monotonic() - meta["t0"] > meta["timeout"]:
            return _ok(
                scan_id=scan_id,
                status="timeout",
                hint="scan exceeded timeout_s; artifacts may be partial — poll again or rerun",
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
) -> str:
    """G1-G6 提交门禁 (report_check.py 接线) — 提交前 MUST 调用, 机器强制不靠自觉。

    G1 付费先例 / G2 信任边界红线 / G3 证据三件套 / G4 对抗性 NA 模拟 / G5 撞车先例 +
    G5b Known issues / G6 自家历史。任何 FAIL → ok=false + blocking (G5/G6 WARN 不拦);
    exit 0=PASS 1=FAIL 2=报告缺失。
    sim_ack=true 声明已完成 G4 (拿两份 NA 模板原文攻击报告, 改到写不出 NA 为止);
    known_issues_ack=true 声明已核对 Known issues 面板 (G5b, 未核=FAIL)。
    返回 {ok, exit_code, overall, blocking[], gates{}, artifact, known_issues_baseline};
    artifact = <report>.check.md 工件路径 (含 G1 证据 + G4 模拟提示词 + 五条铁律);
    known_issues_baseline = G5b 离线 diff 基线 (最新面板快照 meta, 无快照 null)。
    """
    return report_gate_core(
        report_path,
        program,
        attachments,
        sim_ack,
        known_issues_ack,
        run_script=_run_script,
        known_issues_baseline=_known_issues_baseline(program),
    )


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
    分数是排序信号不是判决 — 提交前仍过 bounty_report_gate G1-G6。
    返回 {ok, total, verdict, dimensions{paid,competition,own}, gates[]}。
    """
    return target_score_core(
        program, weakness, trial_left, run_script=_run_script, trial_left_fn=_trial_left
    )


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


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
