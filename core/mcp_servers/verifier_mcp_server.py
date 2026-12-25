"""
Verifier MCP - LLM-as-a-Verifier Integration
=============================================
Provides fine-grained verification for agent outputs using DeepSeek V4 Flash.
Based on Stanford/Berkeley/NVIDIA research (arXiv:2607.05391).

Tools:
  verifier_select    - Best-of-N candidate selection (appends predict record to pair ledger)
  verifier_compare   - Pairwise comparison of two candidates
  verifier_track     - Agent progress tracking
  verifier_observe   - Backfill the observed outcome of a predict record (T1)
  verifier_reliability - Version-scoped three-state reliability (T2)
  verifier_status    - Usage stats and configuration
"""

import asyncio
import hashlib
import importlib.util
import json
import os
import sys
import time
import uuid
from datetime import datetime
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


# ── P0-A: scope_note (openai/math 转化 2026-10-25) ──────────────
# 上游教训: Lean 只保证「被形式化的那条陈述」, 不保证论文正文主张
# (openai/math lean/docs/*.md 逐篇 scope note; ComparatorChallenges 自列
# 5 个只验证 supporting results 的配置)。对应到 verifier: 裁决只评估
# criteria 覆盖的那部分, 不等于整体正确 —— unverified 时必须把
# 「本次评估覆盖什么 / 不覆盖什么」显式写进 scope_note 并进台账,
# 防调用方/读者把暂定裁决外推成整体结论。
# 失效边界照抄上游: scope_note 本身是人/LLM 写的**声称**, 不是机器保证;
# 它防的是读者外推, 不防作者谦虚/夸大。
_SCOPE_NOTE_MAX = 2000


def _check_scope_note(scope_note: str, unverified: bool) -> "str | None":
    """unverified ⇒ scope_note 必填; 返回错误串或 None。

    向后兼容: unverified=False 时 scope_note 可选 (不拦截老调用方)。
    非空时截断到 _SCOPE_NOTE_MAX, 防台账被超长说明灌爆。
    """
    note = (scope_note or "").strip()
    if unverified and not note:
        return (
            "scope_note required when unverified=True: state explicitly what this "
            "evaluation covers and what it does NOT cover (openai/math scope-note "
            "discipline); an insufficient-evidence verdict must not be extrapolated "
            "into a whole-correctness claim"
        )
    return None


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
            except Exception:  # noqa: S112, BLE001 - skip one bad record, keep the batch
                continue


_load_env()


# ── T1: (预测,观察) 对账本 (RSI-Anything arXiv:2606.10051 :144/:162) ──
# 机制: verifier_select 每次裁决追加一条 predict 记录 (与模型/判据配置指纹
# 绑定), verifier_observe 事后回填 observed (人工/后续事件), 可靠性评估只在
# (预测,观察) 配对且版本一致的子集上计算。
# 本项目差异 (study 定稿): "版本" = CLI/模型配置指纹, 非 JEPA 权重版本;
# observed 只来自被选择候选 ⇒ 每条记录携带 selection_bias 自报偏差, 结论
# 必须连同 coverage 一起解读, 不允许脱离 coverage 外推 (:162)。
# 落盘纪律: append-only JSONL; 账本/审计写入失败**不阻断**裁决主流程
# (与 tool_call_audit 同纪律), 失败状态在响应 pair.ledger 里可见。

_PAIR_SCHEMA = 1
_SELECTION_BIAS = (
    "observed feedback only from selected candidates; "
    "conclusions limited to ledger coverage"
)


def _pair_ledger_path() -> Path:
    """账本路径 (调用时读环境变量, 便于测试隔离)."""
    env = os.environ.get("VERIFIER_PAIR_LEDGER", "").strip()
    if env:
        return Path(env)
    return (
        Path(__file__).resolve().parents[2]
        / ".deepcode"
        / "cache"
        / "verifier_pairs.jsonl"
    )


def _model_fingerprint(model: str, criteria: str, n_evaluations: int) -> str:
    """版本 = CLI/模型配置指纹 (RSI-Anything 差异: 非 JEPA 权重版本)."""
    raw = f"{model}|{criteria}|{n_evaluations}|{_UNVERIFIED_MARGIN}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _digest_payload(obj) -> str:
    """参数/载荷摘要 (与 tool_call_audit._digest_params 同格式, 刻意不抽公共层)."""
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return f"{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}:{len(raw)}"


def _append_pair_record(record: dict) -> dict:
    """追加一行 JSONL。失败不阻断主流程, 返回 {ok, path|error}."""
    path = _pair_ledger_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return {"ok": True, "path": str(path)}
    except OSError as e:
        return {"ok": False, "path": str(path), "error": f"{type(e).__name__}: {e}"}


def _load_pair_records() -> list:
    path = _pair_ledger_path()
    if not path.exists():
        return []
    records: list = []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue  # 手改/截断的行不拖垮读取
            if isinstance(obj, dict):
                records.append(obj)
    return records


def _joined_pairs(records: "list | None" = None) -> list:
    """predict ⊕ observe 按 record_id 连接 (首条 observe 生效; 幂等由写端保证)."""
    records = _load_pair_records() if records is None else records
    predicts: dict = {}
    for r in records:
        if r.get("kind") == "predict" and r.get("record_id"):
            predicts[r["record_id"]] = dict(r)
    for r in records:
        if r.get("kind") == "observe":
            p = predicts.get(r.get("record_id"))
            if p is not None and p.get("observed") is None:
                p["observed"] = True
                p["observed_index"] = r.get("observed_index")
                p["observed_note"] = r.get("note", "")
    return list(predicts.values())


def _coverage_snapshot(pairs: "list | None" = None) -> dict:
    pairs = _joined_pairs() if pairs is None else pairs
    n = len(pairs)
    obs = sum(1 for p in pairs if p.get("observed") is True)
    return {
        "n_predict": n,
        "n_observed": obs,
        "coverage": round(obs / n, 4) if n else 0.0,
        "selection_bias": _SELECTION_BIAS,
    }


def _session_id() -> str:
    return os.environ.get("DEEPCODE_SESSION_ID", "default")


# ── tool_call_audit 接线 (首个调用方; 跨 git-excluded 树, fail-open) ──

_auditor_mod = None


def _audit_event(
    tool_name: str,
    params: dict,
    duration_ms: float,
    result_code: str = "ok",
    error: str = "",
) -> None:
    """发一条 ToolCallEvent。fail-open: 审计失败绝不阻断裁决主流程。

    事件与 predict 记录共享 session_id + params_digest (candidates_digest),
    可按 session/时间窗关联, 供 observed 回填溯源。
    """
    global _auditor_mod
    try:
        if _auditor_mod is None:
            mod_path = (
                Path(__file__).resolve().parents[2]
                / "deepcode-engine-mcp"
                / "mcp_servers"
                / "tool_call_audit.py"
            )
            spec = importlib.util.spec_from_file_location("tool_call_audit", mod_path)
            if spec is None or spec.loader is None:
                return
            mod = importlib.util.module_from_spec(spec)
            # 必须先注册再 exec: Python 3.14 dataclasses 在装饰器里查
            # sys.modules[cls.__module__], 未注册直接 AttributeError。
            sys.modules["tool_call_audit"] = mod
            try:
                spec.loader.exec_module(mod)
            except Exception:
                sys.modules.pop("tool_call_audit", None)
                raise
            _auditor_mod = mod
        auditor = _auditor_mod.ToolCallAuditor(
            log_dir=str(_pair_ledger_path().parent),
            session_id=_session_id(),
        )
        auditor.record(
            _auditor_mod.ToolCallEvent(
                tool_name=tool_name,
                params_digest=_digest_payload(params),
                duration_ms=duration_ms,
                result_code=result_code,
                session_id=_session_id(),
                error=error,
            )
        )
    except Exception:  # noqa: S110, BLE001 - best-effort cleanup; nothing actionable to log
        pass  # 审计失败不阻断主流程 (tool_call_audit 自身同纪律)


# ── T2: 版本级三态可靠性 (RSI-Anything §:146-161) ──────────────


def _brier_proxy(observed: list) -> "float | None":
    """Brier 代理: scores 归一化为概率 vs observed one-hot (不可算则 None)."""
    total, n = 0.0, 0
    for p in observed:
        scores = [float(s) for s in (p.get("scores") or [])]
        idx = p.get("observed_index")
        if not scores or not isinstance(idx, int) or not (0 <= idx < len(scores)):
            continue
        s = sum(scores)
        if s <= 0:
            continue
        probs = [x / s for x in scores]
        total += sum(
            (pr - (1.0 if i == idx else 0.0)) ** 2 for i, pr in enumerate(probs)
        )
        n += 1
    return round(total / n, 6) if n else None


def assess_reliability(model_version: str = "", window: int = 0) -> dict:
    """版本级三态可靠性: reliable / unreliable / insufficient。

    指标 = 排序命中率代理 (predicted_index == observed_index) 主判据 +
    Brier 代理 (辅报)。滑动窗口取该版本最近 window 条 predict。
    model_version 为空 ⇒ 取账本最新一条的版本 (即当前生效配置)。

    insufficient ⇒ trigger_adapt=False —— 数据不足**绝不**触发适配
    (RSI-Anything :162 反例, 见 test_verifier_pair_ledger)。
    阈值走环境变量, 调用时读取: VERIFIER_RELIABILITY_MIN_OBSERVED (默认 10) /
    VERIFIER_RELIABILITY_MIN_COVERAGE (默认 0.5) /
    VERIFIER_RELIABILITY_HIT_RATE (默认 0.7) / VERIFIER_RELIABILITY_WINDOW (默认 100) /
    VERIFIER_RELIABILITY_PASSK_K (默认 3, pass^k 分组的最小观测数)。

    pass^k (Anthropic evals, 2026-01): 同一问题 (problem_digest) 观测 ≥ k 条的
    任务组, **全部命中**才算该组通过; pass_k = 通过组 / 合格组。无合格组 ⇒ None
    (证据不足**不报 0**, 防把"没数据"误读成"全错")。仅辅报, 不参与三态判定。
    """
    min_observed = int(os.environ.get("VERIFIER_RELIABILITY_MIN_OBSERVED", "10"))
    min_coverage = float(os.environ.get("VERIFIER_RELIABILITY_MIN_COVERAGE", "0.5"))
    hit_threshold = float(os.environ.get("VERIFIER_RELIABILITY_HIT_RATE", "0.7"))
    window = window or int(os.environ.get("VERIFIER_RELIABILITY_WINDOW", "100"))
    passk_k = max(1, int(os.environ.get("VERIFIER_RELIABILITY_PASSK_K", "3")))

    pairs = _joined_pairs()
    if not model_version:
        model_version = pairs[-1].get("model_version", "") if pairs else ""
    versioned = [p for p in pairs if p.get("model_version") == model_version]
    windowed = versioned[-window:] if window > 0 else versioned
    observed = [p for p in windowed if p.get("observed") is True]

    n_predict, n_obs = len(windowed), len(observed)
    coverage = n_obs / n_predict if n_predict else 0.0
    hits = sum(
        1 for p in observed if p.get("observed_index") == p.get("predicted_index")
    )
    hit_rate = hits / n_obs if n_obs else 0.0
    brier = _brier_proxy(observed)

    # pass^k: 按 problem_digest 分组, 合格组 = 观测 ≥ k 条; 组内全命中才通过。
    groups: dict = {}
    for p in observed:
        digest = p.get("problem_digest")
        if digest:
            groups.setdefault(digest, []).append(p)
    eligible = [g for g in groups.values() if len(g) >= passk_k]
    if eligible:
        passed = sum(
            1
            for g in eligible
            if all(x.get("observed_index") == x.get("predicted_index") for x in g)
        )
        pass_k: float | None = round(passed / len(eligible), 4)
    else:
        pass_k = None

    if n_obs < min_observed or coverage < min_coverage:
        state, trigger = "insufficient", False
    elif hit_rate >= hit_threshold:
        state, trigger = "reliable", False
    else:
        state, trigger = "unreliable", True

    return {
        "state": state,
        "trigger_adapt": trigger,
        "model_version": model_version,
        "window": window,
        "n_predict": n_predict,
        "n_observed": n_obs,
        "coverage": round(coverage, 4),
        "hit_rate": round(hit_rate, 4),
        "brier": brier,
        "pass_k": pass_k,
        "pass_k_k": passk_k,
        "pass_k_groups": len(eligible),
        "thresholds": {
            "min_observed": min_observed,
            "min_coverage": min_coverage,
            "hit_rate": hit_threshold,
            "passk_k": passk_k,
        },
        "selection_bias": _SELECTION_BIAS,
    }


# ── Tools ─────────────────────────────────────────────────────


@mcp.tool()
async def verifier_select(
    problem: str,
    candidates: str,
    criteria: str = "Correctness: Does the solution correctly solve the problem?",
    n_evaluations: int = 4,
    model: str = _DEFAULT_MODEL,
    ground_truth_note: str = "",
    scope_note: str = "",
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
        scope_note: What this evaluation covers / does NOT cover. REQUIRED when
            the verdict ends up unverified (openai/math scope-note discipline):
            an insufficient-evidence verdict must state its bounds so callers
            cannot extrapolate it into a whole-correctness claim.

    Returns:
        JSON with: index (best candidate), scores (per candidate),
        ranking (best-first order), token_usage,
        plus C1 fields: margin, unverified (bool), unverified_reason, scope_note.
        unverified=True ⇒ top1-top2 分差不足, 调用方**不得**据此写经验/提案。
    """
    lv = _get_verifier()

    # Parse candidates JSON
    try:
        candidate_list = json.loads(candidates)
        if not isinstance(candidate_list, list):
            raise TypeError("candidates must be a JSON array")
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

    t0 = time.perf_counter()
    try:
        result = await asyncio.to_thread(_do_select)
    except Exception as exc:
        _audit_event(
            "verifier.select",
            {"candidates": _digest_payload(candidates), "model": model},
            (time.perf_counter() - t0) * 1000,
            result_code="error",
            error=f"{type(exc).__name__}: {exc}",
        )
        raise
    _stats["select_calls"] += 1

    # C1: top1-top2 分差 → unverified 标记 (证据不足 ≠ 结论)
    scores = list(result.scores) if getattr(result, "scores", None) else []
    if len(scores) >= 2:
        top2 = sorted((float(s) for s in scores), reverse=True)[:2]
        select_margin = top2[0] - top2[1]
    else:
        select_margin = 0.0
    unverified, unverified_reason = _decide_unverified(select_margin)

    # P0-A: unverified ⇒ scope_note 必填 (缺失即结构化错误, 不静默放行)
    scope_err = _check_scope_note(scope_note, unverified)
    if scope_err:
        return json.dumps(
            {
                "error": scope_err,
                "unverified": unverified,
                "unverified_reason": unverified_reason,
                "margin": round(select_margin, 5),
            },
            ensure_ascii=False,
        )

    # T1: 追加 (预测,观察) 对的 predict 半边 — 版本归属 + observed 留空
    record_id = uuid.uuid4().hex[:16]
    model_version = _model_fingerprint(model, criteria, n_evaluations)
    candidates_digest = _digest_payload(candidate_list)
    pair_rec = {
        "schema": _PAIR_SCHEMA,
        "kind": "predict",
        "record_id": record_id,
        "ts": datetime.now().isoformat(timespec="seconds"),  # noqa: DTZ005 - wall-clock ledger timestamp; local time is intended
        "session_id": _session_id(),
        "model": model,
        "model_version": model_version,
        "problem_digest": _digest_payload(problem),
        "candidates_digest": candidates_digest,
        "n_candidates": len(candidate_list),
        "predicted_index": int(result.index),
        "ranking": list(result.ranking),
        "scores": [round(float(s), 5) for s in scores],
        "margin": round(select_margin, 5),
        "unverified": unverified,
        "scope_note": (scope_note or "").strip()[:_SCOPE_NOTE_MAX],
        "observed": None,
        "selection_bias": _SELECTION_BIAS,
    }
    ledger_status = _append_pair_record(pair_rec)
    _audit_event(
        "verifier.select",
        {"candidates_digest": candidates_digest, "model": model},
        (time.perf_counter() - t0) * 1000,
        result_code="ok",
    )

    return json.dumps(
        {
            "best_index": result.index,
            "best_candidate": candidate_list[result.index],
            "scores": result.scores,
            "ranking": result.ranking,
            "margin": round(select_margin, 5),
            "unverified": unverified,
            "unverified_reason": unverified_reason,
            "scope_note": (scope_note or "").strip()[:_SCOPE_NOTE_MAX],
            "record_id": record_id,
            "model_version": model_version,
            "ledger": ledger_status,
            "token_usage": lv.token_usage() if hasattr(lv, "token_usage") else {},
            "stats": _stats,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def verifier_observe(
    record_id: str,
    observed_index: int,
    note: str = "",
    source: str = "manual",
) -> str:
    """Backfill the observed outcome for a predict record (T1 pair ledger).

    observed 回填是**人工/后续事件驱动**的: 只有被实际执行/采纳的候选才会有
    观察结果, 因此覆盖率必然是部分的 — 结论必须连同 coverage 解读 (自报偏差)。

    Args:
        record_id: verifier_select 返回的预测记录 id。
        observed_index: 实际被采纳/验证正确的候选下标。
        note: 可选备注 (谁回填、依据什么)。
        source: 回填来源标签 (manual | execution | followup)。

    Returns:
        JSON: ok / record_id / n_predict / n_observed / coverage /
        selection_bias。record_id 不存在 ⇒ ok=False + error。
        幂等: 同一 record_id 重复回填返回 ok=True + dedup=True, 不覆盖首值。
    """
    pairs = _load_pair_records()
    predict = next(
        (
            r
            for r in pairs
            if r.get("record_id") == record_id and r.get("kind") == "predict"
        ),
        None,
    )
    if predict is None:
        return json.dumps(
            {"ok": False, "error": f"unknown record_id: {record_id}"},
            ensure_ascii=False,
        )

    existing = next(
        (
            r
            for r in pairs
            if r.get("record_id") == record_id and r.get("kind") == "observe"
        ),
        None,
    )
    if existing is not None:
        snap = _coverage_snapshot()
        return json.dumps(
            {
                "ok": True,
                "dedup": True,
                "record_id": record_id,
                "observed_index": existing.get("observed_index"),
                **snap,
            },
            ensure_ascii=False,
        )

    obs_rec = {
        "schema": _PAIR_SCHEMA,
        "kind": "observe",
        "record_id": record_id,
        "ts": datetime.now().isoformat(timespec="seconds"),  # noqa: DTZ005 - wall-clock ledger timestamp; local time is intended
        "session_id": _session_id(),
        "observed_index": int(observed_index),
        "source": source,
        "note": note,
    }
    status = _append_pair_record(obs_rec)
    if not status.get("ok"):
        return json.dumps(
            {"ok": False, "error": status.get("error", "ledger append failed")},
            ensure_ascii=False,
        )
    snap = _coverage_snapshot()
    return json.dumps(
        {
            "ok": True,
            "dedup": False,
            "record_id": record_id,
            "observed_index": int(observed_index),
            "ledger": status,
            **snap,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def verifier_reliability(
    model_version: str = "",
    window: int = 0,
) -> str:
    """Version-scoped three-state verifier reliability (T2 pair ledger).

    三态: reliable (hit_rate ≥ 阈值) / unreliable (< 阈值, 触发适配) /
    insufficient (观测数或覆盖不足 — **不触发**适配, 防小样本误判)。

    Args:
        model_version: 限定版本指纹; 空 ⇒ 账本最新一条的版本 (当前生效配置)。
        window: 滑动窗口条数; 0 ⇒ 环境变量 VERIFIER_RELIABILITY_WINDOW (默认 100)。

    Returns:
        JSON: state / trigger_adapt / hit_rate / brier / coverage /
        pass_k (pass^k 全中率; None = 无合格任务组, 不参与三态) / n_observed /
        thresholds / selection_bias。
    """
    return json.dumps(
        assess_reliability(model_version=model_version, window=window),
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
    scope_note: str = "",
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
        scope_note: What this comparison covers / does NOT cover. REQUIRED when
            the verdict ends up unverified (openai/math scope-note discipline).

    Returns:
        JSON with: reward_a, reward_b (floats in [0,1]), winner, token_usage,
        plus C1 fields: margin, unverified (bool), unverified_reason, scope_note.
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

    # P0-A: unverified ⇒ scope_note 必填 (缺失即结构化错误, 不静默放行)
    scope_err = _check_scope_note(scope_note, unverified)
    if scope_err:
        return json.dumps(
            {
                "error": scope_err,
                "unverified": unverified,
                "unverified_reason": unverified_reason,
                "margin": round(abs(reward_a - reward_b), 5),
            },
            ensure_ascii=False,
        )

    return json.dumps(
        {
            "reward_a": round(reward_a, 5),
            "reward_b": round(reward_b, 5),
            "winner": winner,
            "margin": round(abs(reward_a - reward_b), 5),
            "unverified": unverified,
            "unverified_reason": unverified_reason,
            "scope_note": (scope_note or "").strip()[:_SCOPE_NOTE_MAX],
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
            raise TypeError("steps must be a JSON array")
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


# ── #3 Oracle-Audit (arXiv:2610.16067 转化 2026-11-04) ──────────
# 论文教训: 评分 oracle 自己是软件, 要像软件一样被测 —— 七类注入缺陷的
# 审计套件在三个 target 上每类全检出 (54/57 可分离组合), 修复后零误报。
# 本工具把同一套纪律搬到 verifier 自身: 五项 state-integrity invariants
# (台账状态卫生) + 三项 known-answer controls (对 judge 的已知答案探针);
# probes 模式则聚合外部跑出的八项观测审任意 target。论文命名盲点:
# 检查前置条件被缺陷破坏时记 N/A —— N/A/缺项永不当 pass。


def _load_oracle_audit():
    """Load the oracle-audit helper from its package or sibling location."""
    import importlib
    import importlib.util

    try:
        return importlib.import_module("deepcode_security.mcp_servers.oracle_audit")
    except ImportError:
        try:
            return importlib.import_module("oracle_audit")
        except ImportError:
            path = (
                Path(__file__).resolve().parents[2]
                / "deepcode_security"
                / "mcp_servers"
                / "oracle_audit.py"
            )
            spec = importlib.util.spec_from_file_location("oracle_audit", path)
            module = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(module)
            return module


@mcp.tool()
async def verifier_oracle_audit(mode: str = "ledger", probes: str = "") -> str:
    """Oracle-integrity audit (arXiv:2610.16067): five state-integrity
    invariants + three known-answer controls.

    Args:
        mode: "ledger" (default) — INV-1..5 over this verifier's pair ledger, offline.
            "probes"           — aggregate externally-run eight-check observations.
            "controls"         — CTL-1..3 known-answer probes against the judge
                                 (needs llm-verifier + DEEPSEEK_API_KEY).
        probes: JSON object {check_id: "pass"|"fail"|"n/a"|"unresolved"} for
            mode="probes". Missing checks count as unresolved, never as pass.

    Returns:
        JSON with mode, overall verdict (pass | defect_detected | unresolved),
        per-check status/evidence, defect-class verdicts (probes mode) and
        scope notes. "n/a" and missing probes NEVER count as pass; unresolved
        includes insufficient evidence and must not be reported as a pass.
    """
    started = time.perf_counter()
    mode_norm = (mode or "").strip().lower()
    try:
        # 函数内导入: 审计兄弟模块坏了只废本工具, 不废整个 server (fail-open)
        oracle_audit = _load_oracle_audit()

        if mode_norm == "ledger":
            path = _pair_ledger_path()
            lines = (
                path.read_text(encoding="utf-8", errors="replace").splitlines()
                if path.exists()
                else []
            )
            payload = oracle_audit.audit_pair_ledger_state(lines)
        elif mode_norm == "probes":
            try:
                parsed = json.loads(probes or "{}")
            except json.JSONDecodeError as exc:
                payload = {"error": f"invalid probes JSON: {exc}"}
            else:
                payload = oracle_audit.audit_oracle_probes(parsed)
        elif mode_norm == "controls":
            lv = _get_verifier()

            async def _select(problem: str, candidates: list) -> int:
                def _do():
                    return lv.select(
                        problem=problem,
                        candidates=candidates,
                        criteria={
                            "Correctness": (
                                "Does the candidate satisfy the required output?"
                            )
                        },
                        n_evaluations=1,
                        model=_DEFAULT_MODEL,
                        on_error="tie",
                    )

                result = await asyncio.to_thread(_do)
                return int(result.index)

            payload = await oracle_audit.run_known_answer_controls(_select)
        else:
            payload = {
                "error": f"unknown mode {mode!r}: use ledger | probes | controls"
            }
    except Exception as exc:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
        # fail-open (与 _audit_event 同纪律): 审计自身失败不阻断, 但显式 unresolved
        payload = {
            "mode": mode_norm,
            "overall": "unresolved",
            "error": f"{type(exc).__name__}: {exc}",
            "notes": [
                (
                    "audit execution failed — infrastructure error is not "
                    "evidence about the oracle"
                )
            ],
        }
    _audit_event(
        "verifier.oracle_audit",
        {"mode": mode_norm},
        (time.perf_counter() - started) * 1000,
        result_code="error" if "error" in payload else "ok",
    )
    return json.dumps(payload, ensure_ascii=False, indent=2)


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
        except Exception:  # noqa: S110, BLE001 - best-effort cleanup; nothing actionable to log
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
