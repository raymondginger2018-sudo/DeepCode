"""POC, verifier, tiered-verify, patch-gate, and outcome tools split out of ``bounty_mcp.py``."""

from __future__ import annotations

from .bounty_mcp_common import (
    _db,
    _enh,
    _err,
    _now,
    _ok,
    classify_verify_evidence,
    json,
    parse_witness_payload,
    sqlite3,
    witness_record,
)

from .bounty_report_tools import (
    _finding_context,
)


import sys


_PARENT_MODULE = None


def _parent_attr(name: str):
    if _PARENT_MODULE is None:
        raise RuntimeError("bounty_mcp parent module is not loaded")
    return getattr(_PARENT_MODULE, name)


_FUNCTIONS = (
    "_tri",
    "_parse_json_arg",
    "bounty_poc_gate",
    "bounty_verifier_input",
    "bounty_verifier_verdict",
    "bounty_tiered_verify",
    "bounty_patch_gate",
    "bounty_apply_claim",
    "_meta_set",
    "_meta_get",
    "bounty_outcome_sync",
    "bounty_pending_watch",
)


def register(mcp, ns):
    """Register every tool on ``mcp`` after injecting parent helpers."""
    global _PARENT_MODULE
    _PARENT_MODULE = sys.modules.get(ns.get("__name__", ""))
    g = globals()
    for name in _FUNCTIONS:
        if not name.startswith("_"):
            mcp.tool()(g[name])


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
    rc, out, err = _parent_attr("_run_script")("tools/h1_outcome_sync.py", args, timeout=budget)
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
    rc, out, err = _parent_attr("_run_script")("tools/h1_watch_pending.py", args, timeout=budget)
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

