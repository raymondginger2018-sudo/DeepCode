# -*- coding: utf-8 -*-
"""
Verifier MCP - LLM-as-a-Verifier Integration
=============================================
Provides fine-grained verification for agent outputs using DeepSeek V4 Flash.
Based on Stanford/Berkeley/NVIDIA research (arXiv:2607.05391).

Tools:
  verifier_select  - Best-of-N candidate selection
  verifier_compare - Pairwise comparison of two candidates
  verifier_track   - Agent progress tracking
  verifier_status  - Usage stats and configuration
"""

import os
import json
import asyncio
from pathlib import Path

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("verifier-mcp")

# ── Config ────────────────────────────────────────────────────

_DEFAULT_MODEL = "deepseek-v4-flash"
_stats = {"select_calls": 0, "compare_calls": 0, "track_calls": 0}

# ── C1: UNVERIFIED 三态 (RSIAgent, arXiv:2609.15364 §4.6) ──────
# 论文教训: 验证未决 (evidence insufficient) 必须与 PASS/FAIL 区分开 ——
# 「unverified ≠ 失败结论」, 调用方不得把 unverified 结果转写成经验/提案。
# 本阈值是**规则代理** (非统计检验): [0,1] 分差 < margin ⇒ 证据不足以定夺。
# 标定依据: verifier 多次评估的典型抖动量级; 调整用环境变量覆盖。
_UNVERIFIED_MARGIN = float(os.environ.get("VERIFIER_UNVERIFIED_MARGIN", "0.05"))


def _decide_unverified(margin: float) -> "tuple[bool, str]":
    """分差 → (是否 unverified, 原因)。margin 为 [0,1] 标度的 top1-top2 差距。

    规则代理: 小于阈值判 unverified —— 不是统计检验, 是给调用方一个显式的
    「证据不足」标记, 阻止它把势均力敌的裁决写成结论。
    """
    if margin < _UNVERIFIED_MARGIN:
        return True, (
            f"margin {margin:.5f} < {_UNVERIFIED_MARGIN}: "
            "score gap too small to ground a decision (rule-based proxy)"
        )
    return False, ""


# ── Lazy import llm_verifier (avoid crash if not installed) ───

_llm_verifier = None


def _get_verifier():
    global _llm_verifier
    if _llm_verifier is not None:
        return _llm_verifier
    try:
        import llm_verifier as lv

        _llm_verifier = lv
        return lv
    except ImportError as e:
        raise RuntimeError(
            f"llm-verifier not installed: {e}. Run: pip install llm-verifier"
        )


def _load_env():
    """Load .env file if DEEPSEEK_API_KEY not in environment.

    安全改进：
    1. 只允许加载特定的环境变量（白名单）
    2. 限制向上遍历的目录层数
    3. 防止环境变量投毒
    """
    if os.environ.get("DEEPSEEK_API_KEY"):
        return

    # 安全的环境变量白名单 - 只允许加载这些变量
    ALLOWED_ENV_VARS = {
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE_URL",
        "TUSHARE_TOKEN",
        "GITHUB_PERSONAL_ACCESS_TOKEN",
        "NVIDIA_API_KEY",
        "ZHIPU_API_KEY",
        "SILICONFLOW_API_KEY",
        "SCNET_TP_API_KEY",
        "AGNES_API_KEY",
    }

    p = Path(__file__).resolve().parent
    # 限制最多向上遍历3层目录（而不是6层）
    for _ in range(3):
        p = p.parent
        env_file = p / ".env"
        if env_file.exists():
            try:
                raw = env_file.read_bytes()
                for enc in ("utf-8", "gbk", "latin-1"):
                    try:
                        text = raw.decode(enc)
                        break
                    except (UnicodeDecodeError, LookupError):
                        continue
                for line in text.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line:
                        k, v = line.split("=", 1)
                        k, v = k.strip(), v.strip()
                        # 只加载白名单中的环境变量
                        if k and k in ALLOWED_ENV_VARS and not os.environ.get(k):
                            os.environ[k] = v
                break
            except Exception:
                continue


_load_env()


# ── Tools ─────────────────────────────────────────────────────


@mcp.tool()
async def verifier_select(
    problem: str,
    candidates: str,
    criteria: str = "Correctness: Does the solution correctly solve the problem?",
    n_evaluations: int = 4,
    model: str = _DEFAULT_MODEL,
    ground_truth_note: str = "",
) -> str:
    """Select the best candidate from multiple solutions using LLM verification.

    Args:
        problem: The task description or problem statement.
        candidates: JSON array of candidate solutions (strings).
        criteria: Verification criteria in "Name: Description" format,
                  pipe-separated for multiple criteria.
        n_evaluations: Number of repeated evaluations per comparison (default 4).
        model: Verifier model name (default: deepseek-v4-flash).
        ground_truth_note: Optional hint about expected behavior.

    Returns:
        JSON with: index (best candidate), scores (per candidate),
        ranking (best-first order), token_usage,
        plus C1 fields: margin, unverified (bool), unverified_reason.
        unverified=True ⇒ top1-top2 分差不足, 调用方**不得**据此写经验/提案。
    """
    lv = _get_verifier()

    # Parse candidates JSON
    try:
        candidate_list = json.loads(candidates)
        if not isinstance(candidate_list, list):
            raise ValueError("candidates must be a JSON array")
    except json.JSONDecodeError as e:
        return json.dumps(
            {"error": f"Invalid candidates JSON: {e}"}, ensure_ascii=False
        )

    if len(candidate_list) < 2:
        return json.dumps(
            {"error": "Need at least 2 candidates for selection"}, ensure_ascii=False
        )

    # Parse criteria
    criteria_dict = {}
    for part in criteria.split("|"):
        part = part.strip()
        if ":" in part:
            name, desc = part.split(":", 1)
            criteria_dict[name.strip()] = desc.strip()
        elif part:
            criteria_dict[part] = f"Evaluate based on: {part}"
    if not criteria_dict:
        criteria_dict = {
            "Correctness": "Does the solution correctly solve the problem?"
        }

    # Run verification in thread pool (llm_verifier is sync)
    def _do_select():
        return lv.select(
            problem=problem,
            candidates=candidate_list,
            criteria=criteria_dict,
            n_evaluations=n_evaluations,
            model=model,
            ground_truth_note=ground_truth_note or None,
            on_error="tie",
        )

    result = await asyncio.to_thread(_do_select)
    _stats["select_calls"] += 1

    # C1: top1-top2 分差 → unverified 标记 (证据不足 ≠ 结论)
    scores = list(result.scores) if getattr(result, "scores", None) else []
    if len(scores) >= 2:
        top2 = sorted((float(s) for s in scores), reverse=True)[:2]
        select_margin = top2[0] - top2[1]
    else:
        select_margin = 0.0
    unverified, unverified_reason = _decide_unverified(select_margin)

    return json.dumps(
        {
            "best_index": result.index,
            "best_candidate": candidate_list[result.index],
            "scores": result.scores,
            "ranking": result.ranking,
            "margin": round(select_margin, 5),
            "unverified": unverified,
            "unverified_reason": unverified_reason,
            "token_usage": lv.token_usage() if hasattr(lv, "token_usage") else {},
            "stats": _stats,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def verifier_compare(
    problem: str,
    trace_a: str,
    trace_b: str,
    criteria: str = "Correctness: Does the solution correctly solve the problem?",
    n_evaluations: int = 1,
    model: str = _DEFAULT_MODEL,
    ground_truth_note: str = "",
) -> str:
    """Compare two candidate solutions and return fine-grained rewards.

    Args:
        problem: The task description or problem statement.
        trace_a: First candidate solution text.
        trace_b: Second candidate solution text.
        criteria: Verification criteria (same format as verifier_select).
        n_evaluations: Repeated evaluations (default 1).
        model: Verifier model name (default: deepseek-v4-flash).
        ground_truth_note: Optional hint about expected behavior.

    Returns:
        JSON with: reward_a, reward_b (floats in [0,1]), winner, token_usage,
        plus C1 fields: margin, unverified (bool), unverified_reason.
        unverified=True ⇒ 双方分差不足, winner 只是暂定值, 不得转写成结论。
    """
    lv = _get_verifier()

    criteria_dict = {}
    for part in criteria.split("|"):
        part = part.strip()
        if ":" in part:
            name, desc = part.split(":", 1)
            criteria_dict[name.strip()] = desc.strip()
        elif part:
            criteria_dict[part] = f"Evaluate based on: {part}"
    if not criteria_dict:
        criteria_dict = {
            "Correctness": "Does the solution correctly solve the problem?"
        }

    def _do_compare():
        return lv.compare(
            problem=problem,
            trace_a=trace_a,
            trace_b=trace_b,
            criteria=criteria_dict,
            n_evaluations=n_evaluations,
            model=model,
            ground_truth_note=ground_truth_note or None,
        )

    reward_a, reward_b = await asyncio.to_thread(_do_compare)
    _stats["compare_calls"] += 1

    if reward_a > reward_b:
        winner = "A"
    elif reward_b > reward_a:
        winner = "B"
    else:
        winner = "tie"

    # C1: 分差 → unverified 标记 (势均力敌的裁决不得被当成结论转写)
    unverified, unverified_reason = _decide_unverified(abs(reward_a - reward_b))

    return json.dumps(
        {
            "reward_a": round(reward_a, 5),
            "reward_b": round(reward_b, 5),
            "winner": winner,
            "margin": round(abs(reward_a - reward_b), 5),
            "unverified": unverified,
            "unverified_reason": unverified_reason,
            "token_usage": lv.token_usage() if hasattr(lv, "token_usage") else {},
            "stats": _stats,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def verifier_track(
    problem: str,
    steps: str,
    checkpoint_steps: str = "",
    n_evaluations: int = 1,
    model: str = _DEFAULT_MODEL,
) -> str:
    """Track agent progress across execution steps with fine-grained scores.

    Args:
        problem: The task description.
        steps: JSON array of step description strings.
        checkpoint_steps: JSON array of step indices to score (default: all).
        n_evaluations: Repeated evaluations per checkpoint (default 1).
        model: Verifier model name (default: deepseek-v4-flash).

    Returns:
        JSON with: scores (per step), progress_curve, token_usage.
    """
    lv = _get_verifier()

    try:
        step_list = json.loads(steps)
        if not isinstance(step_list, list):
            raise ValueError("steps must be a JSON array")
    except json.JSONDecodeError as e:
        return json.dumps({"error": f"Invalid steps JSON: {e}"}, ensure_ascii=False)

    cp_steps = None
    if checkpoint_steps:
        try:
            cp_steps = json.loads(checkpoint_steps)
        except json.JSONDecodeError:
            cp_steps = None
    if cp_steps is None:
        cp_steps = list(range(1, len(step_list) + 1))

    def _do_track():
        return lv.track(
            problem=problem,
            steps=step_list,
            checkpoint_steps=cp_steps,
            n_evaluations=n_evaluations,
            model=model,
        )

    result = await asyncio.to_thread(_do_track)
    _stats["track_calls"] += 1

    # Build progress visualization
    scores = result.scores if hasattr(result, "scores") else []
    bars = []
    for i, (step, score) in enumerate(zip(step_list, scores)):
        filled = int(score * 20)
        bar = "#" * filled + "." * (20 - filled)
        bars.append(f"  Step {i + 1}: {score:.5f} |{bar}| {step[:60]}")

    return json.dumps(
        {
            "scores": [round(s, 5) for s in scores],
            "checkpoint_steps": cp_steps,
            "progress_bars": bars,
            "final_score": round(scores[-1], 5) if scores else 0,
            "token_usage": lv.token_usage() if hasattr(lv, "token_usage") else {},
            "stats": _stats,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def verifier_status() -> str:
    """Show verifier-mcp status: configuration, model, and usage statistics.

    Returns:
        Formatted status string with config, stats, and usage.
    """
    lv = _get_verifier()

    has_key = bool(os.environ.get("DEEPSEEK_API_KEY"))
    deepseek_model = getattr(lv.fine_grained_reward, "DEEPSEEK_MODEL", "unknown")
    version = getattr(lv, "__version__", "unknown")

    usage = {}
    if hasattr(lv, "token_usage"):
        try:
            usage = lv.token_usage()
        except Exception:
            pass

    lines = [
        "=" * 50,
        "  Verifier MCP - LLM-as-a-Verifier",
        "=" * 50,
        "",
        f"  Version:     {version}",
        f"  Model:       {deepseek_model}",
        f"  API Key:     {'configured' if has_key else 'MISSING'}",
        f"  Base URL:    {os.environ.get('BASE_URL', 'https://api.deepseek.com')}",
        "",
        "  Statistics:",
        f"    select calls:  {_stats['select_calls']}",
        f"    compare calls: {_stats['compare_calls']}",
        f"    track calls:   {_stats['track_calls']}",
        "",
        "  Token Usage:",
        f"    {usage}",
        "",
        "  Tools:",
        "    verifier_select  - Best-of-N candidate selection",
        "    verifier_compare - Pairwise comparison",
        "    verifier_track   - Agent progress tracking",
        "    verifier_status  - This status panel",
        "=" * 50,
    ]
    return "\n".join(lines)


# ── Entry point ───────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run()
