"""bounty_gates — 提交门禁 / 范围审计 / 选题记分卡 引擎 (P3-1 从 bounty_mcp.py 拆出)。

纯引擎模块: 跑 bounty/{scope_audit,report_check,target_score}.py 三个独立脚本并规整输出。
工具面 (bounty_scope_audit / bounty_report_gate / bounty_target_score) 仍在 bounty_mcp.py,
经参数注入 run_script/db_factory/lookup_target/now_fn/trial_left_fn 调用本模块 —
本模块禁止 import bounty_mcp (防循环导入, 同 bounty_takeover)。

mock 接缝: run_script 由 wrapper 调用时注入 (bounty_mcp._run_script), 冒烟测试 patch
bm._run_script 即可拦截 (fake_run(name, args, timeout=120) -> (rc, stdout, stderr))。
keep in sync: _ok/_err 与 bounty_mcp 同名助手逐字一致 (输出格式契约);
门禁旗标 (--sim-ack/--known-issues-ack) 与 bounty/report_check.py、SKILL.md §17.4 同步维护。
"""

import json
import sqlite3
from collections.abc import Callable

RunScript = Callable[
    ..., tuple[int, str, str]
]  # (name, args, timeout=...) -> (rc, out, err)


# keep in sync: bounty_mcp._ok / bounty_mcp._err — 输出格式契约, 改一处必改两处
def _ok(**kw) -> str:
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _err(message: str, **kw) -> str:
    return json.dumps({"ok": False, "error": message, **kw}, ensure_ascii=False)


def scope_audit_core(
    targets: list[str],
    scope_text: str,
    scope_file: str,
    program: str,
    *,
    run_script: RunScript,
    db_factory: Callable[[], sqlite3.Connection],
    lookup_target: Callable[[str], sqlite3.Row | None],
    now_fn: Callable[[], str],
) -> str:
    """资产详情层范围审计引擎 (scope_audit.py 接线)。工具面 docstring 见 bounty_mcp.bounty_scope_audit。"""
    if not targets:
        return _err("targets is empty")
    scope_source = ""
    if not (scope_text or scope_file or program):
        # P1-3: 三源皆空时复用台账 scope_text — 唯一非空 → 用之; 多值冲突 → 拒绝要求显式
        stored: list[str] = []
        with db_factory() as conn:
            for t in targets:
                row = lookup_target(str(t))
                if row is not None:
                    s = (row["scope_text"] or "").strip()
                    if s and s not in stored:
                        stored.append(s)
        if len(stored) > 1:
            return _err(
                "ledger scope_text differs across targets — pass scope_text explicitly"
            )
        if stored:
            scope_text = stored[0]
            scope_source = "ledger"
    args: list[str] = []
    for t in targets:
        args += ["--target", str(t)]
    if scope_text:
        args += ["--scope-text", scope_text]
    if scope_file:
        args += ["--scope-file", scope_file]
    if program:
        args += ["--program", program]
    rc, out, err = run_script("scope_audit.py", args)
    if rc != 0:
        return _err(f"scope_audit rc={rc}: {(err or out).strip()[:400]}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return _err(f"scope_audit bad JSON: {out[:300]}")
    if not data.get("ok"):
        return _err(data.get("error", "scope_audit failed"))
    if (
        data.get("detail_layer") != "suspected_missing"
    ):  # 可信结果才落章; IN 盖章 / OUT 撤章
        marks = [
            (e.get("verdict"), lookup_target(str(e.get("target", ""))))
            for e in data.get("targets", [])
        ]
        with db_factory() as conn:
            for v, t in marks:
                if t is not None and v in ("IN", "OUT"):
                    conn.execute(
                        "UPDATE targets SET scope_audited_at = ? WHERE id = ?",
                        (now_fn() if v == "IN" else "", t["id"]),
                    )
    if scope_source:
        data["scope_source"] = scope_source  # P1-3: 复用台账时标注来源 (ledger)
    return _ok(**data)


def report_gate_core(
    report_path: str,
    program: str,
    attachments: str,
    sim_ack: bool,
    known_issues_ack: bool,
    *,
    run_script: RunScript,
    known_issues_baseline: dict | None = None,
    policy_profile: str = "",
    sim_artifact: str = "",
    known_issues_artifact: str = "",
) -> str:
    """G1-G8 提交门禁引擎 (report_check.py 接线)。工具面 docstring 见 bounty_mcp.bounty_report_gate。

    known_issues_baseline (P3-2): bounty_known_issues_snapshot 最新快照 meta (无快照 None),
    原样并入 payload 的同名 key — G5b 离线 diff 基线。
    policy_profile: 程序 policy profile JSON 字符串，非空时传 --policy-profile 供 G8 核对
    报告是否记录 required_headers / user_agent / testing notes。
    sim_artifact / known_issues_artifact: 传给 report_check.py 的 --sim-artifact /
    --known-issues-artifact，校验 G4/G5b 工件存在、非空并附 sha256。
    """
    args = [report_path, "--json"]
    if program:
        args += ["--program", program]
    if attachments:
        args += ["--attachments", attachments]
    if sim_ack:
        args.append("--sim-ack")
    if known_issues_ack:
        args.append("--known-issues-ack")
    if sim_artifact.strip():
        args += ["--sim-artifact", sim_artifact.strip()]
    if known_issues_artifact.strip():
        args += ["--known-issues-artifact", known_issues_artifact.strip()]
    if policy_profile and policy_profile.strip() not in ("", "{}"):
        args += ["--policy-profile", policy_profile]
    rc, out, err = run_script("report_check.py", args, timeout=180)
    if rc == 2:
        return _err(
            f"report missing/unreadable: {report_path} {(err or '').strip()[:200]}"
        )
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return _err(f"report_check rc={rc}: {(err or out).strip()[:400]}")
    payload = {"exit_code": rc, **data}
    payload["known_issues_baseline"] = known_issues_baseline  # P3-2: G5b 离线 diff 基线
    if rc == 0:
        return _ok(**payload)
    return _err(
        f"gate FAIL: {', '.join(data.get('blocking', [])) or 'see gates'}", **payload
    )


def target_score_core(
    program: str,
    weakness: str,
    trial_left: int,
    *,
    run_script: RunScript,
    trial_left_fn: Callable[[], int],
) -> str:
    """选题记分卡引擎 (target_score.py 接线)。工具面 docstring 见 bounty_mcp.bounty_target_score。

    trial_left<0 → trial_left_fn() 自动取台账余额 (fn 由 bounty_mcp 注入 _trial_left)。
    """
    if not program.strip():
        return _err("program is empty")
    if trial_left < 0:
        trial_left = trial_left_fn()
    args = ["--program", program.strip(), "--json"]
    if weakness:
        args += ["--weakness", weakness]
    args += ["--trial-left", str(trial_left)]
    rc, out, err = run_script("target_score.py", args)
    if rc != 0:
        return _err(f"target_score rc={rc}: {(err or out).strip()[:400]}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return _err(f"target_score bad JSON: {out[:300]}")
    if not data.get("ok"):
        return _err(data.get("error", "target_score failed"))
    return _ok(**data)
