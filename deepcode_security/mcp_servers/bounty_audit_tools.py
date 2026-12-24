"""Scope audit, report gate, scoring, and ledger evaluation tools split out of ``bounty_mcp.py``."""

from __future__ import annotations

from .bounty_mcp_common import (
    TRIAL_MAX,
    _SCRIPTS,
    _db,
    _enh,
    _err,
    _lookup_target,
    _now,
    _ok,
    _require_authorized,
    augment_report_gate,
    cnt_summary,
    json,
    re,
    sqlite3,
    subprocess,
)

from .bounty_recon_tools import (
    _art_dir,
    _scope_text_for,
)

from .bounty_report_tools import (
    _finding_context,
)

from .bounty_plus import (
    build_surface,
)

from .bounty_gates import (
    scope_audit_core,
    target_score_core,
)


import sys


_PARENT_MODULE = None


def _parent_attr(name: str):
    if _PARENT_MODULE is None:
        raise RuntimeError("bounty_mcp parent module is not loaded")
    return getattr(_PARENT_MODULE, name)


_FUNCTIONS = (
    "_run_script",
    "bounty_scope_audit",
    "bounty_report_gate",
    "_trial_left",
    "bounty_trial_ledger",
    "bounty_target_score",
    "_known_issues_baseline",
    "bounty_known_issues_snapshot",
    "bounty_reportability",
    "bounty_score_finding",
    "bounty_coverage",
    "bounty_inspection_verdict",
    "bounty_import_findings",
    "bounty_import_sarif",
    "bounty_export_sarif",
    "bounty_budget",
)


def register(mcp, ns):
    """Register every tool on ``mcp`` after injecting parent helpers."""
    global _PARENT_MODULE
    _PARENT_MODULE = sys.modules.get(ns.get("__name__", ""))
    g = globals()
    for name in _FUNCTIONS:
        if not name.startswith("_"):
            mcp.tool()(g[name])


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
        run_script=_parent_attr("_run_script"),
        db_factory=_db,
        lookup_target=_lookup_target,
        now_fn=_now,
    )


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
    raw = _parent_attr("report_gate_core")(
        report_path,
        program,
        attachments,
        sim_ack,
        known_issues_ack,
        run_script=_parent_attr("_run_script"),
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


def _trial_left() -> int:
    """当前 trial 配额 = clamp(TRIAL_MAX + SUM(delta), 0, TRIAL_MAX)。"""
    with _db() as conn:
        raw = conn.execute(
            "SELECT COALESCE(SUM(delta), 0) AS s FROM trial_ledger"
        ).fetchone()["s"]
    return max(0, min(TRIAL_MAX, TRIAL_MAX + int(raw)))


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
        program, weakness, trial_left, run_script=_parent_attr("_run_script"), trial_left_fn=_trial_left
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

