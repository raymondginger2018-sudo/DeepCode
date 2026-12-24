"""bounty_plus — 赏金增强引擎 (recon 扩展 / scope 过滤 / 攻击面 / 查重 / 对抗验证 / 复盘 / 靶场计分)。

2026-12-06 新增。bounty_mcp.py 只留 @mcp.tool() 薄包装, 引擎体集中在本模块
(同 bounty_gates/bounty_takeover 的拆分纪律; 本模块禁止 import bounty_mcp, 防循环导入)。

设计要点:
    * scope 过滤是**保守**的: OUT 与 UNKNOWN 都不放行, 只有 IN 进入下游阶段;
      已经过 scope_audit 的注册根域始终保留 (root_domain 参数)。
    * 通配符 `*.example.com` 命中子域; scope 文本出现 subdomain/wildcard 时,
      裸域资产按子树处理 (放宽是为了能跑子域流程, 仍不放行排除项)。
    * 查重读 h1/bugcrowd 两个已披露库 + 本地 h1_report_corpus (含 duplicate 原报告元数据,
      含未披露) 与 known_issues_snapshots/h1_program_meta; 结果写入台账, 人工裁决
      (clear/dup/review) 才放行。
    * 对抗验证三视角固定为 repro/impact/dedupe, 任一 fail 即 rejected。
    * 复盘可写 field-journal (append_journal=False 为默认, 避免脚本意外改技能库)。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]

from urllib.parse import parse_qsl, urlsplit

# ─────────────────────────── scope 过滤 ───────────────────────────

DEFAULT_SCRIPTS = Path(__file__).resolve().parents[2] / "bounty"
H1_DB = Path(
    os.environ.get(
        "H1_DISCLOSED_DB",
        str(_REPO_ROOT / "tools" / "h1-brain" / "disclosed_reports.db"),
    )
)
BC_DB = Path(
    os.environ.get(
        "BUGROWD_BRAIN_DB",
        str(_REPO_ROOT / "tools" / "bugcrowd-brain" / "bugcrowd_brain.db"),
    )
)


def ledger_db_path(ledger_db: str | Path | None = None) -> Path:
    """Resolve the bounty ledger path (explicit arg > BOUNTY_ROOT > repo default)."""
    if ledger_db:
        return Path(ledger_db)
    root = os.environ.get("BOUNTY_ROOT", str(DEFAULT_SCRIPTS / "mcp"))
    return Path(root) / "ledger.db"


_ASSET_TOKEN = re.compile(
    r"https?://[^\s|,;\"'<>()]+"
    r"|\*\.[a-z0-9-]+(?:\.[a-z0-9-]+)+"
    r"|\b\d{1,3}(?:\.\d{1,3}){3}\b"
    r"|\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\b",
    re.I,
)
_EXCL_LINE = re.compile(
    r"\b(?:excluded\s+from\s+scope|out\s+of\s+scope|not\s+including"
    r"|does\s+not\s+include|excluding|excluded|except(?:ing)?)\b"
    r"|\b(?:is|are|were)\s+not\s+eligible\b",
    re.I,
)
_SUBTREE_HINT = re.compile(r"subdomain|子域名|wildcard|\*\.", re.I)
_URL_HOST = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)
_URL_TOKEN_RE = re.compile(r"https?://[^\s\"']+", re.I)


def _host_of(token: str) -> str:
    """token → 小写主机/IP (去 scheme/路径/端口/通配前缀保留 * 标记)。"""
    t = (token or "").strip().lower()
    if not t:
        return ""
    if "*." in t:
        t = "*." + t.split("*.", 1)[1]
    if _URL_HOST.match(t):
        try:
            t = urlsplit(t).netloc
        except ValueError:
            return ""
    t = t.split("/")[0].split("@")[-1].split(":")[0].strip(".")
    return t


def parse_scope_hosts(text: str) -> dict:
    """scope 原文 → {allowed:set, excluded:set, subtree:bool, assets:int, exclusions:int}。

    只抽主机级 token; 排除行内出现的资产 token 一律列入 excluded (保守)。
    """
    allowed: set[str] = set()
    excluded: set[str] = set()
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        toks = [
            h for h in (_host_of(m.group(0)) for m in _ASSET_TOKEN.finditer(line)) if h
        ]
        if _EXCL_LINE.search(line):
            excluded.update(toks)
        else:
            allowed.update(toks)
    subtree = bool(_SUBTREE_HINT.search(text or ""))
    return {
        "allowed": allowed,
        "excluded": excluded,
        "subtree": subtree,
        "assets": len(allowed),
        "exclusions": len(excluded),
    }


def _host_matches(host: str, pattern: str, subtree: bool) -> bool:
    h = _host_of(host)
    p = (pattern or "").strip().lower().strip(".")
    if not h or not p:
        return False
    if p.startswith("*."):
        base = p[2:]
        return h == base or h.endswith("." + base)
    if h == p:
        return True
    return bool(subtree and p and h.endswith("." + p))


def classify_host(host: str, scope: dict, root_domain: str = "") -> tuple[str, str]:
    """→ (IN|OUT|UNKNOWN, reason)。root_domain 已过 scope_audit, 永远 IN。"""
    h = _host_of(host)
    root = _host_of(root_domain)
    if not h:
        return "UNKNOWN", "empty host"
    if root and h == root:
        return "IN", "registered root domain (scope-audited)"
    for p in scope.get("excluded", ()):
        if _host_matches(h, p, scope.get("subtree", False)):
            return "OUT", f"matches exclusion {p!r}"
    for p in scope.get("allowed", ()):
        if _host_matches(h, p, scope.get("subtree", False)):
            return "IN", f"matches scope asset {p!r}"
    return "UNKNOWN", "no scope match — not treated as in-scope"


def _lines_from_file(path: Path) -> list[str]:
    from deepcode_security.bounty_r2_wiring import safe_artifact_lines

    return safe_artifact_lines(path)


def filter_lines(
    lines: Iterable[str],
    scope_text: str,
    root_domain: str = "",
    url_mode: bool = True,
) -> dict:
    """按 scope 过滤产物行 → {kept[], dropped[], stats{...}}。"""
    scope = parse_scope_hosts(scope_text)
    kept: list[str] = []
    dropped: list[dict] = []
    for raw in lines:
        line = (raw or "").strip()
        if not line:
            continue
        host = ""
        if url_mode and _URL_HOST.match(line):
            try:
                host = urlsplit(line).hostname or ""
            except ValueError:
                host = ""
        else:
            host = _host_of(line.split()[0] if line.split() else line)
        verdict, reason = classify_host(host, scope, root_domain)
        if verdict == "IN":
            kept.append(line)
        else:
            dropped.append(
                {"line": line[:200], "host": host, "verdict": verdict, "reason": reason}
            )
    return {
        "kept": kept,
        "dropped": dropped,
        "stats": {
            "input": len(kept) + len(dropped),
            "kept": len(kept),
            "dropped": len(dropped),
            "unknown": sum(1 for d in dropped if d["verdict"] == "UNKNOWN"),
            "out": sum(1 for d in dropped if d["verdict"] == "OUT"),
            "scope_assets": scope["assets"],
            "scope_exclusions": scope["exclusions"],
            "subtree": scope["subtree"],
            "scope_text": bool((scope_text or "").strip()),
        },
    }


def filter_artifact(
    src: Path,
    dst: Path,
    scope_text: str,
    root_domain: str = "",
    url_mode: bool = True,
) -> dict:
    """过滤 src → 写 dst (仅 kept), 返回 stats + dropped 样例 (≤50)。"""
    result = filter_lines(_lines_from_file(src), scope_text, root_domain, url_mode)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(
        "\n".join(result["kept"]) + ("\n" if result["kept"] else ""), encoding="utf-8"
    )
    result["dropped"] = result["dropped"][:50]
    result["dst"] = str(dst)
    return result


def load_program_scope_text(
    program: str, scripts_dir: Path | None = None
) -> tuple[str, list[str]]:
    """复用 bounty/scope_audit.py 的 load_program_scopes (只读 h1_data.db)。

    返回 (scope_text, warnings); 模块不可用/无数据 → ("", warnings)。
    """
    if not program.strip():
        return "", []
    path = (scripts_dir or DEFAULT_SCRIPTS) / "scope_audit.py"
    if not path.is_file():
        return "", [f"scope_audit.py not found: {path}"]
    try:
        spec = importlib.util.spec_from_file_location("_bounty_scope_audit", path)
        if spec is None or spec.loader is None:
            return "", [f"cannot load {path}"]
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        text, warnings = mod.load_program_scopes(program.strip())
        return text or "", list(warnings or [])
    except Exception as exc:  # 文件损坏/import 失败都不该拖垮 recon
        return "", [f"load_program_scopes failed: {exc}"]


# ─────────────────────────── 攻击面汇总 ───────────────────────────

_SURFACE_ARTIFACTS = {
    "web": "live.txt",
    "ports": "ports.txt",
    "historical": "gau.txt",
    "js": "js.txt",
    "content": "content.txt",
    "nuclei": "nuclei.txt",
}


def _url_token(line: str) -> str:
    """httpx/nuclei 产物行 → 干净 URL ("https://h/x [200]" → "https://h/x")。"""
    m = _URL_TOKEN_RE.search(line)
    return m.group(0).rstrip('",') if m else line


def _content_urls(lines: Iterable[str]) -> list[str]:
    urls: list[str] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                u = obj.get("url") or obj.get("input") or ""
                if u:
                    urls.append(str(u))
        except (json.JSONDecodeError, ValueError):
            if s.startswith("http"):
                urls.append(s.split()[0])
    return urls


def build_surface(adir: Path, scope_text: str = "", root_domain: str = "") -> dict:
    """读取 artifacts 目录 → 六类攻击面 + 参数清单 (纯本地, 不发请求)。

    scope_text 非空时逐行过滤 (URL 模式), 计数只反映 IN 资产; 过滤明细进 scope_filters。
    """
    raw: dict[str, list[str]] = {}
    scope_filters: dict[str, dict] = {}
    for key, name in _SURFACE_ARTIFACTS.items():
        lines = _lines_from_file(adir / name)
        if key == "content":
            lines = _content_urls(lines)
        elif key in ("web", "historical", "js", "nuclei"):
            lines = [_url_token(ln) for ln in lines]
        if scope_text.strip():
            res = filter_lines(lines, scope_text, root_domain, url_mode=True)
            scope_filters[key] = res["stats"]
            lines = res["kept"]
        raw[key] = lines

    urls: list[str] = []
    for key in ("web", "historical", "js", "content"):
        for ln in raw[key]:
            if ln.startswith("http"):
                urls.append(ln)
    params: dict[str, list[str]] = {}
    for u in dict.fromkeys(urls):
        try:
            q = urlsplit(u).query
            for k, _v in parse_qsl(q, keep_blank_values=True):
                params.setdefault(k, [])
                if u not in params[k]:
                    params[k].append(u)
        except ValueError:
            continue

    surface = {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "counts": {
            "web": len(raw["web"]),
            "ports": len(raw["ports"]),
            "historical": len(raw["historical"]),
            "js": len(raw["js"]),
            "content": len(raw["content"]),
            "nuclei": len(raw["nuclei"]),
            "parameterized_urls": len(params),
        },
        "params": {
            k: len(v)
            for k, v in sorted(params.items(), key=lambda kv: -len(kv[1]))[:50]
        },
        "samples": {k: v[:10] for k, v in raw.items()},
        "params_samples": {k: v[:3] for k, v in list(params.items())[:30]},
        "scope_filters": scope_filters,
    }
    return surface


def render_surface_md(surface: dict, domain: str, repo_ref: str = "") -> str:
    c = surface["counts"]
    lines = [
        f"# Attack surface — {domain}",
        "",
        f"> 生成时间 {surface['generated_at']}；仅统计本地 arm，未发起新请求。",
        "",
        "## 0. 六类入口",
        "",
        "| 类别 | 数量 | 说明 |",
        "|---|---|---|",
        f"| Web 应用 | {c['web']} | live.txt |",
        f"| 端口/服务 | {c['ports']} | ports.txt |",
        f"| 历史 URL | {c['historical']} | gau.txt |",
        f"| JS 端点 | {c['js']} | js.txt（katana -jc -jsl） |",
        f"| 内容发现 | {c['content']} | content.txt（ffuf 低速率） |",
        f"| 模板命中 | {c['nuclei']} | nuclei.txt |",
    ]
    if repo_ref:
        lines += [
            "",
            "## 0b. 代码库",
            "",
            f"- `{repo_ref}`（源码审计目标，走 grep/静态分析而非 HTTP recon）",
        ]
    lines += ["", "## 1. 带参数入口（优先人工看）", ""]
    if surface["params"]:
        for k, n in surface["params"].items():
            lines.append(f"- `{k}` — {n} 个 URL")
    else:
        lines.append("- （未发现 query 参数；考虑 content/js 阶段后再汇总）")
    lines += ["", "## 2. 样例", ""]
    for key, vals in surface["samples"].items():
        if not vals:
            continue
        lines.append(f"### {key}")
        for v in vals:
            lines.append(f"- `{v}`")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ─────────────────────────── 查重 (h1 + bugcrowd) ───────────────────────────


def _fts_query(keywords: str) -> str:
    toks = [t for t in re.split(r"[^0-9A-Za-z一-鿿]+", keywords or "") if len(t) >= 3]
    toks = list(dict.fromkeys(toks))[:10]
    return " OR ".join(f'"{t}"' for t in toks)


def _db_meta(path: Path) -> dict:
    try:
        if path.is_file():
            st = path.stat()
            return {
                "exists": True,
                "path": str(path),
                "mtime": datetime.fromtimestamp(st.st_mtime, UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
    except OSError:
        pass
    return {"exists": False, "path": str(path), "mtime": ""}


def _prioritize_program(rows: list[dict], program: str, limit: int) -> list[dict]:
    """Same-program hits first, then global hits (cap at ``limit``)."""
    if not program.strip():
        return [dict(row) for row in rows[:limit]]
    annotated = []
    for row in rows:
        item = dict(row)
        item["same_program"] = any(
            programs_match(program, item.get(key))
            for key in ("program_handle", "program_name")
        )
        annotated.append(item)
    same = [row for row in annotated if row["same_program"]]
    rest = [row for row in annotated if not row["same_program"]]
    return (same + rest)[:limit]


# ─────────────────────────── 归一化查重 / 本地语料 ───────────────────────────

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{2,}")
_PATH_TOKEN_RE = re.compile(
    r"https?://[^\s\"'<>`)\]]+"
    r"|(?<![\w:])/(?:[A-Za-z0-9_.\-{}<>]+/?)+"
    r"|\b(?:[A-Za-z0-9_.\-]+/){2,}[A-Za-z0-9_.\-]+",
    re.I,
)
_QUERY_PARAM_RE = re.compile(r"[?&]([A-Za-z_][A-Za-z0-9_.\[\]-]{0,40})=")
_STOP_TOKENS = frozenset(
    """
    the and for with from that this into via using your their report reports
    vulnerability vulnerabilities endpoint endpoints request requests response
    http https www com org net json true false none null user users access
    allows allow caused causes issue issues found find shows show proof impact
    severity medium high low critical info information open source web site
    """.split()
)
_STOP_PATH_SEGMENTS = frozenset(
    """
    www com org net io co api v1 v2 v3 index html htm php asp aspx jsp json
    xml js css png jpg jpeg gif svg static assets
    """.split()
)
_VULN_CLASS_RES = (
    (
        "query_injection",
        re.compile(
            r"query[\s_-]*(?:injection|logic)|search[\s_-]*injection|sql\s*injection"
            r"|\bsqli\b|nosql|elasticsearch|json\s+string\s+interpolation"
            r"|improper\s+neutralization[^\n]*query|cwe-943|cwe-89",
            re.I,
        ),
    ),
    ("xss", re.compile(r"\bxss\b|cross[- ]site scripting|cwe-79", re.I)),
    ("ssrf", re.compile(r"\bssrf\b|server[- ]side request|cwe-918", re.I)),
    (
        "idor",
        re.compile(
            r"\bidor\b|insecure direct object|broken object level|\bbola\b", re.I
        ),
    ),
    (
        "auth_bypass",
        re.compile(
            r"auth(?:entication)?\s+bypass|authorization\s+bypass|access\s+control"
            r"|privilege\s+escalation|account\s+takeover",
            re.I,
        ),
    ),
    (
        "path_traversal",
        re.compile(r"path\s+traversal|directory\s+traversal|zip\s+slip|cwe-22", re.I),
    ),
    (
        "command_injection",
        re.compile(
            r"command\s+injection|os\s+command|\brce\b|remote\s+code\s+execution|cwe-78",
            re.I,
        ),
    ),
    ("csrf", re.compile(r"\bcsrf\b|cross[- ]site request forgery", re.I)),
    ("open_redirect", re.compile(r"open\s+redirect", re.I)),
    ("cors", re.compile(r"\bcors\b|cross[- ]origin", re.I)),
    ("ssti", re.compile(r"\bssti\b|template\s+injection", re.I)),
    ("xxe", re.compile(r"\bxxe\b|xml\s+external\s+entity", re.I)),
    ("deserialization", re.compile(r"deseriali[sz]", re.I)),
    ("race", re.compile(r"\btoctou\b|double[- ]spend|\brace\s+condition\b", re.I)),
    (
        "info_disclosure",
        re.compile(
            r"information\s+disclosure|info(?:rmation)?\s+leak|sensitive\s+data\s+exposure"
            r"|over[- ]broad[^\n]*disclosure|document\s+disclosure|data\s+exposure",
            re.I,
        ),
    ),
    ("dos", re.compile(r"denial[- ]of[- ]service|\bdos\b|resource\s+exhaustion", re.I)),
    (
        "header_injection",
        re.compile(
            r"header\s+injection|\bcrlf\b|forwarded-client-cert|header\s+spoofing", re.I
        ),
    ),
)


def _norm_program(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def programs_match(a: object, b: object) -> bool:
    """Normalized program comparison (no substring hits on 1-char handles like 'x')."""
    na, nb = _norm_program(a), _norm_program(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if min(len(na), len(nb)) < 4:
        return False
    return na.startswith(nb) or nb.startswith(na) or na in nb or nb in na


def normalize_signature(text: str) -> dict:
    """Extract endpoint paths / params / vuln classes / tokens for normalized matching."""
    raw = str(text or "")
    paths: list[str] = []
    segments: set[str] = set()
    for match in _PATH_TOKEN_RE.finditer(raw):
        token = match.group(0).strip(".,;:)]}'\"")
        if not token:
            continue
        if token.lower().startswith(("http://", "https://")):
            try:
                token = urlsplit(token).path
            except ValueError:
                continue
        if not token.startswith("/"):
            token = "/" + token
        parts = []
        for seg in token.split("/"):
            seg = seg.strip()
            if not seg:
                continue
            if seg.startswith(("<", "{")) and seg.endswith((">", "}")):
                parts.append("*")
                continue
            low = seg.lower()
            if re.fullmatch(r"\d+|[0-9a-f]{8,}|\{[^}]*\}", low):
                parts.append("*")
                continue
            parts.append(low)
            if (
                len(low) >= 3
                and low != "*"
                and low not in _STOP_PATH_SEGMENTS
                and not low.startswith("<")
            ):
                segments.add(low)
        if not parts:
            continue
        norm_path = "/" + "/".join(parts)
        if norm_path not in paths:
            paths.append(norm_path)
    params: list[str] = []
    for name in _QUERY_PARAM_RE.findall(raw):
        low = name.lower()
        if low not in params:
            params.append(low)
    classes: list[str] = []
    for name, pattern in _VULN_CLASS_RES:
        if pattern.search(raw) and name not in classes:
            classes.append(name)
    tokens: list[str] = []
    seen: set[str] = set()
    for tok in _TOKEN_RE.findall(raw.lower()):
        tok = tok.strip("_-")
        if len(tok) < 3 or tok in _STOP_TOKENS or tok in seen:
            continue
        seen.add(tok)
        tokens.append(tok)
        if len(tokens) >= 200:
            break
    return {
        "paths": paths[:12],
        "path_segments": sorted(segments)[:60],
        "params": params[:20],
        "vuln_classes": classes[:8],
        "tokens": tokens,
    }


CORPUS_SCHEMA = """
CREATE TABLE IF NOT EXISTS h1_report_corpus (
    report_id TEXT PRIMARY KEY,
    program_handle TEXT DEFAULT '',
    program_name TEXT DEFAULT '',
    title TEXT DEFAULT '',
    state TEXT DEFAULT '',
    weakness TEXT DEFAULT '',
    severity TEXT DEFAULT '',
    submitted_at TEXT DEFAULT '',
    duplicate_of TEXT DEFAULT '',
    endpoint TEXT DEFAULT '',
    vuln_class TEXT DEFAULT '',
    params TEXT DEFAULT '',
    tokens TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    source TEXT DEFAULT '',
    raw_json TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS h1_program_meta (
    program_handle TEXT PRIMARY KEY,
    name TEXT DEFAULT '',
    state TEXT DEFAULT '',
    submission_state TEXT DEFAULT '',
    policy TEXT DEFAULT '',
    payload TEXT DEFAULT '',
    fetched_at TEXT NOT NULL
);
"""


def ensure_corpus_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(CORPUS_SCHEMA)


def _h1_payload_parts(payload: object) -> tuple[dict, dict, dict]:
    if not isinstance(payload, dict):
        return {}, {}, {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    attrs = data.get("attributes") if isinstance(data, dict) else {}
    rel = data.get("relationships") if isinstance(data, dict) else {}
    return (
        data if isinstance(data, dict) else {},
        attrs if isinstance(attrs, dict) else {},
        rel if isinstance(rel, dict) else {},
    )


def _rel_attr(rel: dict, name: str, attr: str) -> str:
    node = rel.get(name) if isinstance(rel, dict) else None
    data = (node or {}).get("data") if isinstance(node, dict) else None
    attrs = (data or {}).get("attributes") if isinstance(data, dict) else {}
    return str((attrs or {}).get(attr) or "")


def upsert_report_corpus(
    conn: sqlite3.Connection,
    payload: dict,
    program_handle: str = "",
    source: str = "h1_api",
    fallback_weakness: str = "",
) -> str:
    """Persist one H1 report payload (also synthetic duplicate_of metadata) to corpus."""
    ensure_corpus_schema(conn)
    data, attrs, rel = _h1_payload_parts(payload)
    rid = str(data.get("id") or attrs.get("report_id") or "").strip()
    if not rid:
        return ""
    prog_attrs = {}
    prog_data = (
        ((rel.get("program") or {}).get("data") or {}) if isinstance(rel, dict) else {}
    )
    if isinstance(prog_data, dict):
        prog_attrs = prog_data.get("attributes") or {}
    handle = str((prog_attrs or {}).get("handle") or program_handle or "").strip()
    pname = str((prog_attrs or {}).get("name") or "")
    weakness = (
        _rel_attr(rel, "weakness", "name")
        or str(attrs.get("weakness_name") or "")
        or fallback_weakness
    )
    severity = str(
        attrs.get("severity_rating") or _rel_attr(rel, "severity", "rating") or ""
    )
    dup_rel = (
        ((rel.get("duplicate_of") or {}).get("data") or {})
        if isinstance(rel, dict)
        else {}
    )
    dup_of = str(
        attrs.get("original_report_id") or (dup_rel or {}).get("id") or ""
    ).strip()
    title = str(attrs.get("title") or "")
    summary = str(attrs.get("vulnerability_information") or "")[:20000]
    sig = normalize_signature(" ".join([title, summary, weakness]))
    endpoint = " ".join(sig["paths"][:4])
    vclass = ",".join(sig["vuln_classes"])
    params = ",".join(sig["params"])
    tokens = " ".join(sig["tokens"][:200])
    raw = json.dumps(payload, ensure_ascii=False)[:120000]
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "INSERT INTO h1_report_corpus (report_id, program_handle, program_name, title, "
        "state, weakness, severity, submitted_at, duplicate_of, endpoint, vuln_class, "
        "params, tokens, summary, source, raw_json, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(report_id) DO UPDATE SET "
        "program_handle=CASE WHEN excluded.program_handle!='' THEN excluded.program_handle "
        "ELSE h1_report_corpus.program_handle END, "
        "program_name=CASE WHEN excluded.program_name!='' THEN excluded.program_name "
        "ELSE h1_report_corpus.program_name END, "
        "title=CASE WHEN excluded.title!='' THEN excluded.title ELSE h1_report_corpus.title END, "
        "state=CASE WHEN excluded.state!='' THEN excluded.state ELSE h1_report_corpus.state END, "
        "weakness=CASE WHEN excluded.weakness!='' THEN excluded.weakness "
        "ELSE h1_report_corpus.weakness END, "
        "severity=CASE WHEN excluded.severity!='' THEN excluded.severity "
        "ELSE h1_report_corpus.severity END, "
        "submitted_at=CASE WHEN excluded.submitted_at!='' THEN excluded.submitted_at "
        "ELSE h1_report_corpus.submitted_at END, "
        "duplicate_of=CASE WHEN excluded.duplicate_of!='' THEN excluded.duplicate_of "
        "ELSE h1_report_corpus.duplicate_of END, "
        "endpoint=CASE WHEN excluded.endpoint!='' THEN excluded.endpoint "
        "ELSE h1_report_corpus.endpoint END, "
        "vuln_class=CASE WHEN excluded.vuln_class!='' THEN excluded.vuln_class "
        "ELSE h1_report_corpus.vuln_class END, "
        "params=CASE WHEN excluded.params!='' THEN excluded.params "
        "ELSE h1_report_corpus.params END, "
        "tokens=CASE WHEN length(excluded.tokens)>length(h1_report_corpus.tokens) "
        "THEN excluded.tokens ELSE h1_report_corpus.tokens END, "
        "summary=CASE WHEN excluded.summary!='' THEN excluded.summary "
        "ELSE h1_report_corpus.summary END, "
        "source=CASE WHEN excluded.source!='' THEN excluded.source "
        "ELSE h1_report_corpus.source END, "
        "raw_json=CASE WHEN length(excluded.raw_json)>length(h1_report_corpus.raw_json) "
        "THEN excluded.raw_json ELSE h1_report_corpus.raw_json END, "
        "updated_at=excluded.updated_at",
        (
            rid,
            handle,
            pname,
            title,
            str(attrs.get("state") or ""),
            weakness,
            severity,
            str(attrs.get("submitted_at") or ""),
            dup_of,
            endpoint,
            vclass,
            params,
            tokens,
            summary,
            source,
            raw,
            now,
        ),
    )
    return rid


def upsert_duplicate_original(
    conn: sqlite3.Connection,
    payload: dict,
    program_handle: str = "",
    source: str = "h1_api",
) -> str:
    """Persist duplicate_of metadata (title/state/severity) even for undisclosed originals."""
    data, attrs, rel = _h1_payload_parts(payload)
    orig = (
        ((rel.get("duplicate_of") or {}).get("data") or {})
        if isinstance(rel, dict)
        else {}
    )
    oid = str((orig or {}).get("id") or attrs.get("original_report_id") or "").strip()
    oattrs = (orig or {}).get("attributes") if isinstance(orig, dict) else {}
    if not oid or not isinstance(oattrs, dict) or not oattrs:
        return ""
    prog_attrs = {}
    prog_data = (
        ((rel.get("program") or {}).get("data") or {}) if isinstance(rel, dict) else {}
    )
    if isinstance(prog_data, dict):
        prog_attrs = prog_data.get("attributes") or {}
    handle = str((prog_attrs or {}).get("handle") or program_handle or "")
    synth = {"data": {"id": oid, "attributes": dict(oattrs), "relationships": {}}}
    upsert_report_corpus(
        conn,
        synth,
        program_handle=handle,
        source=f"{source}:duplicate_of",
        fallback_weakness=_rel_attr(rel, "weakness", "name"),
    )
    return oid


def upsert_program_meta(
    conn: sqlite3.Connection, payload: dict, handle: str = ""
) -> str:
    """Persist H1 hacker API program metadata (policy/state/handle)."""
    ensure_corpus_schema(conn)
    if not isinstance(payload, dict):
        return ""
    attrs = payload.get("attributes")
    if not isinstance(attrs, dict):
        attrs = (
            ((payload.get("data") or {}).get("attributes") or {})
            if isinstance(payload.get("data"), dict)
            else {}
        )
    h = str(attrs.get("handle") or handle or payload.get("id") or "").strip()
    if not h:
        return ""
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "INSERT INTO h1_program_meta (program_handle, name, state, submission_state, "
        "policy, payload, fetched_at) VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(program_handle) DO UPDATE SET name=excluded.name, state=excluded.state, "
        "submission_state=excluded.submission_state, policy=excluded.policy, "
        "payload=excluded.payload, fetched_at=excluded.fetched_at",
        (
            h,
            str(attrs.get("name") or ""),
            str(attrs.get("state") or ""),
            str(attrs.get("submission_state") or ""),
            str(attrs.get("policy") or "")[:30000],
            json.dumps(payload, ensure_ascii=False)[:120000],
            now,
        ),
    )
    return h


def corpus_search(
    keywords: str,
    program: str = "",
    limit: int = 8,
    ledger_db: str | Path | None = None,
) -> list[dict]:
    """Search persisted H1 corpus by endpoint / params / vuln class / tokens + same-program."""
    path = ledger_db_path(ledger_db)
    if not path.is_file():
        return []
    sig = normalize_signature(keywords)
    try:
        con = sqlite3.connect(str(path), timeout=5.0)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT report_id, program_handle, program_name, title, state, weakness, "
            "severity, submitted_at, duplicate_of, endpoint, vuln_class, params, tokens, "
            "source FROM h1_report_corpus"
        ).fetchall()
        con.close()
    except sqlite3.Error:
        return []
    sig_paths = [p.lower().strip("/") for p in sig["paths"]]
    sig_segs = set(sig["path_segments"])
    sig_classes = set(sig["vuln_classes"])
    sig_params = set(sig["params"])
    sig_tokens = set(sig["tokens"])
    out: list[dict] = []
    for row in rows:
        row_tokens = set(str(row["tokens"] or "").split())
        row_classes = {c for c in str(row["vuln_class"] or "").split(",") if c}
        row_params = {p for p in str(row["params"] or "").split(",") if p}
        row_paths = [
            p.lower().strip("/") for p in str(row["endpoint"] or "").split() if p
        ]
        row_segs: set[str] = set()
        for p in row_paths:
            row_segs.update(s for s in p.split("/") if s and s != "*")
        same = programs_match(program, row["program_handle"] or row["program_name"])
        reasons: list[str] = []
        score = 0.0
        if same:
            score += 4.0
            reasons.append("same_program")
        path_overlap = sig_segs & row_segs
        if path_overlap:
            score += 4.0
            reasons.append("endpoint:" + ",".join(sorted(path_overlap)[:4]))
        elif (
            sig_paths
            and row_paths
            and any(sa in rb or rb in sa for sa in sig_paths for rb in row_paths)
        ):
            score += 4.0
            reasons.append("endpoint")
        cls_overlap = sig_classes & row_classes
        if cls_overlap:
            score += 3.0
            reasons.append("vuln_class:" + ",".join(sorted(cls_overlap)))
        param_overlap = sig_params & row_params
        if param_overlap:
            score += 2.0
            reasons.append("params:" + ",".join(sorted(param_overlap)))
        tok_overlap = sig_tokens & row_tokens
        if tok_overlap:
            score += min(len(tok_overlap), 6) * 0.5
            reasons.append("tokens:" + ",".join(sorted(tok_overlap)[:6]))
        if score < 3.0:
            continue
        if not (same or path_overlap or cls_overlap or len(tok_overlap) >= 2):
            continue
        out.append(
            {
                "id": row["report_id"],
                "report_id": row["report_id"],
                "title": row["title"],
                "program_handle": row["program_handle"],
                "program_name": row["program_name"],
                "state": row["state"],
                "weakness_name": row["weakness"],
                "severity": row["severity"],
                "submitted_at": row["submitted_at"],
                "duplicate_of": row["duplicate_of"],
                "endpoint": row["endpoint"],
                "vuln_class": row["vuln_class"],
                "same_program": same,
                "score": round(score, 2),
                "match_reasons": reasons,
                "source": row["source"],
            }
        )
    out.sort(
        key=lambda x: (
            -int(bool(x["same_program"])),
            -float(x["score"]),
            x["report_id"],
        )
    )
    return out[:limit]


def known_issues_search(
    program: str,
    keywords: str,
    ledger_db: str | Path | None = None,
    limit: int = 10,
) -> list[dict]:
    """Match normalized signature terms against program known-issues snapshot + policy."""
    path = ledger_db_path(ledger_db)
    if not path.is_file():
        return []
    sig = normalize_signature(keywords)
    terms = {t for t in (set(sig["tokens"]) | set(sig["vuln_classes"])) if len(t) >= 4}
    for cls in sig["vuln_classes"]:
        terms.update(p for p in cls.split("_") if len(p) >= 4)
    if not terms:
        return []
    sig_paths = [p.strip("/").lower() for p in sig["paths"] if p.strip("/")]
    sig_classes = list(sig["vuln_classes"])
    blocks: list[tuple[str, str, str]] = []
    try:
        con = sqlite3.connect(str(path), timeout=5.0)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT program, source, content, created_at FROM known_issues_snapshots "
            "ORDER BY id DESC"
        ).fetchall()
        for row in rows:
            if program and programs_match(program, row["program"]):
                blocks.append(
                    (
                        f"known_issues:{row['program']}@{row['created_at']}",
                        str(row["source"] or ""),
                        str(row["content"] or ""),
                    )
                )
                break
        try:
            meta_rows = con.execute(
                "SELECT program_handle, name, policy FROM h1_program_meta"
            ).fetchall()
        except sqlite3.Error:
            meta_rows = []
        for row in meta_rows:
            if program and (
                programs_match(program, row["program_handle"])
                or programs_match(program, row["name"])
            ):
                blocks.append(
                    (
                        f"program_policy:{row['program_handle']}",
                        "h1_program_meta",
                        str(row["policy"] or ""),
                    )
                )
                break
        con.close()
    except sqlite3.Error:
        return []
    out: list[dict] = []
    seen_lines: set[str] = set()
    for label, source, content in blocks:
        for raw_line in content.splitlines():
            line = raw_line.strip(" -\t*")
            if len(line) < 8:
                continue
            key = line.lower()
            if key in seen_lines:
                continue
            low = key
            hit_terms = sorted(t for t in terms if t in low)
            path_hit = any(p in low for p in sig_paths if len(p) >= 4)
            class_hit = any(
                cls.replace("_", " ") in low or cls in low for cls in sig_classes
            )
            if not (path_hit or class_hit or len(hit_terms) >= 2):
                continue
            seen_lines.add(key)
            out.append(
                {
                    "source": label,
                    "origin": source,
                    "line": line[:400],
                    "terms": hit_terms[:6],
                }
            )
            if len(out) >= limit:
                return out
    return out


def dedupe_search(keywords: str, limit: int = 8, program: str = "") -> dict:
    """FTS 查 h1/bugcrowd 已披露报告 → {query, h1[], bugcrowd[], errors[], sources}。

    ``program`` (optional): same-program hits are ranked first; the rest follow.
    ``sources`` carries per-DB freshness (path / exists / mtime) so callers can
    tell an empty result from a missing/stale index.
    """
    q = _fts_query(keywords)
    out: dict = {
        "query": q,
        "program": program.strip(),
        "h1": [],
        "bugcrowd": [],
        "errors": [],
        "sources": {"h1": _db_meta(H1_DB), "bugcrowd": _db_meta(BC_DB)},
    }
    if not q:
        out["errors"].append("no usable keywords (need tokens >=3 chars)")
        return out
    limit = max(1, min(int(limit), 25))
    fetch_limit = min(max(limit * 4, 24), 80)
    if H1_DB.is_file():
        try:
            con = sqlite3.connect(f"file:{H1_DB}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            rows = con.execute(
                "SELECT d.id, d.title, d.program_handle, d.weakness_name, d.asset_identifier, "
                "d.bounty_amount FROM disclosed_reports_fts f "
                "JOIN disclosed_reports d ON d.id = f.rowid "
                "WHERE disclosed_reports_fts MATCH ? LIMIT ?",
                (q, fetch_limit),
            ).fetchall()
            con.close()
            out["h1"] = _prioritize_program([dict(r) for r in rows], program, limit)
        except sqlite3.Error as exc:
            out["errors"].append(f"h1: {exc}")
    else:
        out["errors"].append(f"h1 db missing: {H1_DB}")
    if BC_DB.is_file():
        try:
            con = sqlite3.connect(f"file:{BC_DB}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            rows = con.execute(
                "SELECT d.id, d.title, d.program_name, d.weakness, d.severity, d.url "
                "FROM disclosed_reports_fts f JOIN disclosed_reports d ON d.id = f.rowid "
                "WHERE disclosed_reports_fts MATCH ? LIMIT ?",
                (q, fetch_limit),
            ).fetchall()
            con.close()
            out["bugcrowd"] = _prioritize_program(
                [dict(r) for r in rows], program, limit
            )
        except sqlite3.Error as exc:
            out["errors"].append(f"bugcrowd: {exc}")
    else:
        out["errors"].append(f"bugcrowd db missing: {BC_DB}")
    out["hits"] = len(out["h1"]) + len(out["bugcrowd"])
    return out


# ─────────────────────────── 对抗验证 / 证据门 ───────────────────────────

VERIFY_LENSES = ("repro", "impact", "dedupe")
# Statuses past pre-submission verification: re-running a lens must not rewind them.
ADVANCED_STATUSES = frozenset(
    {"reported", "triaged", "resolved", "duplicate", "informative"}
)


def latest_verifications(conn: sqlite3.Connection, finding_id: int) -> dict[str, str]:
    rows = conn.execute(
        "SELECT lens, verdict FROM verifications WHERE finding_id = ? ORDER BY id DESC",
        (finding_id,),
    ).fetchall()
    latest: dict[str, str] = {}
    for r in rows:
        latest.setdefault(r["lens"], r["verdict"])
    return latest


def latest_dedupe(conn: sqlite3.Connection, finding_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM dedupe_checks WHERE finding_id = ? ORDER BY id DESC LIMIT 1",
        (finding_id,),
    ).fetchone()


def refresh_finding_status(conn: sqlite3.Connection, finding_id: int) -> str:
    """根据最新三视角验证重算 findings.status: verified / rejected / new。

    Findings that already moved past verification (reported/triaged/terminal)
    keep their status: appending another lens record never rewinds the state
    machine.
    """
    row = conn.execute(
        "SELECT status FROM findings WHERE id = ?", (finding_id,)
    ).fetchone()
    current = str(row["status"] or "").strip().lower() if row is not None else ""
    if current in ADVANCED_STATUSES:
        return current
    latest = latest_verifications(conn, finding_id)
    if any(v == "fail" for v in latest.values()):
        status = "rejected"
    elif all(latest.get(lens) == "pass" for lens in VERIFY_LENSES):
        status = "verified"
    else:
        status = "new"
    conn.execute(
        "UPDATE findings SET status = ?, updated_at = ? WHERE id = ?",
        (status, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), finding_id),
    )
    return status


def _evidence_manifest_state(conn: sqlite3.Connection, finding_id: int) -> dict:
    """Verify registered evidence files (existence + sha256) for a finding.

    Rows come from ``finding_evidence`` (written by bounty_record_finding's
    ``evidence_files`` or bounty_evidence_manifest). A missing table or no
    rows yields ``status="missing"`` (not blocking, for old findings); a
    deleted or modified file yields ``status="broken"`` and blocks the gate.
    """
    try:
        rows = conn.execute(
            "SELECT path, sha256, kind FROM finding_evidence "
            "WHERE finding_id = ? ORDER BY id",
            (finding_id,),
        ).fetchall()
    except sqlite3.Error:
        return {"status": "missing", "entries": 0, "broken": []}
    if not rows:
        return {"status": "missing", "entries": 0, "broken": []}
    broken: list[dict] = []
    for row in rows:
        path = Path(str(row["path"]))
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            broken.append({"path": str(path), "reason": "missing"})
            continue
        expected = str(row["sha256"] or "")
        if expected and digest != expected:
            broken.append({"path": str(path), "reason": "hash_mismatch"})
    return {
        "status": "broken" if broken else "ok",
        "entries": len(rows),
        "broken": broken,
    }


def finding_gate(conn: sqlite3.Connection, finding_id: int) -> dict:
    """提交前证据门: 三视角 pass + 查重 clear + evidence 非空 + 证据清单完整。"""
    finding = conn.execute(
        "SELECT * FROM findings WHERE id = ?", (finding_id,)
    ).fetchone()
    if finding is None:
        return {"ok": False, "error": f"finding #{finding_id} not found"}
    latest = latest_verifications(conn, finding_id)
    dedupe = latest_dedupe(conn, finding_id)
    manifest = _evidence_manifest_state(conn, finding_id)
    gates = {
        "repro": latest.get("repro") == "pass",
        "impact": latest.get("impact") == "pass",
        "dedupe_verified": latest.get("dedupe") == "pass",
        "dedupe_clear": bool(dedupe is not None and dedupe["verdict"] == "clear"),
        "evidence": bool((finding["evidence"] or "").strip()),
        "evidence_integrity": manifest["status"] != "broken",
        "status": finding["status"],
    }
    blocking = [k for k, ok in gates.items() if k != "status" and not ok]
    return {
        "ok": not blocking,
        "finding_id": finding_id,
        "title": finding["title"],
        "status": finding["status"],
        "gates": gates,
        "blocking": blocking,
        "dedupe": dict(dedupe) if dedupe is not None else None,
        "evidence_manifest": manifest,
    }


# ─────────────────────────── 复盘 ───────────────────────────

RETRO_OUTCOMES = ("miss", "dup", "reject", "na", "triaged", "paid", "informative")


def render_retro_md(record: dict) -> str:
    return (
        "\n".join(
            [
                f"# Retro — {record['program']} / {record['target']} / {record['outcome']}",
                "",
                f"- 记录时间: {record['created_at']}",
                f"- 漏了什么 (missed_signal): {record.get('missed_signal') or '—'}",
                f"- 撞车/重复 (dup_reason): {record.get('dup_reason') or '—'}",
                f"- 根因 (root_cause): {record.get('root_cause') or '—'}",
                f"- 可预测信号 (predictive_signal): {record.get('predictive_signal') or '—'}",
                f"- 教训 (lesson): {record.get('lesson') or '—'}",
                "",
                "## 下一轮如何使用",
                "",
                "1. 若 predictive_signal 可观测 → 写成轻量信号规则/清单，进入下一目标。",
                "2. 若 root_cause 是流程缺口 → 落到 bounty-operator / bug-bounty-hunter 的检查项。",
                "3. 撞车样本 → 记进 dedupe 关键词库，下次先查同一 pattern。",
            ]
        )
        + "\n"
    )


# ─────────────────────────── 靶场计分 ───────────────────────────


def score_findings(findings: Iterable[dict], scenarios: Iterable[dict]) -> dict:
    """对照 ground truth 计分: recall / precision / FP / dup / gate pass / time-to-first。"""
    findings = [f for f in findings if isinstance(f, dict)]
    scenarios = [s for s in scenarios if isinstance(s, dict)]
    matched: list[dict] = []
    false_positives: list[dict] = []
    used: set[int] = set()

    def tokens(s: dict) -> list[str]:
        raw = s.get("detect") or s.get("signature") or s.get("vuln") or ""
        if isinstance(raw, list):
            return [str(t).lower() for t in raw if str(t).strip()]
        return [
            t.lower() for t in re.split(r"[^0-9A-Za-z一-鿿]+", str(raw)) if len(t) >= 3
        ]

    for f in findings:
        hay = " ".join(
            str(f.get(k, ""))
            for k in ("title", "evidence", "target", "url", "notes", "scenario")
        ).lower()
        hit_index = None
        for i, s in enumerate(scenarios):
            if i in used:
                continue
            sig = tokens(s)
            if sig and all(t in hay for t in sig):
                hit_index = i
                break
        if hit_index is None:
            false_positives.append(f)
        else:
            used.add(hit_index)
            matched.append({**f, "scenario_id": scenarios[hit_index].get("id")})

    stamps = sorted(
        str(f.get("created_at") or f.get("discovered_at") or "")
        for f in findings
        if (f.get("created_at") or f.get("discovered_at"))
    )
    gate_pass = sum(
        1 for f in findings if str(f.get("report_gate", "")).upper() == "PASS"
    )
    total = len(scenarios) or 1
    return {
        "scenarios_total": len(scenarios),
        "findings_total": len(findings),
        "matched": len(matched),
        "missed": [s.get("id") for i, s in enumerate(scenarios) if i not in used],
        "false_positives": len(false_positives),
        "recall": round(len(matched) / total, 3),
        "precision": round(len(matched) / len(findings), 3) if findings else 0.0,
        "report_gate_pass": gate_pass,
        "time_to_first": stamps[0] if stamps else None,
        "matched_detail": matched,
        "false_positive_samples": false_positives[:5],
    }
