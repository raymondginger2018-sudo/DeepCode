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
       subfinder(子域) → httpx(存活) → naabu(端口) / katana(JS爬取) / nuclei(模板扫描)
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
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from bounty_gates import report_gate_core, scope_audit_core, target_score_core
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
    "httpx": [BIN / "httpx.exe"],
    "naabu": [BIN / "naabu.exe"],
    "katana": [BIN / "katana.exe"],
    "nuclei": [BIN / "nuclei.exe"],
}
_STAGES = ("subfinder", "httpx", "naabu", "katana", "nuclei")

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
    exe = shutil.which(stage)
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
    "httpx": "live.txt",
    "naabu": "ports.txt",
    "katana": "urls.txt",
    "nuclei": "nuclei.txt",
}


def _summarize(
    stage: str, adir: Path, status: str, elapsed_s: float, log_tail: str, tool: Path
) -> dict:
    """读产物 → 结构化摘要（行数/样例/360 复查）。katana 的产物就是 log 本身。"""
    art_path = adir / _ARTIFACTS[stage]
    log_path = adir / f"{stage}.log"
    if stage == "katana" and not art_path.exists() and log_path.exists():
        # stdout-only：log 即产物（copy 而非 move，log 保留作证据）
        art_path.write_text(
            log_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8"
        )
    lines: list[str] = []
    if art_path.exists():
        raw = art_path.read_text(encoding="utf-8", errors="replace")
        lines = _read_lines(art_path) or [ln for ln in raw.splitlines() if ln.strip()]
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
    if status == "ok" and summary["count"] == 0 and stage in ("httpx", "naabu"):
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
    with _db() as conn:
        conn.execute(
            "UPDATE runs SET status=?, summary=?, finished_at=? WHERE id=?",
            (status, json.dumps(summary, ensure_ascii=False), _now(), run_id),
        )
    _RUNNING.pop(run_id, None)
    return summary


@mcp.tool()
def bounty_recon_run(
    domain: str, stage: str = "subfinder", timeout_s: int = STAGE_TIMEOUT
) -> str:
    """启动一个侦察阶段（异步：立即返回 run_id，用 bounty_recon_status 轮询结果）。

    stage 依赖链：
      subfinder → subs.txt；httpx(读 subs.txt) → live.txt；
      naabu(裸域名) → ports.txt；katana(读 live.txt) → urls.txt；
      nuclei(读 live.txt) → nuclei.txt（仅 high/critical，低速）。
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

    if stage == "subfinder":
        argv = ["-d", d, "-silent", "-nc", "-o", str(adir / "subs.txt")]
    elif stage == "httpx":
        subs = adir / "subs.txt"
        if (
            not subs.exists()
            or not subs.read_text(encoding="utf-8", errors="replace").strip()
        ):
            return _err("subs.txt empty/missing — run stage=subfinder first")
        argv = [
            "-l",
            str(subs),
            "-silent",
            "-status-code",
            "-nc",
            "-retries",
            "2",
            "-o",
            str(adir / "live.txt"),
        ]
    elif stage == "naabu":
        argv = ["-host", d, "-silent", "-nc", "-o", str(adir / "ports.txt")]
    elif stage == "katana":
        if not _read_lines(adir / "live.txt"):
            return _err("live.txt empty/missing — run stage=httpx first")
        argv = ["-d", "2", "-silent", "-nc", "-timeout", "10"]
    else:  # nuclei
        live = _read_lines(adir / "live.txt")
        if not live:
            return _err("live.txt empty/missing — run stage=httpx first")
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
        return _err(str(exc))
    if not tool.exists():  # 360 AV 可能在 which 之后删 exe — fail-fast 不开线程
        return _err(
            f"tool '{stage}' vanished at {tool} (360 AV?) — see .deepcode/skills/tool-index.md"
        )

    input_text = (
        "\n".join(_read_lines(adir / "live.txt")) + "\n" if stage == "katana" else ""
    )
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
            [str(tool), *argv],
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
    }
    return _ok(
        run_id=run_id,
        stage=stage,
        status="running",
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
