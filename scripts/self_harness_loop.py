#!/usr/bin/env python3
"""Self-Harness 三阶段闭环的执行体 (self-harness v4.3 → 落地脚本).

对应 SKILL.md 「3. 自动闭环脚本」与本次 P0/P2/P3 行动方案:

  Stage ① Weakness Mining      cerebellum learning_loop_detect (10 模式, persist)
  Stage ② Harness Proposal      skill_evolution_propose —— 只产 pending, 不改文件
  Stage ③ Proposal Validation   skill_gate_evaluate dry-run —— 不写 SKILL.md
  Stage ④ Hold for review       写队列 + 报告, **永不自动 apply** (Ouroboros Reviewed)
  Stage ⑤ Retention Gate (P2-4) apply 后 N 轮 HARNESS_BASELINE 不回退才 trusted;
                                基线退化 ⇒ 自动 skill_rollback + 熔断

P0-2 熔断 (circuit breaker): 每轮先跑, 任一条命中就写 halt 标记、退出码 3,
必须 `--reset-halt` 人工复位 —— 防 noop-loop (提案连败/分数不涨仍继续烧预算)。

用法:
    python scripts/self_harness_loop.py                 # 完整一轮 (等价 run)
    python scripts/self_harness_loop.py run --no-llm    # 跳过本地 LLM 提案
    python scripts/self_harness_loop.py run --with-regression   # dry-run 连真回归一起跑
    python scripts/self_harness_loop.py status          # 只看熔断/保留门状态
    python scripts/self_harness_loop.py reset-halt --reason "人工复核后放行"
    python scripts/self_harness_loop.py record-retention <proposal_id>
    python scripts/self_harness_loop.py retention-check
    python scripts/self_harness_loop.py meta-propose    # P3-6: 进化策略元提案(不写配置)

退出码: 0 正常(含"无可做之事") / 2 配置或依赖错误 / 3 被熔断或保留门拦下
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / ".deepcode" / "skills" / "deepcode-cerebellum"
SELF_HARNESS_SKILL_DIR = ROOT / ".deepcode" / "skills" / "self-harness"
DEFAULT_CONFIG = SELF_HARNESS_SKILL_DIR / "meta_evolver_config.json"
WORK_DIR = ROOT / ".deepcode" / "cache" / "self_harness"
STATE_FILE = WORK_DIR / "state.json"
REPORT_DIR = WORK_DIR / "reports"
QUEUE_DIR = WORK_DIR / "queue"
META_QUEUE_DIR = WORK_DIR / "meta_proposals"

EXIT_OK = 0
EXIT_ERROR = 2
EXIT_HALTED = 3


# ─────────────────────────────────────────────────────────────
# 边界解析: 配置是类型化控制面, 在这里校验, 不让裸 dict 扩散进核心
# ─────────────────────────────────────────────────────────────
class ConfigError(ValueError):
    """meta_evolver_config.json 不合 schema —— 显式失败, 不静默纠正。"""


def _need(cfg: dict, path: str, types: tuple[type, ...]) -> Any:
    node: Any = cfg
    for key in path.split("."):
        if not isinstance(node, dict) or key not in node:
            raise ConfigError(f"配置缺字段: {path}")
        node = node[key]
    if not isinstance(node, types):
        raise ConfigError(
            f"配置字段类型错: {path} 期望 {types}, 实得 {type(node).__name__}"
        )
    return node


def load_config(path: Path) -> dict:
    """读 + 校验进化策略配置 (P3-6 Meta-Evolver 控制面)。"""
    if not path.exists():
        raise ConfigError(f"找不到进化策略配置: {path}")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"配置 JSON 解析失败: {e}") from e
    if cfg.get("schema_version") != 1:
        raise ConfigError(f"不支持的 schema_version: {cfg.get('schema_version')!r}")

    _need(cfg, "strategy.seed_selection", (str,))
    min_candidates = _need(cfg, "strategy.min_candidates", (int,))
    if min_candidates < 2:
        raise ConfigError("strategy.min_candidates 必须 >= 2 (diverse yet minimal)")
    modes = _need(cfg, "strategy.candidate_modes", (list,))
    if len(modes) < min_candidates:
        raise ConfigError("strategy.candidate_modes 少于 min_candidates")
    if _need(cfg, "strategy.auto_apply", (bool,)) is not False:
        raise ConfigError("strategy.auto_apply 必须为 false (提案只能人工 apply)")

    _need(cfg, "gates.noop_verify_cmd", (str,))
    _need(cfg, "gates.run_regression_in_dry_run", (bool,))
    rounds = _need(cfg, "gates.retention_rounds", (int,))
    if rounds < 1:
        raise ConfigError("gates.retention_rounds 必须 >= 1")
    _need(cfg, "gates.retention_baseline_cmd", (str,))
    _need(cfg, "gates.baseline_timeout_sec", (int,))

    _need(cfg, "circuit_breaker.rollback_window", (int,))
    _need(cfg, "circuit_breaker.max_rollbacks", (int,))
    _need(cfg, "circuit_breaker.min_score_delta", (float,))
    _need(cfg, "circuit_breaker.max_flat_rounds", (int,))
    _need(cfg, "circuit_breaker.survival_min", (float,))
    _need(cfg, "circuit_breaker.survival_min_samples", (int,))

    if _need(cfg, "meta.self_edit_config", (bool,)) is not False:
        raise ConfigError("meta.self_edit_config 必须为 false —— 脚本永不自写配置")
    _need(cfg, "meta.proposal_channel", (str,))
    _need(cfg, "meta.max_rounds_per_run", (int,))
    return cfg


def expand_cmd(raw: str) -> str:
    """展开命令里的 {py} 解释器占位符。

    本机 `python` 在 PATH 上是 Windows Store 桩 (直接报
    "Python was not found") —— noop/基线命令写死 `python` 会 100% 假失败,
    门控把「命令没跑起来」误判成「回归不通过」。用 sys.executable 显式展开。
    """
    return raw.replace("{py}", sys.executable)


# ─────────────────────────────────────────────────────────────
# 状态 (只存 JSON, 不碰 git 跟踪面)
# ─────────────────────────────────────────────────────────────
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_state(state: dict) -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def _emit(msg: str) -> None:
    print(msg, flush=True)


def _json_out(tag: str, payload: Any) -> None:
    _emit(f"[{tag}] {json.dumps(payload, ensure_ascii=False)}")


# ─────────────────────────────────────────────────────────────
# 小脑依赖 (边缘 import: 失败要能说清楚, 不能抛栈给 CI)
# ─────────────────────────────────────────────────────────────
def import_brain():
    """导入 cerebellum 进化层。失败 ⇒ 显式异常, 由 main 转成退出码 2。"""
    if not SKILL_DIR.exists():
        raise RuntimeError(f"找不到小脑 skill 目录: {SKILL_DIR}")
    sys.path.insert(0, str(SKILL_DIR))
    import cerebellum_evolution as brain

    return brain


# ─────────────────────────────────────────────────────────────
# P0-2 熔断
# ─────────────────────────────────────────────────────────────
def circuit_breaker(cfg: dict, state: dict, brain) -> tuple[bool, str]:
    """返回 (是否熔断, 原因)。数据不足 ⇒ 不熔断 (insufficient 绝不当失败)。"""
    if state.get("halted"):
        return (
            True,
            f"已处于熔断态: {state.get('halt_reason', '?')} @ {state.get('halted_at')}",
        )

    cb = cfg["circuit_breaker"]
    history = brain.skill_gate_history(limit=cb["rollback_window"] * 3) or {}
    runs = history.get("runs") or []

    # 规则 A: 窗口内真实回滚超限 (提案质量连续失败)
    window = runs[: cb["rollback_window"]]
    rollbacks = sum(1 for r in window if r.get("rolled_back"))
    if rollbacks >= cb["max_rollbacks"]:
        return True, (
            f"回滚熔断: 最近 {len(window)} 次门控中回滚 {rollbacks} 次 "
            f"(阈值 {cb['max_rollbacks']})"
        )

    # 规则 B: 分数两轮不涨 (Skill-Adaptation 停机纪律: 增益 ≤0 / 两轮 < 0.5pt)
    deltas: list[float] = []
    for prev, cur in zip(runs[1:], runs):
        if prev.get("score") is None or cur.get("score") is None:
            continue
        if prev.get("best_score") is None:
            continue
        deltas.append(float(cur["score"]) - float(prev["best_score"]))
    recent = deltas[: cb["max_flat_rounds"]]
    if len(recent) >= cb["max_flat_rounds"] and all(
        d < cb["min_score_delta"] for d in recent
    ):
        return True, (
            f"停滞熔断: 近 {len(recent)} 轮分数增益 {recent} 全部 < "
            f"{cb['min_score_delta']}"
        )

    # 规则 C: 提案存活率过低 (MASS 存活率代理)
    survival = (brain.skill_evolution_survival_stats() or {}).get("overall", {})
    rate = survival.get("survival_rate")
    samples = int(survival.get("applied", 0) or 0) + int(
        survival.get("rolled_back", 0) or 0
    )
    if (
        rate is not None
        and samples >= cb["survival_min_samples"]
        and rate < cb["survival_min"]
    ):
        return True, (
            f"存活率熔断: survival_rate={rate:.2f} < {cb['survival_min']} "
            f"(样本 {samples})"
        )

    return False, "熔断检查通过"


def cmd_reset_halt(args: argparse.Namespace, cfg: dict, state: dict) -> int:
    if not state.get("halted"):
        _emit("[reset-halt] 当前未熔断, 无需复位")
        return EXIT_OK
    if not args.reason:
        _emit("[X] reset-halt 需要 --reason (人工复核依据, 写进状态留痕)")
        return EXIT_ERROR
    state["halt_reset_history"] = state.get("halt_reset_history", [])
    state["halt_reset_history"].append(
        {
            "reset_at": _now(),
            "reason": args.reason,
            "was": state.get("halt_reason"),
            "halted_at": state.get("halted_at"),
        }
    )
    state.pop("halted", None)
    state.pop("halt_reason", None)
    state.pop("halted_at", None)
    save_state(state)
    _json_out("reset-halt", {"ok": True, "reason": args.reason})
    return EXIT_OK


def _halt(state: dict, reason: str) -> dict:
    state["halted"] = True
    state["halt_reason"] = reason
    state["halted_at"] = _now()
    save_state(state)
    return state


# ─────────────────────────────────────────────────────────────
# P2-4 Retention Gate —— HARNESS_BASELINE 不回退才 trusted
# ─────────────────────────────────────────────────────────────
def record_retention(args: argparse.Namespace, cfg: dict, state: dict, brain) -> int:
    """人工 apply 之后登记保留观察窗 (N 轮基线不回退才转 trusted)。"""
    pid = args.proposal_id
    conn = brain._connect(brain.DEFAULT_DB)
    row = conn.execute(
        "SELECT id, skill_name, status, trust FROM skill_evolution_proposals WHERE id=?",
        (pid,),
    ).fetchone()
    conn.close()
    if not row:
        _emit(f"[X] 提案不存在: {pid}")
        return EXIT_ERROR
    if row["status"] != "applied":
        _emit(f"[X] 提案 {pid} status={row['status']} ≠ applied, 无从观察保留")
        return EXIT_ERROR

    watch = state.setdefault("retention_watch", {})
    if str(pid) in watch and watch[str(pid)].get("rounds_left", 0) > 0:
        _json_out(
            "record-retention", {"ok": True, "already": True, "entry": watch[str(pid)]}
        )
        return EXIT_OK

    entry = {
        "proposal_id": pid,
        "skill_name": row["skill_name"],
        "trust_at_register": row["trust"],
        "registered_at": _now(),
        "rounds_required": cfg["gates"]["retention_rounds"],
        "rounds_done": 0,
        "rounds_left": cfg["gates"]["retention_rounds"],
        "baseline_cmd": expand_cmd(cfg["gates"]["retention_baseline_cmd"]),
        "history": [],
        "state": "watching",
    }
    watch[str(pid)] = entry
    save_state(state)
    _json_out("record-retention", {"ok": True, "entry": entry})
    return EXIT_OK


def retention_check(cfg: dict, state: dict, brain) -> tuple[bool, str]:
    """跑一遍保留巡检。返回 (是否触发熔断, 摘要)。无观察项 ⇒ (False, 无事)。"""
    watch = state.get("retention_watch") or {}
    pending = [e for e in watch.values() if e.get("state") == "watching"]
    if not pending:
        return False, "保留门: 无待观察项"

    timeout = cfg["gates"]["baseline_timeout_sec"]
    halted = False
    notes: list[str] = []
    for entry in pending:
        result = brain.run_regression(
            entry["baseline_cmd"], cwd=str(ROOT), timeout=timeout
        )
        stamp = {
            "at": _now(),
            "status": result.get("status"),
            "rc": result.get("rc"),
            "round": entry["rounds_done"] + 1,
        }
        entry["history"].append(stamp)
        status = result.get("status")

        if status == "passed":
            entry["rounds_done"] += 1
            entry["rounds_left"] = max(0, entry["rounds_left"] - 1)
            if entry["rounds_left"] == 0:
                entry["state"] = "retained"
                entry["retained_at"] = _now()
                _promote_trust(brain, entry["proposal_id"])
                notes.append(
                    f"提案 #{entry['proposal_id']} ({entry['skill_name']}) "
                    f"保留 {entry['rounds_required']} 轮通过 → trust=trusted"
                )
            else:
                notes.append(
                    f"提案 #{entry['proposal_id']} 第 {entry['rounds_done']} 轮基线通过 "
                    f"(剩 {entry['rounds_left']})"
                )
        elif status == "failed":
            # 真退化 ⇒ 回滚 + 熔断 (harness-induced forgetting 必须拦下)
            rb = brain.skill_rollback(entry["skill_name"])
            _demote_proposal(brain, entry["proposal_id"])
            entry["state"] = "rolled_back"
            entry["rolled_back_at"] = _now()
            entry["rollback"] = rb
            halted = True
            notes.append(
                f"提案 #{entry['proposal_id']} ({entry['skill_name']}) 保留门失败 "
                f"→ 自动回滚 {'ok' if rb.get('ok') else rb.get('error')}"
            )
        else:
            # error/timeout ⇒ 验证未决, 不当失败也不当通过 (C1 三态纪律)
            entry["state"] = "unverified"
            notes.append(
                f"提案 #{entry['proposal_id']} 基线命令 {status}: "
                f"{(result.get('evidence') or '')[:120]} → 状态 unverified, 需人工复检"
            )

    save_state(state)
    summary = "; ".join(notes) if notes else "保留门: 无变化"
    return halted, summary


def _promote_trust(brain, proposal_id: int) -> None:
    """保留门通过 ⇒ provisional → trusted (唯一缺证据的一步, 由 N 轮基线补齐)。"""
    conn = brain._connect(brain.DEFAULT_DB)
    conn.execute(
        "UPDATE skill_evolution_proposals SET trust='trusted', updated_at=? "
        "WHERE id=? AND status='applied' AND trust='provisional'",
        (_now(), proposal_id),
    )
    conn.commit()
    conn.close()


def _demote_proposal(brain, proposal_id: int) -> None:
    """保留门真失败 ⇒ 与 apply 的三态语义对齐: rolled_back + rejected。"""
    conn = brain._connect(brain.DEFAULT_DB)
    conn.execute(
        "UPDATE skill_evolution_proposals SET status='rolled_back', trust='rejected', "
        "updated_at=? WHERE id=? AND status='applied'",
        (_now(), proposal_id),
    )
    conn.commit()
    conn.close()


# ─────────────────────────────────────────────────────────────
# Stage ①②③④
# ─────────────────────────────────────────────────────────────
def _failure_skills(brain, trigger: int, limit: int) -> list[tuple[str, int]]:
    conn = brain._connect(brain.DEFAULT_DB)
    rows = conn.execute(
        "SELECT skill_name, COUNT(*) AS n FROM skill_signals "
        "WHERE signal_type='failure' GROUP BY skill_name HAVING n >= ? "
        "ORDER BY n DESC LIMIT ?",
        (trigger, limit),
    ).fetchall()
    conn.close()
    return [(r["skill_name"], r["n"]) for r in rows]


def stage_mine(cfg: dict, brain) -> dict:
    result = brain.learning_loop_detect(persist=True, min_priority=0, limit=50) or {}
    top = [
        c
        for c in (result.get("candidates") or [])
        if c.get("severity") in ("High", "Medium")
    ][:10]
    _json_out(
        "stage1-mine",
        {
            "ok": result.get("ok", False),
            "candidates": result.get("count", 0),
            "persisted": len(result.get("persisted") or []),
            "high_medium": len(top),
        },
    )
    return {"count": result.get("count", 0), "top": top, "ok": result.get("ok", False)}


def stage_propose(cfg: dict, brain, use_llm: bool, max_new: int) -> list[dict]:
    """只产 pending 提案; 绝不写 SKILL.md。"""
    trigger = cfg["strategy"]["failure_signal_trigger"]
    skills = _failure_skills(brain, trigger, limit=max(1, max_new))
    out: list[dict] = []
    for name, count in skills:
        r = brain.skill_evolution_propose(name, use_llm=use_llm) or {}
        out.append(
            {
                "skill": name,
                "failure_count": count,
                "triggered": r.get("triggered"),
                "proposal_id": r.get("proposal_id"),
                "note": r.get("note") or r.get("reason") or "",
            }
        )
    _json_out("stage2-propose", {"attempted": len(skills), "results": out})
    return out


def stage_gate(cfg: dict, brain, with_regression: bool) -> list[dict]:
    """对全部 pending 提案跑 dry-run 质量门 (默认不跑昂贵回归)。"""
    pending = (brain.skill_evolution_list(status="pending", limit=200) or {}).get(
        "proposals"
    ) or []
    verdicts: list[dict] = []
    for p in pending:
        pid = p.get("id")
        verify = "" if with_regression else expand_cmd(cfg["gates"]["noop_verify_cmd"])
        r = brain.skill_gate_evaluate(pid, verify=verify) or {}
        verdicts.append(
            {
                "proposal_id": pid,
                "skill": p.get("skill_name"),
                "would_pass": r.get("would_pass"),
                "quality": (r.get("quality") or {}).get("ok"),
                "retention": (r.get("retention") or {}).get("ok"),
                "regression_status": (r.get("regression") or {}).get("status"),
                "error": r.get("error"),
            }
        )
    _json_out("stage3-gate", {"pending": len(pending), "verdicts": verdicts})
    return verdicts


def _human_commands(verdicts: list[dict]) -> list[str]:
    cli = ".deepcode/skills/deepcode-cerebellum/cerebellum_cli.py"
    cmds = []
    for v in verdicts:
        pid = v.get("proposal_id")
        if v.get("would_pass"):
            cmds.append(f"python {cli} skill_apply --proposal-id {pid}")
            cmds.append(f"python scripts/self_harness_loop.py record-retention {pid}")
        else:
            cmds.append(f"python {cli} skill_reject --proposal-id {pid}")
    return cmds


def stage_hold(
    cfg: dict, verdicts: list[dict], mined: dict, proposed: list[dict]
) -> Path:
    """写报告 + 队列 (人工复核的唯一入口)。"""
    ts = datetime.now(UTC).astimezone().strftime("%Y%m%d-%H%M%S")
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)

    diversity_ok = (
        sum(1 for v in verdicts if v.get("would_pass"))
        >= cfg["strategy"]["min_candidates"]
    )
    queue = {
        "created_at": _now(),
        "auto_apply": False,
        "mined": mined.get("count"),
        "proposed": proposed,
        "verdicts": verdicts,
        "diversity_ok": diversity_ok,
        "human_commands": _human_commands(verdicts),
        "diversity_note": (
            "合格候选 >= min_candidates, 可进入人工比较"
            if diversity_ok
            else "合格候选不足 min_candidates —— 只登记不建议应用 (diverse yet minimal)"
        ),
    }
    qpath = QUEUE_DIR / f"{ts}.json"
    qpath.write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        f"# Self-Harness 闭环报告 {ts}",
        "",
        f"- 弱点候选: {mined.get('count')} (High/Medium {len(mined.get('top') or [])})",
        f"- 提案尝试: {len(proposed)}",
        (
            f"- 门控预演: {len(verdicts)} 条 pending, "
            f"would_pass {sum(1 for v in verdicts if v.get('would_pass'))}"
        ),
        f"- 候选多样性: {'OK' if diversity_ok else '不足'}",
        "",
        "## 队列 (人工复核后执行)",
        "",
    ]
    lines += [f"- `{c}`" for c in queue["human_commands"]] or ["- (无待办)"]
    lines += ["", f"队列文件: {qpath.relative_to(ROOT).as_posix()}", ""]
    rpath = REPORT_DIR / f"{ts}.md"
    rpath.write_text("\n".join(lines), encoding="utf-8")
    _json_out(
        "stage4-hold",
        {"report": rpath.as_posix(), "queue": qpath.as_posix(), "auto_apply": False},
    )
    return rpath


def cmd_run(args: argparse.Namespace, cfg: dict, state: dict, brain) -> int:
    # 0. 熔断先行 (P0-2)
    halted, reason = circuit_breaker(cfg, state, brain)
    if halted:
        _emit(f"[HALT] {reason}")
        _emit(
            "       复位: python scripts/self_harness_loop.py reset-halt --reason ..."
        )
        return EXIT_HALTED
    _emit(f"[cb] {reason}")

    # 0b. 保留门巡检 (P2-4) —— 先确认旧能力没退化, 再谈新提案
    ret_halted, ret_note = retention_check(cfg, state, brain)
    _emit(f"[retention] {ret_note}")
    if ret_halted:
        _halt(state, f"保留门退化并已回滚: {ret_note}")
        _emit("[HALT] 已写熔断标记, 需人工复核后 reset-halt")
        return EXIT_HALTED

    # 1. 弱点挖掘
    mined = stage_mine(cfg, brain)

    # 2. 提案 (只 pending; 每轮最多 max_rounds_per_run 个新提案)
    proposed = stage_propose(
        cfg, brain, use_llm=not args.no_llm, max_new=cfg["meta"]["max_rounds_per_run"]
    )

    # 3. 门控 dry-run
    verdicts = stage_gate(cfg, brain, with_regression=args.with_regression)

    # 4. 人工复核队列 —— 不 apply
    stage_hold(cfg, verdicts, mined, proposed)

    # 5. 记录本轮分数快照, 供下一轮熔断读取
    history = (brain.skill_gate_history(limit=5) or {}).get("runs") or []
    state["last_run"] = {
        "at": _now(),
        "scored_rounds": [
            {"score": r.get("score"), "best": r.get("best_score")} for r in history[:3]
        ],
    }
    save_state(state)
    _emit("[OK] 一轮完成 — 提案停留在队列, 等待人工 apply")
    return EXIT_OK


def cmd_status(args: argparse.Namespace, cfg: dict, state: dict, brain) -> int:
    halted, reason = circuit_breaker(cfg, state, brain)
    watch = state.get("retention_watch") or {}
    pending = (brain.skill_evolution_list(status="pending", limit=200) or {}).get(
        "proposals"
    ) or []
    survival = (brain.skill_evolution_survival_stats() or {}).get("overall", {})
    _json_out(
        "status",
        {
            "halted": halted,
            "reason": reason,
            "pending_proposals": len(pending),
            "retention_watching": sum(
                1 for e in watch.values() if e.get("state") == "watching"
            ),
            "retention_retained": sum(
                1 for e in watch.values() if e.get("state") == "retained"
            ),
            "survival_rate": survival.get("survival_rate"),
            "config": str(DEFAULT_CONFIG.relative_to(ROOT)),
        },
    )
    return EXIT_HALTED if halted else EXIT_OK


# ─────────────────────────────────────────────────────────────
# P3-6 Meta-Evolver —— 元提案只进队列, 永不写配置
# ─────────────────────────────────────────────────────────────
def _meta_stats(brain) -> dict:
    proposals = (brain.skill_evolution_list(limit=200) or {}).get("proposals") or []
    by_status: dict[str, int] = {}
    for p in proposals:
        by_status[p.get("status", "?")] = by_status.get(p.get("status", "?"), 0) + 1
    survival = (brain.skill_evolution_survival_stats() or {}).get("overall", {})
    history = (brain.skill_gate_history(limit=30) or {}).get("runs") or []
    return {
        "proposals_total": len(proposals),
        "proposals_by_status": by_status,
        "survival_rate": survival.get("survival_rate"),
        "gate_runs": len(history),
        "rollbacks_30": sum(1 for r in history if r.get("rolled_back")),
        "signals": (brain.skill_signals_list() or {}).get("count", 0),
    }


def _heuristic_meta_diff(cfg: dict, stats: dict) -> list[dict]:
    """规则版元建议 (LLM 不可用时的兜底): 只给「改哪个字段/为什么」。"""
    diffs: list[dict] = []
    rate = stats.get("survival_rate")
    if rate is not None and rate < cfg["circuit_breaker"]["survival_min"]:
        diffs.append(
            {
                "field": "strategy.min_candidates",
                "current": cfg["strategy"]["min_candidates"],
                "suggested": cfg["strategy"]["min_candidates"] + 1,
                "rationale": f"存活率 {rate} 偏低: 加一个候选让门控有比较对象",
            }
        )
    if stats.get("gate_runs", 0) == 0 and stats.get("proposals_total", 0) == 0:
        diffs.append(
            {
                "field": "strategy.failure_signal_trigger",
                "current": cfg["strategy"]["failure_signal_trigger"],
                "suggested": max(2, cfg["strategy"]["failure_signal_trigger"] - 1),
                "rationale": "连续空转 (0 提案 / 0 门控): 放低触发阈值先产出可检验候选",
            }
        )
    if stats.get("rollbacks_30", 0) >= 2:
        diffs.append(
            {
                "field": "gates.run_regression_in_dry_run",
                "current": cfg["gates"]["run_regression_in_dry_run"],
                "suggested": True,
                "rationale": "近 30 次门控回滚 >=2: dry-run 期就带真回归, 别等 apply 才发现",
            }
        )
    return diffs


def cmd_meta_propose(args: argparse.Namespace, cfg: dict, state: dict, brain) -> int:
    stats = _meta_stats(brain)
    diffs = _heuristic_meta_diff(cfg, stats)
    if not args.no_llm:
        try:
            diffs = _llm_meta_diff(cfg, stats, brain) or diffs
        except Exception as e:  # noqa: BLE001 — LLM 兜底失败不能拖垮元提案
            _emit(f"[warn] LLM 元提案不可用, 用规则兜底: {e}")

    diffs = [d for d in diffs if d.get("current") != d.get("suggested")]
    META_QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(UTC).astimezone().strftime("%Y%m%d-%H%M%S")
    payload = {
        "created_at": _now(),
        "kind": "meta-evolver-proposal",
        "config": str(DEFAULT_CONFIG.relative_to(ROOT)),
        "stats": stats,
        "diffs": diffs,
        "status": "pending",
        "apply_note": (
            "人工确认后手工编辑 meta_evolver_config.json —— "
            "脚本按 meta.self_edit_config=false 永不写回"
        ),
    }
    path = META_QUEUE_DIR / f"{ts}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _json_out("meta-propose", {"queued": path.as_posix(), "diffs": len(diffs)})
    for d in diffs:
        _emit(
            f"  - {d['field']}: {d['current']} → {d['suggested']}  ({d['rationale']})"
        )
    return EXIT_OK


def _llm_meta_diff(cfg: dict, stats: dict, brain) -> list[dict]:
    """让 LLM 读进化史改「如何生成提案」的策略 —— 输出仍需过类型校验。"""
    prompt = (
        "以下是 DEEPCODE 自进化系统的统计。只输出 JSON 数组, 每项 "
        '{"field": "...", "suggested": <与 current 同类型>, "rationale": "..."} , '
        "只允许改这些字段: strategy.min_candidates, strategy.failure_signal_trigger, "
        "gates.retention_rounds, gates.run_regression_in_dry_run, "
        "circuit_breaker.max_rollbacks。没有建议就输出 []。\n"
        f"配置: {json.dumps({k: cfg[k] for k in ('strategy', 'gates', 'circuit_breaker')}, ensure_ascii=False)}\n"
        f"统计: {json.dumps(stats, ensure_ascii=False)}"
    )
    # effort 开关 (Control-Data: 值来自 typed config, 不写死在 prompt 里):
    # self_modification="on" → 不压制思考 (本地模型自行决定); "off" → 显式关掉。
    thinking = ((cfg.get("strategy") or {}).get("thinking") or {}).get(
        "self_modification", "on"
    )
    analysis = brain.ollama_generate(
        prompt,
        system="你是进化系统调参助手, 严格输出 JSON。",
        enable_thinking=False if thinking == "off" else None,
    )
    if not analysis:
        return []
    text = analysis.strip()
    if text.startswith("```"):
        text = text.strip("`").lstrip("json").strip()
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return []
    raw = json.loads(text[start : end + 1])
    allowed = {
        "strategy.min_candidates",
        "strategy.failure_signal_trigger",
        "gates.retention_rounds",
        "gates.run_regression_in_dry_run",
        "circuit_breaker.max_rollbacks",
    }
    out = []
    for item in raw if isinstance(raw, list) else []:
        field = item.get("field")
        if field in allowed:
            out.append(
                {
                    "field": field,
                    "current": _need(cfg, field, (type(item["suggested"]),)),
                    "suggested": item["suggested"],
                    "rationale": str(item.get("rationale", ""))[:300],
                }
            )
    return out


# ─────────────────────────────────────────────────────────────
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="self_harness_loop",
        description="Self-Harness 三阶段闭环 + 熔断 + 保留门 (提案只进队列, 人工 apply)",
    )
    sub = ap.add_subparsers(dest="cmd")
    p_run = sub.add_parser("run", help="完整一轮 (默认)")
    p_run.add_argument("--no-llm", action="store_true", help="提案不走本地 LLM")
    p_run.add_argument(
        "--with-regression",
        action="store_true",
        help="dry-run 阶段跑真实回归命令 (默认跑 noop, 避免昂贵副作用)",
    )
    sub.add_parser("status", help="查看熔断/保留门/提案状态")
    p_reset = sub.add_parser("reset-halt", help="人工复位熔断")
    p_reset.add_argument("--reason", default="", help="复核依据 (必填, 留痕)")
    p_ret = sub.add_parser("record-retention", help="登记提案的保留观察窗")
    p_ret.add_argument("proposal_id", type=int)
    sub.add_parser("retention-check", help="只跑保留巡检")
    p_meta = sub.add_parser("meta-propose", help="P3-6 进化策略元提案 (进队列)")
    p_meta.add_argument("--no-llm", action="store_true")
    ap.add_argument(
        "--config", default=str(DEFAULT_CONFIG), help="meta_evolver_config.json 路径"
    )
    return ap


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass

    argv = sys.argv[1:]
    parser = build_parser()
    args = parser.parse_args(argv if argv else ["run"])
    if args.cmd is None:
        args.cmd = "run"  # 只给了全局参数 ⇒ 视为跑一轮
    if not hasattr(args, "no_llm"):
        args.no_llm = False
    if not hasattr(args, "with_regression"):
        args.with_regression = False

    try:
        cfg = load_config(Path(args.config))
    except ConfigError as e:
        _emit(f"[X] 配置错误: {e}")
        return EXIT_ERROR

    try:
        brain = import_brain()
    except Exception as e:  # noqa: BLE001 — 边界: 依赖缺失要可读, 不抛栈
        _emit(f"[X] 小脑依赖不可用: {type(e).__name__}: {e}")
        return EXIT_ERROR

    state = load_state()

    try:
        if args.cmd == "status":
            return cmd_status(args, cfg, state, brain)
        if args.cmd == "reset-halt":
            return cmd_reset_halt(args, cfg, state)
        if args.cmd == "record-retention":
            return record_retention(args, cfg, state, brain)
        if args.cmd == "retention-check":
            halted, note = retention_check(cfg, state, brain)
            _emit(f"[retention] {note}")
            if halted:
                _halt(state, f"保留门退化并已回滚: {note}")
            return EXIT_HALTED if halted else EXIT_OK
        if args.cmd == "meta-propose":
            return cmd_meta_propose(args, cfg, state, brain)
        return cmd_run(args, cfg, state, brain)
    except Exception as e:  # noqa: BLE001 — 闭环自身绝不能把异常抛给调度器
        _emit(f"[X] 闭环执行失败: {type(e).__name__}: {e}")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
