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

try:
    from .bounty_plus_common import (
        latest_dedupe,
        latest_verifications,
    )
except ImportError:
    from bounty_plus import (
        latest_dedupe,
        latest_verifications,
    )

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit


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
