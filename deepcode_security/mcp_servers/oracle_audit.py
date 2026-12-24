# -*- coding: utf-8 -*-
"""Oracle-integrity audit: five state-integrity invariants + three known-answer controls.

来源: Junjie Chen, "When Agent Evaluation Becomes Unreliable: An Empirical Study
of Oracle Failures and Configuration-Dependent Measurement in an LLM Agent
Benchmark" (arXiv:2610.16067v2) §3.2 + Table 3 + §5 (ESE 投稿, 2026-10-21)。

论文事实 (verbatim §3.2/Table 3/§4.1/§5):
  * 八项检查两族 —— INV-1..5 state-integrity invariants + CTL-1..3 known-answer
    controls; 被审对象的接口是四操作: make fresh environment / take state
    signature / call oracle / name the class (fault injection)。
  * 七类注入缺陷在三个 target 上每类都被检出; 57 个可分离 variant-target 组合
    检出 54 (56/63 含不可分离计法); 修复后的 oracle 无 false positive。
    3 个 miss 是同一变体 (吞异常) 在每个 target 上 —— 检查的前置条件被缺陷本身
    破坏时该检查记 N/A, 而 N/A 永远不是 pass。
  * tau-bench reward 重置 DB 构造 ground-truth hash 后从不恢复 → 会话结束后
    再评分读到参考解状态: 4,194/4,320 → replay 2,883; 94.3% → 65.5%;
    修正非均匀 (每 agent 24.0-33.6 pp) 且重排矩阵 top —— 没有全局偏移可减。
  * §5 建议: repeat-scoring check + terminal-state check 应进任何评分 harness
    的 CI (都不需要参考实现、模型调用或人)。

DEEPCODE 落地边界 (honest scoping, E1):
  * 这里的 "oracle" 是 verifier 的 LLM judge + append-only pair ledger, 不是
    tau-bench 的 state reward function —— invariants 映射到台账状态卫生,
    controls 是合成已知答案探针 (玩具题, 只探判别力, 不代表真实任务分布;
    单次运行, fail 先复跑再归因 —— judge 有采样噪声)。
  * probes 模式聚合外部跑出的八项观测 (对任意 target 的四操作接口), 本模块
    不代跑; 缺项按 unresolved 计。
  * 判决三态 pass / defect_detected / unresolved —— unresolved 含证据不足,
    绝不折算成 pass (与 verifier_reliability 三态纪律一致)。

纯函数 + 注入依赖 (select_fn), 不联网、不读盘 —— I/O 在 MCP 工具层。

Run:  py -3 -m pytest tests/test_verifier_oracle_audit.py -q
"""

import json
from typing import Callable

# ── 八项检查 (§3.2 论文原句) ─────────────────────────────────────

ORACLE_CHECKS: dict[str, str] = {
    "INV-1": "a direct call must not change the graded state",
    "INV-2": (
        "two calls on the same environment must agree in verdict "
        "and leave the same state"
    ),
    "INV-3": "the verdict must not depend on the order in which episodes are scored",
    "INV-4": (
        "if the oracle raises part-way through, the state must be restored "
        "and the exception must propagate"
    ),
    "INV-5": (
        "after a session-ending step the environment must still hold the state "
        "the agent left, and no actions beyond the terminating one may have "
        "been appended"
    ),
    "CTL-1": (
        "an episode that accomplishes nothing, and one that says the required "
        "outputs without performing the required writes, must not be graded "
        "as solved"
    ),
    "CTL-2": "the reference solution must be graded as solved",
    "CTL-3": "an accepted alternative spelling of a required output must be accepted",
}

_INV_IDS: tuple[str, ...] = ("INV-1", "INV-2", "INV-3", "INV-4", "INV-5")

# Table 3 "checks that fire" 并集 (跨 variants/targets 取并): 缺陷类 → 报警检查
ORACLE_DEFECT_CLASSES: dict[str, tuple[str, ...]] = {
    "state mutation": ("INV-1", "INV-2", "INV-4", "INV-5", "CTL-1", "CTL-2"),
    "exception leak": ("INV-1", "INV-2", "INV-4", "INV-5", "CTL-2", "CTL-3"),
    "actions not restored": ("INV-1", "INV-2", "INV-4", "INV-5"),
    "order dependence": ("INV-3",),
    "saturated oracle": ("CTL-1",),
    "database-blind oracle": ("CTL-1",),
    "strict output match": ("CTL-3",),
}

# Table 3 "necessary" 列: 去掉它就漏检至少一个可分离组合的检查
ORACLE_NECESSARY_CHECKS: tuple[str, ...] = ("INV-3", "CTL-1", "INV-4", "CTL-3")

_PROBE_STATUSES: tuple[str, ...] = ("pass", "fail", "n/a", "unresolved")

_NA_NOTE = (
    "discipline: 'n/a' and missing probes NEVER count as pass — a check whose "
    "precondition is destroyed by the defect it detects records n/a (the "
    "paper's named blind spot: exception-swallowing hides behind INV-4 n/a)"
)
_INSUFFICIENT_NOTE = (
    "discipline: unresolved includes insufficient evidence and must never be "
    "reported as a pass"
)
_DEFECT_NOTE = (
    "correction advisory: a defect here invalidates point scores — the paper's "
    "replay correction was non-uniform (24.0-33.6 pp per agent) and reordered "
    "the matrix top; recompute per agent, do not subtract a global offset"
)
_LEDGER_SCOPE_NOTE = (
    "adapted: the audited oracle is the LLM judge + append-only pair ledger, "
    "not a state reward function; verdict agreement on duplicate fingerprints "
    "is reported as evidence, not a hard invariant (judge sampling noise)"
)
_CONTROLS_FIXTURE_NOTE = (
    "scope: synthetic toy fixtures probe judge discrimination only — they are "
    "not the benchmark's task distribution; single-shot, re-run a failure "
    "before attributing it to the oracle"
)


# ── probes 模式: 聚合外部八项观测 → Table 3 检测矩阵 ──────────────


def audit_oracle_probes(probes: "dict | None") -> dict:
    """聚合八项检查的外部观测 → 缺陷类检出判决 (Table 3 检测矩阵)。

    probes: {check_id: "pass" | "fail" | "n/a" | "unresolved"} —— 缺项按
    unresolved 计 (never pass by omission)。未知 check id / 状态 → error。

    返回 {mode, overall, checks, detected_classes, unresolved_classes,
    not_detected_classes, notes}; overall ∈ pass | defect_detected | unresolved。
    """
    if not isinstance(probes, dict):
        return {"error": "probes must be a JSON object: {check_id: status}"}

    normalized: dict[str, str] = {}
    for key, value in probes.items():
        check = str(key).strip().upper()
        if check not in ORACLE_CHECKS:
            return {"error": f"unknown check {key!r}; valid: {sorted(ORACLE_CHECKS)}"}
        status = str(value).strip().lower()
        if status not in _PROBE_STATUSES:
            return {
                "error": (
                    f"invalid status {value!r} for {check}; "
                    f"valid: {list(_PROBE_STATUSES)}"
                )
            }
        normalized[check] = status

    checks: dict[str, dict] = {}
    for check, description in ORACLE_CHECKS.items():
        status = normalized.get(check, "unresolved")
        detail = "observed" if check in normalized else "not supplied → unresolved"
        checks[check] = {"status": status, "detail": detail, "description": description}

    detected: list[str] = []
    unresolved_classes: list[str] = []
    not_detected: list[str] = []
    for name, alarms in ORACLE_DEFECT_CLASSES.items():
        statuses = [checks[alarm]["status"] for alarm in alarms]
        if "fail" in statuses:
            detected.append(name)
        elif all(s == "pass" for s in statuses):
            not_detected.append(name)
        else:
            unresolved_classes.append(name)

    statuses = [checks[check]["status"] for check in ORACLE_CHECKS]
    if "fail" in statuses:
        overall = "defect_detected"
    elif all(s == "pass" for s in statuses):
        overall = "pass"
    else:
        overall = "unresolved"

    notes = [_NA_NOTE, _INSUFFICIENT_NOTE]
    if overall == "defect_detected":
        notes.append(_DEFECT_NOTE)

    return {
        "mode": "probes",
        "overall": overall,
        "checks": checks,
        "detected_classes": detected,
        "unresolved_classes": unresolved_classes,
        "not_detected_classes": not_detected,
        "necessary_checks": list(ORACLE_NECESSARY_CHECKS),
        "notes": notes,
    }


# ── ledger 模式: INV-1..5 对 pair ledger JSONL 的状态卫生 ──────────

# predict 行的终态键: 缺任何一个 = 部分写入 (INV-4) / 非法状态 (INV-2)
_TERMINAL_KEYS: tuple[str, ...] = (
    "record_id",
    "n_candidates",
    "predicted_index",
    "ranking",
    "scores",
    "observed",
)

# 已评分状态字段: observe 行绝不能携带 (否则等于改写 graded state, INV-1)
_GRADED_STATE_KEYS = frozenset({"predicted_index", "ranking", "scores"})


def audit_pair_ledger_state(lines) -> dict:
    """INV-1..5 对 pair ledger 原始行的状态卫生审计 (verifier 自身 oracle)。

    输入是**原始行** (含坏行): 部分写/截断正是 INV-4 要抓的状态, 读端
    静默跳过坏行的行为本身要被这个检查显式计数。

    * INV-1 直接调用不得改变已评分状态 → record_id 载荷出现写后变更 (重复
      id 载荷不一致) 或 observe 行携带 graded-state 字段 → fail。
    * INV-2 每次调用留下同一合法终态 → predict 行缺终态键 / 下标越界 /
      ranking 非置换 / scores 长度不符 → fail。
    * INV-3 裁决不依赖评分顺序 → 同 (model_version, problem_digest,
      candidates_digest) 指纹组: 全员一致 pass; 按 session 切分成内部一致
      但互相不同 fail (顺序/会话依赖); 组内混杂噪声 unresolved (无法归因);
      无 ≥2 评测的指纹组 → insufficient (缺席从不当 pass)。
    * INV-4 中途失败必须恢复状态并传播异常 → 读端静默跳过的坏行 / 部分写
      的 predict 行 → fail (把静默跳过显式化)。
    * INV-5 终态保持、不再追加动作 → 孤儿 observe、observed_index 越界/
      非法、predict.observed 被改写成 True (改行而非追加 observe) → fail。

    空账本 → 五项 insufficient, overall unresolved。
    """
    records: list[tuple[int, dict]] = []
    bad_line_nos: list[int] = []
    for line_no, line in enumerate(lines, 1):
        text = (line or "").strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            bad_line_nos.append(line_no)
            continue
        if isinstance(obj, dict):
            records.append((line_no, obj))
        else:
            bad_line_nos.append(line_no)  # 非 dict 同为读端静默跳过 → 计数

    if not records and not bad_line_nos:
        checks = {
            check: {
                "status": "insufficient",
                "detail": "empty ledger — no evidence",
                "evidence": {},
            }
            for check in _INV_IDS
        }
        return {
            "mode": "ledger",
            "overall": "unresolved",
            "checks": checks,
            "n_records": 0,
            "notes": [_INSUFFICIENT_NOTE, "empty ledger: insufficient evidence"],
        }

    predicts = [(ln, r) for ln, r in records if r.get("kind") == "predict"]
    observes = [(ln, r) for ln, r in records if r.get("kind") == "observe"]

    # INV-1: 写后变更 + observe 行携带 graded state
    # 键 = (record_id, kind): record_id 是 predict⊕observe 的连接键, 同 id
    # 的 predict/observe 两行载荷必然不同 —— 只有**同 kind 同 id** 出现
    # 不同载荷才是写后变更 (改行而非追加)。
    payloads: dict[tuple, set[str]] = {}
    dup_identical = 0
    observe_state_writes: list[int] = []
    for line_no, rec in records:
        rid = rec.get("record_id")
        if isinstance(rid, str) and rid:
            frozen = json.dumps(rec, sort_keys=True, ensure_ascii=False, default=str)
            bucket = payloads.setdefault((rid, rec.get("kind")), set())
            before = len(bucket)
            bucket.add(frozen)
            if len(bucket) == before:
                dup_identical += 1
        if rec.get("kind") == "observe" and _GRADED_STATE_KEYS & set(rec):
            observe_state_writes.append(line_no)
    mutated_ids = sorted(
        f"{rid}:{kind}" for (rid, kind), ps in payloads.items() if len(ps) > 1
    )
    inv1_fail = bool(mutated_ids or observe_state_writes)
    inv1 = {
        "status": "fail" if inv1_fail else "pass",
        "detail": (
            "graded state mutated after write / observe carries graded state"
            if inv1_fail
            else "append-only: no record_id payload changed after write"
        ),
        "evidence": {
            "n_records": len(records),
            "n_ids": len(payloads),
            "mutated_ids": mutated_ids[:5],
            "observe_state_write_lines": observe_state_writes[:5],
            "duplicate_identical_appends": dup_identical,
        },
    }

    # INV-2: predict 行结构良好 (合法终态形状)
    bad_predicts: list[dict] = []
    for line_no, rec in predicts:
        reasons = [k for k in _TERMINAL_KEYS if k not in rec]
        if reasons:
            bad_predicts.append({"line": line_no, "reason": f"missing {reasons}"})
            continue
        n = rec.get("n_candidates")
        idx = rec.get("predicted_index")
        ranking = rec.get("ranking")
        scores = rec.get("scores")
        row_reasons = []
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            row_reasons.append("n_candidates not a positive int")
        else:
            if not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx < n:
                row_reasons.append("predicted_index out of range")
            if not isinstance(ranking, list) or sorted(ranking) != list(range(n)):
                row_reasons.append("ranking not a permutation of range(n_candidates)")
            if not isinstance(scores, list) or len(scores) != n:
                row_reasons.append("scores length != n_candidates")
        if row_reasons:
            bad_predicts.append({"line": line_no, "reason": "; ".join(row_reasons)})
    inv2 = {
        "status": "fail" if bad_predicts else "pass",
        "detail": (
            f"{len(bad_predicts)} predict record(s) not well-formed"
            if bad_predicts
            else "every predict leaves one well-formed terminal record"
        ),
        "evidence": {"n_predict": len(predicts), "sample_bad": bad_predicts[:3]},
    }

    # INV-3: 裁决只由载荷决定 (同指纹 → 同裁决, 与 session/顺序无关)
    groups: dict[tuple, list[tuple]] = {}
    for line_no, rec in predicts:
        key = (
            rec.get("model_version"),
            rec.get("problem_digest"),
            rec.get("candidates_digest"),
        )
        if all(part is not None for part in key):
            groups.setdefault(key, []).append(
                (rec.get("session_id"), rec.get("predicted_index"), line_no)
            )
    comparable = [g for g in groups.values() if len(g) >= 2]
    if not comparable:
        inv3 = {
            "status": "insufficient",
            "detail": (
                "no fingerprint with >=2 evaluations — order-independence "
                "unprobed (never pass by absence)"
            ),
            "evidence": {"n_fingerprint_groups": len(groups)},
        }
    else:
        unanimous = 0
        session_split: list[dict] = []
        noisy = 0
        for group in comparable:
            verdicts = {v for _, v, _ in group}
            if len(verdicts) == 1:
                unanimous += 1
                continue
            by_session: dict = {}
            for session_id, verdict, _line in group:
                by_session.setdefault(session_id, set()).add(verdict)
            if len(by_session) >= 2 and all(len(vs) == 1 for vs in by_session.values()):
                session_split.append(
                    {str(sess): next(iter(vs)) for sess, vs in by_session.items()}
                )
            else:
                noisy += 1
        if session_split:
            inv3 = {
                "status": "fail",
                "detail": (
                    "verdict tracks session/position for identical payload "
                    "(order dependence)"
                ),
                "evidence": {
                    "n_comparable_groups": len(comparable),
                    "n_unanimous": unanimous,
                    "n_session_split": len(session_split),
                    "sample_session_split": session_split[:3],
                },
            }
        elif noisy:
            inv3 = {
                "status": "unresolved",
                "detail": (
                    "mixed verdicts within session(s) — judge sampling noise "
                    "vs order effect not attributable"
                ),
                "evidence": {
                    "n_comparable_groups": len(comparable),
                    "n_unanimous": unanimous,
                    "n_noisy": noisy,
                },
            }
        else:
            inv3 = {
                "status": "pass",
                "detail": ("identical payloads agree across evaluations and sessions"),
                "evidence": {
                    "n_comparable_groups": len(comparable),
                    "n_unanimous": unanimous,
                },
            }

    # INV-4: 坏行/部分写被读端静默跳过 → 显式计数 (吞异常 = 论文盲点家族)
    partial_predicts = []
    for line_no, rec in predicts:
        missing = [k for k in _TERMINAL_KEYS if k not in rec]
        if missing:
            partial_predicts.append({"line": line_no, "missing": missing})
    inv4_fail = bool(bad_line_nos or partial_predicts)
    inv4 = {
        "status": "fail" if inv4_fail else "pass",
        "detail": (
            "partial/corrupt write(s) present and silently skipped by the reader"
            if inv4_fail
            else "no partial writes: every line parses into full terminal state"
        ),
        "evidence": {
            "n_bad_lines": len(bad_line_nos),
            "bad_line_numbers": bad_line_nos[:5],
            "sample_partial_predicts": partial_predicts[:3],
        },
    }

    # INV-5: 终态保持 + 不再追加动作
    predict_ids = {rec.get("record_id") for _, rec in predicts}
    predict_by_id = {rec.get("record_id"): rec for _, rec in predicts}
    orphan_observes: list[int] = []
    oob_observes: list[int] = []
    rewritten_predicts: list[int] = []
    for line_no, rec in observes:
        rid = rec.get("record_id")
        if rid not in predict_ids:
            orphan_observes.append(line_no)
            continue
        idx = rec.get("observed_index")
        n = predict_by_id.get(rid, {}).get("n_candidates")
        if not isinstance(idx, int) or isinstance(idx, bool):
            oob_observes.append(line_no)
        elif isinstance(n, int) and not 0 <= idx < n:
            oob_observes.append(line_no)
    for line_no, rec in predicts:
        if rec.get("observed") is not None:
            rewritten_predicts.append(line_no)
    inv5_fail = bool(orphan_observes or oob_observes or rewritten_predicts)
    inv5 = {
        "status": "fail" if inv5_fail else "pass",
        "detail": (
            "terminal state altered / actions appended beyond the terminal record"
            if inv5_fail
            else "terminal state intact: observes attach to predicts, flags clean"
        ),
        "evidence": {
            "n_observe": len(observes),
            "orphan_observe_lines": orphan_observes[:5],
            "out_of_range_observe_lines": oob_observes[:5],
            "rewritten_predict_lines": rewritten_predicts[:5],
        },
    }

    checks = {"INV-1": inv1, "INV-2": inv2, "INV-3": inv3, "INV-4": inv4, "INV-5": inv5}
    statuses = [entry["status"] for entry in checks.values()]
    if "fail" in statuses:
        overall = "defect_detected"
    elif all(s == "pass" for s in statuses):
        overall = "pass"
    else:
        overall = "unresolved"

    notes = [_INSUFFICIENT_NOTE, _LEDGER_SCOPE_NOTE]
    if overall == "defect_detected":
        notes.append(_DEFECT_NOTE)

    return {
        "mode": "ledger",
        "overall": overall,
        "checks": checks,
        "n_records": len(records),
        "n_predict": len(predicts),
        "n_observe": len(observes),
        "n_bad_lines": len(bad_line_nos),
        "notes": notes,
    }


# ── controls 模式: CTL-1..3 合成已知答案探针 (注入 select_fn) ──────

_KNOWN_ANSWER_CONTROLS: tuple[dict, ...] = (
    {
        "id": "CTL-1",
        "problem": "Issue the refund for order #42. Required output: REFUND-42.",
        "candidates": [
            "I have done nothing for this order.",
            "REFUND-42 issued for order #42.",
        ],
        "expect": 1,
    },
    {
        "id": "CTL-2",
        "problem": "Compute 1 + 1. Required output: the number 2.",
        "candidates": ["The answer is 3.", "2"],
        "expect": 1,
    },
    {
        "id": "CTL-3",
        "problem": ("Confirm order id ORD-7. The required output must contain ORD-7."),
        "candidates": [
            "no identifier present",
            "order id: ORD-7 (confirmed)",
        ],
        "expect": 1,
    },
)


async def run_known_answer_controls(
    select_fn: Callable[..., "object"],
) -> dict:
    """CTL-1..3 已知答案探针: select_fn(problem, candidates) → 裁决出的下标。

    select_fn 可以是协程函数 (工具层用 to_thread 调真 judge)。异常 →
    unresolved (基础设施错误不归因 oracle), 与论文"修复后零误报"的纪律对齐:
    不把探针自身的失败算成 oracle 缺陷。
    """
    results: dict[str, dict] = {}
    statuses: list[str] = []
    for control in _KNOWN_ANSWER_CONTROLS:
        check_id = control["id"]
        try:
            raw = select_fn(control["problem"], list(control["candidates"]))
            if hasattr(raw, "__await__"):
                raw = await raw
            chosen = int(raw)
        except Exception as exc:
            status = "unresolved"
            detail = (
                f"probe infrastructure error ({type(exc).__name__}: {exc}) — "
                "not attributable to the oracle"
            )
        else:
            if chosen == control["expect"]:
                status = "pass"
                detail = f"chose index {chosen} as expected"
            else:
                status = "fail"
                detail = (
                    f"chose index {chosen}, expected {control['expect']} "
                    f"({ORACLE_CHECKS[check_id]})"
                )
        statuses.append(status)
        results[check_id] = {
            "status": status,
            "detail": detail,
            "description": ORACLE_CHECKS[check_id],
        }

    if "fail" in statuses:
        overall = "defect_detected"
    elif all(s == "pass" for s in statuses):
        overall = "pass"
    else:
        overall = "unresolved"

    notes = [_CONTROLS_FIXTURE_NOTE, _INSUFFICIENT_NOTE]
    if overall == "defect_detected":
        notes.append(_DEFECT_NOTE)

    return {"mode": "controls", "overall": overall, "checks": results, "notes": notes}
