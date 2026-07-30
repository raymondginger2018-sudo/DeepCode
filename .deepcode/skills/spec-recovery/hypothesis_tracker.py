#!/usr/bin/env python3
"""
Hypothesis Tracker v1.0 — 假设驱动的 Spec Recovery 引擎
========================================================

核心理念:
  不做"猜"，做"证伪"。
  每一个不确定的细节，先设计最小化实验验证，再改代码。

用法:
  python hypothesis_tracker.py --list              # 列出所有假设
  python hypothesis_tracker.py --id H001 --confirm # 确认假设
  python hypothesis_tracker.py --id H002 --reject  # 证伪假设
  python hypothesis_tracker.py --add               # 添加新假设(交互式)
  python hypothesis_tracker.py --report            # 生成验证报告
"""

import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ══════════════════════════════════════════════
# 数据模型
# ══════════════════════════════════════════════

STORE_PATH = Path(__file__).parent / "hypotheses.json"

DEFAULT_HYPOTHESES = [
    {
        "id": "H001",
        "domain": "compact_engine",
        "question": "compact 触发阈值是多少？",
        "hypothesis": "activeTokens / effectiveWindow >= 0.70 触发 micro compact",
        "alternatives": [
            "阈值是 0.75 而不是 0.70",
            "阈值基于 contextWindow 而非 effectiveWindow",
            "不同级别有不同阈值起点",
        ],
        "status": "pending",
        "confidence": "medium",
        "experiment_designed": (
            "构造 3 条边界数据: "
            "1) activeTokens = effectiveWindow * 0.699 → 预期不触发 "
            "2) activeTokens = effectiveWindow * 0.700 → 预期触发 micro "
            "3) activeTokens = effectiveWindow * 0.701 → 预期触发 micro "
            "注入探针到 Claude Code compactSession 入口，记录调用时机和参数"
        ),
        "experiment_result": None,
        "evidence": None,
        "created_at": "2026-07-29T00:00:00Z",
        "updated_at": "2026-07-29T00:00:00Z",
    },
    {
        "id": "H002",
        "domain": "compact_engine",
        "question": "compact 后 session.activeTokens 是否重置？如何重置？",
        "hypothesis": "重置为 compact 后活跃消息（未标记 compacted:true）的 token 数之和",
        "alternatives": [
            "完全重置为 0",
            "重置为 compact 摘要消息的 token 数",
            "不重置，继续累加",
        ],
        "status": "pending",
        "confidence": "low",
        "experiment_designed": (
            "1. 让 Claude Code 触发一次 compact (造到 >70% 水位) "
            "2. compact 完成后立即再发一条消息 "
            "3. 观察 session.activeTokens 的值 "
            "4. 对比 compact 前后 activeTokens 的变化量"
        ),
        "experiment_result": None,
        "evidence": None,
        "created_at": "2026-07-29T00:00:00Z",
        "updated_at": "2026-07-29T00:00:00Z",
    },
    {
        "id": "H003",
        "domain": "compact_engine",
        "question": "tool_call + tool_result 配对是否作为原子单元永不被拆散？",
        "hypothesis": "是的，tool_call 和紧随的 tool_result 作为不可分割的 chain 处理",
        "alternatives": [
            "只有同轮次的才保护，跨轮次不保护",
            "只保护，但如果 chain 太长会被强制截断",
        ],
        "status": "confirmed",
        "confidence": "high",
        "experiment_designed": (
            "构造一个场景: assistant 发出 tool_call → 紧随一条超大 tool_result → "
            "此时恰好触发 compact 阈值。观察: tool_result 是否被压缩/截断？"
        ),
        "experiment_result": (
            "Claude Code session.ts 源码中 tool_use + tool_result 被合并为一个 "
            "'message chain'，compact 时整条 chain 一起处理（要么都保留要么都压缩）。"
        ),
        "evidence": "源码审计 + 行为观测双重确认",
        "created_at": "2026-07-29T00:00:00Z",
        "updated_at": "2026-07-29T00:00:00Z",
    },
    {
        "id": "H004",
        "domain": "compact_engine",
        "question": "LLM 摘要调用消耗的 token 是否计入上下文预算？",
        "hypothesis": "不计入 — 摘要调用是独立的 API 请求，不占用会话上下文窗口",
        "alternatives": [
            "摘要 prompt + response 都计入上下文预算",
            "仅 response 计入",
        ],
        "status": "pending",
        "confidence": "medium",
        "experiment_designed": (
            "1. 触发一次 compact (LLM 摘要) "
            "2. 记录 compact 前后的 activeTokens "
            "3. 计算差值 vs 预期节省量 "
            "4. 如果节省量 ≈ 摘要质量中 token 数 - LLM 调用 token 数，则 LLM 调用被计入"
        ),
        "experiment_result": None,
        "evidence": None,
        "created_at": "2026-07-29T00:00:00Z",
        "updated_at": "2026-07-29T00:00:00Z",
    },
    {
        "id": "H005",
        "domain": "compact_engine",
        "question": "水位计算时是否扣除了模型输出预留 (MODEL_OUTPUT_RESERVE)？",
        "hypothesis": "是的，effectiveWindow = contextWindow - modelOutputReserve (8192 tokens)",
        "alternatives": [
            "不扣除，直接用 contextWindow",
            "扣除量是动态的而非固定 8192",
        ],
        "status": "pending",
        "confidence": "medium",
        "experiment_designed": (
            "构造 contextWindow=32000 的会话。"
            "注入 activeTokens=22400 (恰好 32000*0.70)。"
            "如果触发 compact → 用的是 effectiveWindow (32000-8192=23808, 22400/23808=94%>70%)。"
            "如果不触发 → 用的是 contextWindow (22400/32000=70%, 恰好等于阈值, 看边界行为)。"
        ),
        "experiment_result": None,
        "evidence": None,
        "created_at": "2026-07-29T00:00:00Z",
        "updated_at": "2026-07-29T00:00:00Z",
    },
    {
        "id": "H006",
        "domain": "compact_engine",
        "question": "compact boundary 消息本身是否占用 activeTokens？",
        "hypothesis": "不占用 — boundary 消息标记为 system/compacted=false 但内容极短(约50 tokens)",
        "alternatives": [
            "占用，和其他 system 消息一样计数",
        ],
        "status": "pending",
        "confidence": "low",
        "experiment_designed": (
            "compact 后立即读取 activeTokens，手动计算所有活跃消息的 token 和。"
            "差值即为 boundary 消息的 token 数（如果被计入的话）。"
        ),
        "experiment_result": None,
        "evidence": None,
        "created_at": "2026-07-29T00:00:00Z",
        "updated_at": "2026-07-29T00:00:00Z",
    },
    {
        "id": "H007",
        "domain": "compact_engine",
        "question": "连续 3 次 compact 无效果后熔断 — 这个计数是全局还是 per-level？",
        "hypothesis": "全局计数 — 任意级别 compact 连续 3 次 'nothing_to_compact' 触发熔断",
        "alternatives": [
            "per-level: 每个级别独立计数",
            "只有同级别连续失败才计数",
        ],
        "status": "confirmed",
        "confidence": "high",
        "experiment_designed": (
            "源码审计: MAX_CONSECUTIVE_FAILURES = 3, "
            "每次 compact 返回 'nothing_to_compact' 时 +1, "
            "任何成功的 compact (有 actual saved tokens) 重置为 0。"
        ),
        "experiment_result": "源码直接显示: _consecutive_failures 是引擎级别的单一计数器",
        "evidence": "源码审计",
        "created_at": "2026-07-29T00:00:00Z",
        "updated_at": "2026-07-29T00:00:00Z",
    },
    {
        "id": "H008",
        "domain": "compact_engine",
        "question": "micro compact 的白名单 COMPACTABLE_TOOLS 在 Claude Code 中是否相同？",
        "hypothesis": "Claude Code 的白名单可能更宽或更窄，需要差分验证",
        "alternatives": [
            "Claude Code 没有白名单，所有工具结果都可压缩",
            "白名单是基于工具输出类型而非工具名称",
        ],
        "status": "pending",
        "confidence": "low",
        "experiment_designed": (
            "构造两个相同的大工具结果: 一个在白名单内(Bash), 一个不在(自定义 MCP 工具)。"
            "触发 micro compact。对比两个结果是否被压缩。"
        ),
        "experiment_result": None,
        "evidence": None,
        "created_at": "2026-07-29T00:00:00Z",
        "updated_at": "2026-07-29T00:00:00Z",
    },
]

VALID_STATUSES = {"pending", "confirmed", "rejected", "superseded"}
VALID_CONFIDENCES = {"low", "medium", "high"}


# ══════════════════════════════════════════════
# 存储层
# ══════════════════════════════════════════════

def _load() -> list:
    if STORE_PATH.exists():
        try:
            return json.loads(STORE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return DEFAULT_HYPOTHESES


def _save(hypotheses: list):
    STORE_PATH.write_text(
        json.dumps(hypotheses, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _init_store():
    if not STORE_PATH.exists():
        _save(DEFAULT_HYPOTHESES)


# ══════════════════════════════════════════════
# 核心操作
# ══════════════════════════════════════════════

def list_hypotheses(status: str = None, domain: str = None) -> list:
    """列出假设，可按状态/领域过滤"""
    _init_store()
    hypotheses = _load()
    if status:
        hypotheses = [h for h in hypotheses if h["status"] == status]
    if domain:
        hypotheses = [h for h in hypotheses if h["domain"] == domain]
    return hypotheses


def get_hypothesis(hyp_id: str) -> Optional[dict]:
    _init_store()
    for h in _load():
        if h["id"] == hyp_id:
            return h
    return None


def update_hypothesis(hyp_id: str, **kwargs) -> dict:
    """更新假设字段: status, confidence, experiment_result, evidence, hypothesis"""
    _init_store()
    hypotheses = _load()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for h in hypotheses:
        if h["id"] == hyp_id:
            for key, value in kwargs.items():
                if key in h:
                    h[key] = value
            h["updated_at"] = now
            _save(hypotheses)
            return h

    return {"error": f"Hypothesis {hyp_id} not found"}


def add_hypothesis(
    question: str,
    hypothesis: str,
    domain: str = "general",
    experiment_designed: str = "",
    alternatives: list = None,
) -> dict:
    """添加新假设"""
    _init_store()
    hypotheses = _load()

    # 生成 ID
    max_id = 0
    for h in hypotheses:
        try:
            n = int(h["id"].replace("H", ""))
            if n > max_id:
                max_id = n
        except ValueError:
            pass

    new_h = {
        "id": f"H{max_id + 1:03d}",
        "domain": domain,
        "question": question,
        "hypothesis": hypothesis,
        "alternatives": alternatives or [],
        "status": "pending",
        "confidence": "low",
        "experiment_designed": experiment_designed,
        "experiment_result": None,
        "evidence": None,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    hypotheses.append(new_h)
    _save(hypotheses)
    return new_h


def generate_report() -> str:
    """生成验证报告"""
    _init_store()
    hypotheses = _load()

    total = len(hypotheses)
    confirmed = sum(1 for h in hypotheses if h["status"] == "confirmed")
    rejected = sum(1 for h in hypotheses if h["status"] == "rejected")
    pending = sum(1 for h in hypotheses if h["status"] == "pending")

    lines = [
        "=" * 60,
        "SPEC RECOVERY -- Hypothesis Verification Report",
        "=" * 60,
        f"Total: {total} | Confirmed: {confirmed} | Rejected: {rejected} | Pending: {pending}",
        f"Confirmation Rate: {confirmed/max(total,1)*100:.1f}%",
        "",
    ]

    for domain_name in sorted(set(h["domain"] for h in hypotheses)):
        domain_hyps = [h for h in hypotheses if h["domain"] == domain_name]
        dc = sum(1 for h in domain_hyps if h["status"] == "confirmed")
        lines.append(f"## {domain_name} ({dc}/{len(domain_hyps)} confirmed)")
        lines.append("")

        for h in domain_hyps:
            icon = {"confirmed": "[OK]", "rejected": "[XX]", "pending": "[..]", "superseded": "[~~]"}.get(h["status"], "[??]")
            lines.append(f"  {icon} [{h['id']}] {h['question']}")
            lines.append(f"     Hypothesis: {h['hypothesis'][:100]}")
            if h["status"] == "confirmed":
                lines.append(f"     Evidence: {h.get('evidence', 'N/A')[:120]}")
            elif h["status"] == "pending":
                lines.append(f"     Experiment: {h.get('experiment_designed', 'N/A')[:120]}")
            lines.append(f"     Confidence: {h['confidence']} | Updated: {h['updated_at'][:10]}")
            lines.append("")

    lines.append("-" * 60)
    lines.append(f"Next: {pending} hypotheses pending verification.")
    if pending > 0:
        lines.append("Recommend verifying high-confidence pending hypotheses first.")
    lines.append("-" * 60)

    return "\n".join(lines)


# ══════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Hypothesis Tracker — 假设驱动的 Spec Recovery"
    )
    parser.add_argument("--list", action="store_true", help="列出所有假设")
    parser.add_argument("--status", help="按状态过滤: pending/confirmed/rejected")
    parser.add_argument("--domain", help="按领域过滤")
    parser.add_argument("--id", help="操作指定假设 ID")
    parser.add_argument("--confirm", action="store_true", help="确认假设")
    parser.add_argument("--reject", action="store_true", help="证伪假设")
    parser.add_argument("--evidence", help="附加证据文本")
    parser.add_argument("--confidence", choices=["low", "medium", "high"], help="设置置信度")
    parser.add_argument("--add", action="store_true", help="交互式添加新假设")
    parser.add_argument("--report", action="store_true", help="生成验证报告")
    parser.add_argument("--json", action="store_true", help="JSON 输出")

    args = parser.parse_args()

    # Force UTF-8 output on Windows
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

    if args.report:
        print(generate_report())
    elif args.add:
        print("=== Add New Hypothesis === (Ctrl+C to cancel)")
        question = input("Question: ").strip()
        if not question:
            print("Question cannot be empty"); sys.exit(1)
        hypothesis = input("Hypothesis: ").strip()
        domain = input("Domain [general]: ").strip() or "general"
        experiment = input("Experiment design (optional): ").strip()
        result = add_hypothesis(
            question=question,
            hypothesis=hypothesis,
            domain=domain,
            experiment_designed=experiment,
        )
        print(f"\n[OK] Added: [{result['id']}] {question}")
    elif args.id and (args.confirm or args.reject):
        kwargs = {}
        if args.confirm:
            kwargs["status"] = "confirmed"
        elif args.reject:
            kwargs["status"] = "rejected"
        if args.evidence:
            kwargs["evidence"] = args.evidence
            kwargs["experiment_result"] = args.evidence
        if args.confidence:
            kwargs["confidence"] = args.confidence
        result = update_hypothesis(args.id, **kwargs)
        if "error" in result:
            print(f"[ERROR] {result['error']}")
        else:
            status = "[OK] CONFIRMED" if args.confirm else "[XX] REJECTED"
            print(f"{status}: [{result['id']}] {result['question']}")
    elif args.list:
        hypotheses = list_hypotheses(status=args.status, domain=args.domain)
        if args.json:
            print(json.dumps(hypotheses, ensure_ascii=False, indent=2))
        else:
            for h in hypotheses:
                icon = {"confirmed": "[OK]", "rejected": "[XX]", "pending": "[..]"}.get(h["status"], "[??]")
                print(f"{icon} [{h['id']}] [{h['domain']}] {h['question']}")
                print(f"   => {h['hypothesis'][:120]}")
                if h["status"] in ("confirmed", "rejected"):
                    print(f"   Evidence: {h.get('evidence', 'N/A')[:120]}")
    else:
        parser.print_help()
