"""Harness-Delta Attribution (HDA) — 分解 harness 进化的搜索集增益。

来源: arXiv:2610.22466 "Harness-Delta Attribution: Dissecting Gains From
Harness Evolution" (Ding et al., 2026-10-15)。

论文机制（照抄其协议）:
    一次 harness 进化在搜索集上的增益, 要拆成三份:
      1. artifact-driven overfitting  —— 搜索集增益里没有迁移到 held-out 的部分
      2. test-time-scaling-explained  —— 同算力对照 (matched-compute baseline)
         也能拿到的那部分增益
      3. residual                     —— 剩余部分, 给出 residual generalizable
         improvement 的**上界** (upper bound, 不是点估计)

论文校准数字 (11 模型 × 3 框架, 21 组有显著搜索集增益的设置):
    - overfitting 平均占增益 54%, test-time scaling 平均占 14%
    - 两者合计 >50% 的有 14/21 组
    - "validation-based signals are insufficient to prevent overfitting"
      —— 所以本脚本对 held-out <= 0 与合计 >50% 都要报警

本仓适配 (L3, 双栏见 .deepcode/skills/paper-radar/2026-10-24-p0-conversion.md):
    输入是 self-harness / skill-evolution 提案前后两次评测的 JSON,
    输出归因报告; --strict 模式下合计 share 超阈值或无增益 ⇒ exit 1,
    供 self-harness 提案门控 (provenance: 论文的 attribution-aware
    evaluation 协议, 非论文原代码)。

失效边界 (论文原文, 必须随报告保留):
    "The residual and held-out transfer vary substantially across tasks,
     models, and frameworks. Importantly, search-set gains often fail to
     transfer to held-out tasks, and provide limited evidence that they
     will persist under practical distribution shifts. Moreover,
     validation-based signals are insufficient to prevent overfitting."

用法:
    python scripts/hda_attribution.py input.json [--strict] [--json]
    python scripts/hda_attribution.py --self-test

输入 JSON 形状 (所有 score 为同一评测口径的 0..1 或 0..100 分):
    {
      "label": "proposal-123",                  # 可选
      "search_before": 0.62, "search_after": 0.71,
      "heldout_before": 0.58, "heldout_after": 0.61,
      "tts_baseline_after": 0.68,               # 可选: matched-compute 对照
      "tokens_before": 120000, "tokens_after": 150000   # 可选, 仅报告
    }

零第三方依赖 (stdlib only)。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# 论文校准: 21 组显著增益里 14 组 overfitting+TTS 合计 >50% ⇒ 这是常态线,
# 超过它不判死, 但必须报警 (论文 "their combined share exceeds 50% in 14
# settings")。
COMBINED_SHARE_WARN = 0.50

FAILURE_BOUNDARY = (
    "The residual and held-out transfer vary substantially across tasks, "
    "models, and frameworks. Importantly, search-set gains often fail to "
    "transfer to held-out tasks, and provide limited evidence that they "
    "will persist under practical distribution shifts. Moreover, "
    "validation-based signals are insufficient to prevent overfitting."
)


def attribute_gain(record: dict[str, Any]) -> dict[str, Any]:
    """把一次 harness 进化的增益拆成 overfitting / TTS / residual。

    纯函数: 只读 record, 不做 IO, 不改输入。缺字段抛 ValueError
    (论文协议要求 search/held-out 都测, 缺了就不算归因)。
    """
    for key in ("search_before", "search_after", "heldout_before", "heldout_after"):
        if key not in record:
            raise ValueError(f"missing required field: {key}")
        if not isinstance(record[key], (int, float)):
            raise ValueError(
                f"{key} must be a number, got {type(record[key]).__name__}"
            )

    search_before = float(record["search_before"])
    search_after = float(record["search_after"])
    heldout_before = float(record["heldout_before"])
    heldout_after = float(record["heldout_after"])

    search_gain = search_after - search_before
    heldout_gain = heldout_after - heldout_before

    result: dict[str, Any] = {
        "label": record.get("label", ""),
        "search_gain": search_gain,
        "heldout_gain": heldout_gain,
        "failure_boundary": FAILURE_BOUNDARY,
        "warnings": [],
        "notes": [],
    }

    if search_gain <= 0:
        # 论文只对"有显著搜索集增益"的设置做归因; 无增益 ⇒ 无需归因。
        result.update(
            {
                "verdict": "no_gain",
                "transfer_ratio": None,
                "overfitting_share": None,
                "tts_share": None,
                "residual_upper_bound": None,
                "residual_share_upper_bound": None,
            }
        )
        result["warnings"].append(
            "search-set gain <= 0: nothing to attribute (paper only "
            "dissects settings with significant search-set gains)"
        )
        return result

    # 论文定义: overfitting = 搜索集增益里**没有**迁移到 held-out 的份额。
    # heldout_gain 可为负 (反向迁移), 此时 1 - transfer_ratio > 1;
    # 份额夹到 [0,1] (报告口径是份额, 不是比值), 负迁移由 warning 单独报。
    transfer_ratio = heldout_gain / search_gain
    overfitting_share = min(1.0, max(0.0, 1.0 - transfer_ratio))

    # TTS 份额: 只有提供 matched-compute 对照才可测; 否则诚实标 unmeasured,
    # 绝不拿 token 增长当 TTS 增益的替代品 (那是代理, 会污染归因)。
    tts_baseline_after = record.get("tts_baseline_after")
    if tts_baseline_after is None:
        tts_share: float | None = None
        tts_measured = False
    else:
        tts_measured = True
        tts_gain = float(tts_baseline_after) - search_before
        tts_share = min(1.0, max(0.0, tts_gain / search_gain))

    # residual 上界: 论文语义是"扣掉可解释部分后剩余的可泛化改进上界"。
    # 保守拆法: residual_share = 1 - overfitting - tts (tts 未测时按 0 计,
    # 即 residual 上界**放宽**——未测量不等于那部分不存在, 所以 residual
    # 只能是上界, 报告里必须写明 tts_unmeasured)。
    tts_for_sum = tts_share if tts_share is not None else 0.0
    residual_share_upper = max(0.0, 1.0 - overfitting_share - tts_for_sum)
    residual_upper_bound = residual_share_upper * search_gain

    combined = overfitting_share + tts_for_sum

    result.update(
        {
            "verdict": "attributed",
            "transfer_ratio": transfer_ratio,
            "overfitting_share": overfitting_share,
            "tts_share": tts_share,
            "tts_measured": tts_measured,
            "combined_explained_share": combined,
            "residual_upper_bound": residual_upper_bound,
            "residual_share_upper_bound": residual_share_upper,
        }
    )

    if heldout_gain <= 0:
        result["warnings"].append(
            "held-out gain <= 0: search-set gains did not transfer "
            "(paper: 'search-set gains often fail to transfer to held-out tasks')"
        )
    if combined > COMBINED_SHARE_WARN:
        result["warnings"].append(
            f"overfitting+TTS share {combined:.0%} exceeds "
            f"{COMBINED_SHARE_WARN:.0%} (paper: combined share exceeds 50% "
            "in 14/21 settings — treat the residual with suspicion)"
        )
    if not tts_measured:
        # 信息性说明, 不是缺陷: 未测 TTS 不该让 --strict 拒掉干净记录。
        result["notes"].append(
            "tts_baseline_after not provided: TTS share unmeasured; "
            "residual upper bound is correspondingly looser"
        )
    if "tokens_before" in record and "tokens_after" in record:
        result["token_ratio"] = float(record["tokens_after"]) / max(
            1.0, float(record["tokens_before"])
        )
    return result


def render_markdown(report: dict[str, Any]) -> str:
    """人读报告。失效边界照抄, 不许在渲染时丢失。"""
    lines = [f"## HDA 归因报告: {report.get('label') or '(unnamed)'}"]
    lines.append("")
    if report["verdict"] == "no_gain":
        lines.append("**结论: no_gain** — 搜索集无增益, 无需归因。")
    else:
        lines.append("| 分量 | 份额 | 金额(增益单位) |")
        lines.append("|---|---|---|")
        lines.append(
            f"| overfitting | {report['overfitting_share']:.1%} | "
            f"{report['overfitting_share'] * report['search_gain']:.4f} |"
        )
        if report.get("tts_measured"):
            lines.append(
                f"| test-time scaling (measured) | {report['tts_share']:.1%} | "
                f"{report['tts_share'] * report['search_gain']:.4f} |"
            )
        else:
            lines.append("| test-time scaling | unmeasured | — |")
        lines.append(
            f"| residual (upper bound) | {report['residual_share_upper_bound']:.1%} | "
            f"{report['residual_upper_bound']:.4f} |"
        )
        lines.append("")
        lines.append(
            f"- search gain: {report['search_gain']:+.4f}; "
            f"held-out gain: {report['heldout_gain']:+.4f}; "
            f"transfer ratio: {report['transfer_ratio']:.1%}"
        )
    lines.append("")
    for w in report["warnings"]:
        lines.append(f"- ⚠ {w}")
    for n in report.get("notes", []):
        lines.append(f"- ℹ {n}")
    lines.append("")
    lines.append(f"> 失效边界 (paper, verbatim): {report['failure_boundary']}")
    return "\n".join(lines)


def _self_test() -> int:
    """内置回归: 论文协议的三个判定分支。失败即 exit 1。"""
    cases: list[tuple[str, dict[str, Any], str]] = [
        (
            "pure overfitting",
            {
                "search_before": 0.50,
                "search_after": 0.60,
                "heldout_before": 0.50,
                "heldout_after": 0.50,
            },
            "attributed",
        ),
        (
            "full transfer",
            {
                "search_before": 0.50,
                "search_after": 0.60,
                "heldout_before": 0.50,
                "heldout_after": 0.60,
            },
            "attributed",
        ),
        (
            "no gain",
            {
                "search_before": 0.60,
                "search_after": 0.55,
                "heldout_before": 0.60,
                "heldout_after": 0.62,
            },
            "no_gain",
        ),
        (
            "tts measured",
            {
                "search_before": 0.50,
                "search_after": 0.70,
                "heldout_before": 0.50,
                "heldout_after": 0.65,
                "tts_baseline_after": 0.60,
            },
            "attributed",
        ),
    ]
    failed = 0
    for name, record, want_verdict in cases:
        report = attribute_gain(record)
        ok = report["verdict"] == want_verdict
        if want_verdict == "attributed" and report["verdict"] == "attributed":
            if "pure" in name:
                ok = ok and abs(report["overfitting_share"] - 1.0) < 1e-9
            if "full transfer" in name:
                ok = ok and abs(report["overfitting_share"]) < 1e-9
                ok = ok and abs(report["residual_share_upper_bound"] - 1.0) < 1e-9
            if "tts" in name:
                # tts_gain = 0.60-0.50 = 0.10, search_gain = 0.20 ⇒ 50%
                ok = ok and abs(report["tts_share"] - 0.5) < 1e-9
                # overfitting = 1 - 0.15/0.20 = 0.25
                ok = ok and abs(report["overfitting_share"] - 0.25) < 1e-9
                ok = ok and report["tts_measured"] is True
        status = "PASS" if ok else "FAIL"
        if not ok:
            failed += 1
        print(f"[{status}] {name} → {report['verdict']}")
    # 缺字段必须抛错 (协议不完整 ≠ 可归因)
    try:
        attribute_gain({"search_before": 0.5})
        print("[FAIL] missing field did not raise")
        failed += 1
    except ValueError:
        print("[PASS] missing field raises ValueError")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Harness-Delta Attribution")
    parser.add_argument("input", nargs="?", help="输入 JSON 路径 (- = stdin)")
    parser.add_argument(
        "--strict", action="store_true", help="exit 1 当 verdict=no_gain 或有 warning"
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 而非 markdown")
    parser.add_argument("--self-test", action="store_true", help="跑内置回归")
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()
    if not args.input:
        parser.error("input path required (or --self-test)")

    raw = (
        sys.stdin.read()
        if args.input == "-"
        else Path(args.input).read_text(encoding="utf-8")
    )
    record = json.loads(raw)
    report = attribute_gain(record)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report))

    if args.strict and (report["verdict"] == "no_gain" or report["warnings"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
