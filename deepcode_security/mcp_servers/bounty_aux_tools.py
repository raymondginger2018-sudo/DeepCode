"""Auxiliary bounty MCP tools split out of ``bounty_mcp.py``.

The ledger-related core tools plus recon/build/verify live in ``bounty_mcp.py``;
this module registers the validation / threat-model / ranking / reporting /
privacy-adjacent tools on the same ``FastMCP`` instance. Helper functions and
imports are injected from the parent module at registration time so the two
files share one ledger connection and one set of parsers.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

# Injected from bounty_mcp.globals() by ``register`` (shared ledger helpers).
# Declared here so static analysis sees them; runtime values are set below.
ROOT = None
_RUNNING = None
_db = None
_enh = None
_err = None
_finding_context = None
_now = None
_ok = None
_parse_json_arg = None
_require_authorized = None
_slug = None
FanoutPlan = None
evaluate_self_test = None
forbidden_calls = None
kill_tree = None
pending_packets = None
witness_record = None
witness_verify = None


_INJECTED = (
    "ROOT",
    "_RUNNING",
    "_db",
    "_enh",
    "_err",
    "_finding_context",
    "_now",
    "_ok",
    "_parse_json_arg",
    "_require_authorized",
    "_slug",
    "FanoutPlan",
    "evaluate_self_test",
    "forbidden_calls",
    "kill_tree",
    "pending_packets",
    "witness_record",
    "witness_verify",
)

_FUNCTIONS = (
    "bounty_validate_findings",
    "bounty_finding_occurrences",
    "bounty_threat_model",
    "bounty_threat_veto",
    "bounty_org_context",
    "bounty_org_veto",
    "bounty_rank",
    "bounty_sinks",
    "bounty_snapshot",
    "bounty_arch",
    "bounty_impact",
    "bounty_prune",
    "bounty_witness_record",
    "bounty_witness_verify",
    "bounty_fanout_guard",
    "bounty_import_artifact",
    "bounty_rank_responses",
    "bounty_consolidate_findings",
)


_PARENT_MODULE = None


def _root():
    """Resolve BOUNTY_ROOT from the parent module so tests can monkeypatch it."""
    import sys

    parent = _PARENT_MODULE or sys.modules.get("bounty_mcp") or sys.modules.get("deepcode_security.mcp_servers.bounty_mcp")
    root = getattr(parent, "ROOT", None) if parent is not None else None
    return root if root is not None else ROOT


def register(mcp, ns):
    """Inject shared helpers and register every tool on ``mcp``."""
    global _PARENT_MODULE
    import sys
    _PARENT_MODULE = sys.modules.get(ns.get("__name__", ""))
    g = globals()
    for key, value in ns.items():
        if key in _INJECTED and (key not in g or g[key] is None) and value is not None:
            g[key] = value
    for name in _FUNCTIONS:
        mcp.tool()(g[name])


def bounty_validate_findings(payload: str, repo_root: str = "") -> str:
    """findings-schema 严格校验（JSON 字符串/数组）：字段、severity、可见内容、路径存在性。"""
    data, err = _parse_json_arg(payload, "payload")
    if err:
        return _err(err)
    res = _enh.validate_findings_payload(data, repo_root=repo_root.strip() or None)
    return json.dumps(res, ensure_ascii=False)


def bounty_finding_occurrences(finding_id: int) -> str:
    """跨轮 occurrence 摘要（finding_occurrences 审计行：次数/首末时间/事件类型/快照）。"""
    with _db() as conn:
        res = _enh.finding_occurrences(conn, finding_id)
    return json.dumps(res, ensure_ascii=False)


def bounty_threat_model(domain: str) -> str:
    """读取目标 workspace（repo_ref 本地目录或 artifacts/<domain>/）下的 THREAT_MODEL.md
    并返回结构化模型 + validation 条件；不存在返回 present=False。"""
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    adir = _root() / "artifacts" / _slug(row["domain"])
    ref = (row["repo_ref"] or "").strip()
    ws = Path(ref).expanduser() if ref and Path(ref).expanduser().is_dir() else adir
    model = _enh.load_threat_model_file(ws) or _enh.load_threat_model_file(adir)
    if model is None:
        return _ok(domain=row["domain"], present=False, searched=str(ws))
    return _ok(domain=row["domain"], present=True, model=model.to_dict())


def bounty_threat_veto(finding_id: int, source_contradicts: bool = False) -> str:
    """威胁模型 Not wanted 否决检查：命中即返回 veto=True（gate 会加 threat_veto blocking）；
    severity high/critical 且源码路径完整可豁免。"""
    with _db() as conn:
        _, adir, ws = _finding_context(conn, finding_id)
        model = _enh.load_threat_model_file(ws) or _enh.load_threat_model_file(adir)
        if model is None:
            return _ok(finding_id=finding_id, present=False, veto=False)
        res = _enh.threat_veto_finding(
            conn, finding_id, model, source_contradicts=source_contradicts
        )
    return json.dumps(res, ensure_ascii=False)


def bounty_org_context(domain: str) -> str:
    """读取目标 workspace（repo_ref 本地目录或 artifacts/<domain>/）下的 ORG_CONTEXT.md
    （程序级组织上下文：In/Out of scope、Reporting、Preferences、Constraints）；不存在返回
    present=False。"""
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    adir = _root() / "artifacts" / _slug(row["domain"])
    ref = (row["repo_ref"] or "").strip()
    ws = Path(ref).expanduser() if ref and Path(ref).expanduser().is_dir() else adir
    ctx = _enh.load_org_context_file(ws) or _enh.load_org_context_file(adir)
    if ctx is None:
        return _ok(domain=row["domain"], present=False, searched=str(ws))
    return _ok(domain=row["domain"], present=True, org_context=ctx.to_dict())


def bounty_org_veto(finding_id: int, source_contradicts: bool = False) -> str:
    """ORG_CONTEXT.md Out of scope 否决检查：命中即 veto=True（gate 加 org_veto blocking）；
    severity high/critical 且源码路径完整可豁免。"""
    with _db() as conn:
        _, adir, ws = _finding_context(conn, finding_id)
        ctx = _enh.load_org_context_file(ws) or _enh.load_org_context_file(adir)
        if ctx is None:
            return _ok(finding_id=finding_id, present=False, veto=False)
        res = _enh.org_veto_finding(
            conn, finding_id, ctx, source_contradicts=source_contradicts
        )
    return json.dumps(res, ensure_ascii=False)


def bounty_rank(
    workspace: str,
    max_slices: int = 20,
    accept_symlinks: bool = False,
    skip_symlinks: bool = False,
) -> str:
    """确定性 5 信号审计排序（audit_ranking.rank_targets）+ 符号链接策略
    （scan_target_tree：有 tracked symlink 且两开关都未给 → 停止，exit_code=11）。"""
    return json.dumps(
        _enh.rank_workspace(
            workspace,
            max_slices=max_slices,
            accept_symlinks=accept_symlinks,
            skip_symlinks=skip_symlinks,
        ),
        ensure_ascii=False,
    )


def bounty_sinks(
    workspace: str,
    max_sinks: int = 200,
    accept_symlinks: bool = False,
    skip_symlinks: bool = False,
) -> str:
    """入口/危险 sink 清单（audit_ranking.sink_inventory），先过符号链接策略。"""
    return json.dumps(
        _enh.sinks_workspace(
            workspace,
            max_sinks=max_sinks,
            accept_symlinks=accept_symlinks,
            skip_symlinks=skip_symlinks,
        ),
        ensure_ascii=False,
    )


def bounty_snapshot(workspace: str) -> str:
    """整树快照哈希（audit_ranking.compute_snapshot_id）—— 较慢，按需调用。"""
    return json.dumps(_enh.workspace_snapshot(workspace), ensure_ascii=False)


def bounty_arch(workspace: str, persist: bool = False) -> str:
    """架构画像（audit_scope.build_arch_profile）。"""
    return json.dumps(
        _enh.arch_profile_workspace(workspace, persist=persist), ensure_ascii=False
    )


def bounty_impact(
    workspace: str, changed_files: str = "", max_neighbors: int = 10
) -> str:
    """变更影响面（audit_scope.impact_candidates）：changed_files 为逗号/换行分隔的相对路径。"""
    files = [p.strip() for p in re.split(r"[,\n]", changed_files) if p.strip()]
    return json.dumps(
        _enh.impact_workspace(workspace, files, max_neighbors=max_neighbors),
        ensure_ascii=False,
    )


def bounty_prune(files: str = "") -> str:
    """范围剪枝判定（audit_scope.is_prunable）：files 为逗号/换行分隔路径。"""
    items = [p.strip() for p in re.split(r"[,\n]", files) if p.strip()]
    return json.dumps(_enh.prune_workspace(items), ensure_ascii=False)


def bounty_witness_record(
    finding_id: int, kind: str = "evidence", content: str = ""
) -> str:
    """登记内容寻址 witness（WitnessLedger）：记录 sha256；被篡改后 reportability 的
    witness_intact 检查会 fail。"""
    if not content.strip():
        return _err("witness content is empty")
    with _db() as conn:
        row = conn.execute(
            "SELECT id FROM findings WHERE id = ?", (finding_id,)
        ).fetchone()
        if row is None:
            return _err(f"finding #{finding_id} not found")
        res = witness_record(conn, finding_id, kind, content, created_at=_now())
    return json.dumps(res, ensure_ascii=False)


def bounty_witness_verify(finding_id: int) -> str:
    """核对 finding 的全部 witness 哈希（未记录 → intact=True/count=0）。"""
    with _db() as conn:
        res = witness_verify(conn, finding_id)
    return json.dumps({"finding_id": finding_id, **res}, ensure_ascii=False)


def bounty_fanout_guard(
    action: str,
    tool_calls: str = "",
    output: str = "",
    canary: str = "",
    allowed_tools: str = "",
    forbidden_tools: str = "",
    names: str = "",
    parallel: int = 4,
    model: str = "",
    approved: bool = False,
    replies_dir: str = "",
    pid: int = 0,
) -> str:
    """子代理 fan-out 安全护栏（Cloudflare delegate 语义）。action:
    selftest — 行为式 canary 自检：tool_calls(JSON)/output/canary/allowed_tools/forbidden_tools
    approval — 未 approved 时返回 EXIT_NOT_APPROVED(4) 摘要（names/parallel/model）
    pending  — 续跑：replies_dir 下还没有回复的任务名（names）
    audit    — 事后审计：越权工具调用（tool_calls/allowed_tools）
    kill     — 只允许 kill 本 server 正在跑的 recon 进程树（pid，Windows taskkill /T /F）
    """
    action = (action or "").strip().lower()

    def _split(raw: str) -> list[str]:
        return [item.strip() for item in (raw or "").split(",") if item.strip()]

    if action == "selftest":
        calls, err = _parse_json_arg(tool_calls or "[]", "tool_calls")
        if err:
            return _err(err)
        if not isinstance(calls, list):
            return _err("tool_calls must be a JSON list")
        res = evaluate_self_test(
            tool_calls=calls,
            output=output,
            canary=canary,
            allowed_tools=_split(allowed_tools),
            forbidden_tools=_split(forbidden_tools),
        ).to_dict()
        if not res["ok"]:
            return _err("self-test failed: fan-out blocked", **res)
        return _ok(**res)
    if action == "approval":
        plan = FanoutPlan(
            names=_split(names),
            parallel=parallel,
            model=model,
            approved=approved,
        )
        res = plan.check_approval()
        if res["ok"]:
            return _ok(**res)
        details = {k: v for k, v in res.items() if k != "message"}
        return _err(res.get("message", "approval required"), **details)
    if action == "pending":
        base = Path(replies_dir).expanduser()
        try:
            base.resolve().relative_to(_root().resolve())
        except ValueError:
            return _err("replies_dir must be inside BOUNTY_ROOT")
        return _ok(pending=pending_packets(_split(names), base))
    if action == "audit":
        calls, err = _parse_json_arg(tool_calls or "[]", "tool_calls")
        if err:
            return _err(err)
        if not isinstance(calls, list):
            return _err("tool_calls must be a JSON list")
        forbidden = forbidden_calls(calls, _split(allowed_tools))
        return _ok(forbidden=forbidden, count=len(forbidden), clean=not forbidden)
    if action == "kill":
        active = {
            int(meta["proc"].pid)
            for meta in _RUNNING.values()
            if getattr(meta.get("proc"), "pid", None)
        }
        if pid not in active:
            return _err("pid is not an active recon run managed by this server")
        res = kill_tree(pid)
        return (
            _ok(pid=pid, **res)
            if res.get("ok")
            else _err(res.get("stderr") or "kill failed", **res)
        )
    return _err("action must be one of selftest|approval|pending|audit|kill")


# ---------------------------------------------------------------------------
# Extension API wiring: multi-format adapters, response ranking, handoff and
# issue consolidation. Kept in the aux group so all three are disabled together
# with BOUNTY_DISABLE_TOOL_GROUPS=aux.


def bounty_import_artifact(
    source: str,
    fmt: str = "",
    domain: str = "",
    save_graph: bool = True,
) -> str:
    """离线导入 API/流量/清单工件为 AnalysisGraph（OpenAPI/Postman/HAR/Burp XML/
    WSDL/SOAP/MCP/SARIF/CycloneDX/SPDX SBOM）。source 可为文件路径或原始内容；
    save_graph=True 时保存到 artifacts/<domain>/graphs/ 或 BOUNTY_ROOT/imports/graphs/。"""
    raw = (source or "").strip()
    if not raw:
        return _err("source is empty")
    big = 10 * 1024 * 1024
    candidate = Path(raw).expanduser()
    try:
        if candidate.is_file():
            if candidate.stat().st_size > big:
                return _err(f"artifact too large: {candidate}")
            content: bytes | str = candidate.read_bytes()
            source_label = str(candidate)
        else:
            content = source
            source_label = "inline"
            if len(source.encode("utf-8", errors="replace")) > big:
                return _err("artifact exceeds 10 MiB")
    except OSError as exc:
        return _err(f"cannot read artifact: {exc}")
    try:
        from core.extension_api.adapters import (
            available_formats,
            ingest_into_graph,
            parse_artifact,
        )
        from core.extension_api.runtime_bridge import current_analysis_profile

        parsed = parse_artifact(content, fmt=(fmt or "").strip() or None)
        graph = ingest_into_graph(parsed)
        validation = graph.validate()
        if not validation.ok:
            return _err("analysis graph invalid", errors=list(validation.errors[:5]))
        graph_path = ""
        if save_graph:
            import hashlib

            digest = hashlib.sha1(
                content
                if isinstance(content, bytes)
                else content.encode("utf-8", errors="replace")
            ).hexdigest()[:12]
            base = (
                _root() / "artifacts" / (_slug(domain) if domain.strip() else "imports")
            )
            graph_path = str(
                graph.save(base / "graphs" / f"{digest}-{parsed.format}.json")
            )
        payload = {
            "ok": True,
            "source": source_label,
            "format": parsed.format,
            "title": parsed.title,
            "endpoint_count": len(parsed.endpoints),
            "endpoints": [
                {
                    "method": ep.method,
                    "path": ep.path,
                    "base_url": ep.base_url,
                    "source": ep.source,
                }
                for ep in parsed.endpoints[:100]
            ],
            "graph": graph.summary(),
            "graph_path": graph_path,
            "formats": list(available_formats()),
            "analysis_profile": current_analysis_profile(),
        }
        if parsed.format == "sarif":
            text = (
                content.decode("utf-8", errors="replace")
                if isinstance(content, bytes)
                else content
            )
            sarif_findings = _enh.import_sarif(text)
            payload["findings"] = sarif_findings.get("findings", [])[:50]
            payload["finding_count"] = len(sarif_findings.get("findings", []))
        return json.dumps(payload, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001 - tool boundary maps to JSON error
        return _err(f"{type(exc).__name__}: {exc}")


def bounty_rank_responses(
    payload: str,
    keywords: str = "",
    algorithm: str = "variation_score",
    top_k: int = 0,
) -> str:
    """按差异信号排序工具/HTTP 响应样本（Burp ResponseVariationsAnalyzer 语义）。
    payload: JSON 数组或 {"responses":[...]}；每项 {"body","status","label"}。
    algorithm: variation_score|status_change_first|length_delta；top_k=0 为全部。"""
    data, err = _parse_json_arg(payload, "payload")
    if err:
        return _err(err)
    if isinstance(data, dict):
        data = data.get("responses")
    if not isinstance(data, list):
        return _err("payload must be a list or an object with responses")
    try:
        from core.extension_api.ranking import RankingAlgorithm, rank_responses

        kws = [k.strip() for k in (keywords or "").split(",") if k.strip()]
        alg = RankingAlgorithm((algorithm or "variation_score").strip().lower())
        ranked = rank_responses(
            data,
            keywords=kws,
            algorithm=alg,
            top_k=int(top_k) if int(top_k) > 0 else None,
        )
    except (ValueError, TypeError) as exc:
        return _err(f"invalid ranking input: {exc}")
    return json.dumps(
        {
            "ok": True,
            "algorithm": alg.value,
            "count": len(ranked),
            "ranked": [item.to_dict() for item in ranked],
        },
        ensure_ascii=False,
    )


def bounty_consolidate_findings(domain: str) -> str:
    """按指纹合并台账 findings（同指纹保留更高 severity、证据取并集），
    并把汇总结果送入 handoff('ledger') 持久化。只读台账，不改库。"""
    row, deny = _require_authorized(domain)
    if deny:
        return _err(deny)
    import hashlib

    with _db() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM findings WHERE target_id = ? ORDER BY id", (row["id"],)
            )
        ]
    try:
        from core.extension_api.handoff import IssueRecord, merge_issue_list
        from core.extension_api.runtime_bridge import send_handoff
    except Exception as exc:  # noqa: BLE001
        return _err(f"extension handoff unavailable: {exc}")
    issues = []
    for item in rows:
        fingerprint = str(item.get("fingerprint") or "").strip()
        if not fingerprint:
            title = str(item.get("title") or "")
            fingerprint = hashlib.sha1(
                f"{item.get('id')}:{title}:{item.get('evidence') or ''}".encode("utf-8")
            ).hexdigest()[:16]
        issues.append(
            IssueRecord(
                fingerprint=fingerprint,
                title=str(item.get("title") or ""),
                severity=str(item.get("severity") or "medium"),
                location=str(item.get("evidence") or ""),
                evidence=(str(item.get("notes") or ""),) if item.get("notes") else (),
                metadata={"finding_id": item.get("id"), "status": item.get("status")},
            )
        )
    merged = merge_issue_list(issues)
    receipt = send_handoff(
        "ledger",
        "finding_consolidation",
        {
            "domain": row["domain"],
            "total": len(issues),
            "consolidated": len(merged),
            "fingerprints": [issue.fingerprint for issue in merged],
        },
        source="bounty_mcp",
    )
    return json.dumps(
        {
            "ok": True,
            "domain": row["domain"],
            "total": len(issues),
            "consolidated": len(merged),
            "merged": [issue.to_dict() for issue in merged],
            "handoff": receipt.to_dict(),
        },
        ensure_ascii=False,
    )
