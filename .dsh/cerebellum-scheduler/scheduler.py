#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cerebellum-scheduler — DSH 统一记忆调度器
=========================================
小脑 (deepcode-cerebellum) 的统一调度入口。所有执行者 (DeepCode hooks、
DSH hooks 桥、妖股引擎、未来的其它工具) 只与调度器对话, 不直接碰小脑内部:
入库策略、限额、幂等、巩固节奏、学习循环巡检全部集中在这里决定。

命令:
  deposit        --source NAME --key KEY [--tags a,b] [--value JSON]
                  [--task TEXT] [--no-lesson] [--dry-run]
                 通用沉淀收口: KV+语义索引 (+ 可选本地模型教训提炼)。
                 策略: 来源开关 / 每日限额 / 经验幂等。
  session_start  [--task-hint]   DeepCode/DSH 会话开始 (代理 cerebellum_cli)
  session_end    [--session-id]  会话结束沉淀 (代理)
  pre_compact    [--session-id]  压缩前摘要 (代理)
  on_error       [--error] [--tool]  失败信号 + 隐式负反馈 (代理)
  post_task      --task          任务结束经验提炼 (代理)
  dreaming       [--kind] [--no-llm] [--dry-run]
                 离线巩固调度: 受 policy.dreaming.min_interval_hours 限制
  loop_detect    [--persist]     学习循环巡检 (10 模式, 纯规则)
  status                         调度器状态: 策略 + 用量 + 小脑概况

stdin 原样透传给 cerebellum_cli (会话文本/JSON payload 不经过调度器解析)。

设计原则:
  - 调度器本身只做"决策", 实际写入复用 cerebellum 原生接口 (不复制逻辑)
  - 任何异常 → 打印并返回非 0, 不静默; 但 hooks 场景调用方通常不检查
  - 幂等优先: 重复提交不产生重复记忆/经验
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

# Windows 控制台/管道编码兜底 (2026-09-27) —— 与 cerebellum_cli / precompact_progress 同族。
# 为什么需要: 引擎以**管道**方式调用本调度器, Windows 下 stdout 默认 cp936; 任何 GBK 编不出的
# 字符 (emoji 如 U+2705, 或 LLM/DB 里的自由文本) 都会在 print 时抛 UnicodeEncodeError ——
# 而 deposit 的这句 print 位于**数据已经写库、配额已经 +1 之后**, 于是调用方看到 rc=1 会
# 误判为失败并可能重试, 结果是"成功了却报失败 + 重复计配额"。修在源头: 让编码降级, 不抛异常。
# 为什么只放宽 errors、**不动 encoding**: 控制台里中文应保持正常中文 (改成 utf-8 会让 GBK
# 控制台满屏乱码); backslashreplace 而非 replace: 编不出的字符保留为 \uXXXX 仍可 grep,
# 不会被 U+FFFD 吞掉 (后者会在打印"失败报告"时再崩一次)。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")

# ── 路径 ────────────────────────────────────────────────
_SCHED_DIR = Path(__file__).resolve().parent
_CEREBELLUM_DIR = _SCHED_DIR.parent / "skills" / "deepcode-cerebellum"
_PROJECT_ROOT = _SCHED_DIR.parent.parent  # C:/DEEPCODE
# 台账 (配额策略 policy.json + 当日用量/dreaming 节奏 usage.json) 默认与调度器同目录
# = "这份调度器所属宿主"的账。多宿主共用同一份调度器代码时, 各宿主用 CEREBELLUM_STATE_DIR
# 指向自己的台账目录 (决策 (b)「各宿主各库、各账」, 2026-09-27) —— 否则两个宿主互相消耗
# 对方的每日配额, 而"谁用掉了配额"在排查时无法归属。
# 缺省值 = 旧行为 (与调度器同目录), 逐字节不变。
_STATE_DIR = Path(os.environ.get("CEREBELLUM_STATE_DIR", "").strip() or _SCHED_DIR)
_POLICY_PATH = _STATE_DIR / "policy.json"
_USAGE_PATH = _STATE_DIR / "usage.json"

# cerebellum 依赖 C:/DEEPCODE (core.ollama_client) 与自身目录
for _p in (str(_PROJECT_ROOT), str(_CEREBELLUM_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_CEREBELLUM_CLI = _CEREBELLUM_DIR / "cerebellum_cli.py"


# ── 配置/用量 ───────────────────────────────────────────


def _load_policy() -> dict:
    try:
        return json.loads(_POLICY_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _load_usage() -> dict:
    try:
        return json.loads(_USAGE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"deposit": {}, "dreaming": {}}


def _save_usage(usage: dict) -> None:
    _USAGE_PATH.write_text(json.dumps(usage, ensure_ascii=False, indent=2), encoding="utf-8")


def _today() -> str:
    return date.today().strftime("%Y%m%d")


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _bump_deposit_usage(source: str, day: str) -> None:
    usage = _load_usage()
    usage.setdefault("deposit", {}).setdefault(source, {})[day] = \
        usage["deposit"].get(source, {}).get(day, 0) + 1
    _save_usage(usage)


# ── deposit 收口 ────────────────────────────────────────


def _import_cerebellum():
    from cerebellum_core import CerebellumMemory, experience_record
    return CerebellumMemory, experience_record


def cmd_deposit(args) -> int:
    policy = _load_policy().get("deposit", {})
    if not policy.get("enabled", True):
        print("[deposit] SKIP: policy.deposit.enabled=false")
        return 2
    src = args.source
    src_policy = policy.get("sources", {}).get(src, {})
    if src_policy.get("enabled") is False:
        print(f"[deposit] SKIP: source {src!r} disabled by policy")
        return 2

    day = _today()
    usage = _load_usage()
    used = usage.get("deposit", {}).get(src, {}).get(day, 0)
    if used >= src_policy.get("max_per_day", 10**9):
        print(f"[deposit] SKIP: source {src!r} daily limit reached ({used})")
        return 2
    used_global = sum(d.get(day, 0) for d in usage.get("deposit", {}).values())
    if used_global >= policy.get("global_max_per_day", 10**9):
        print(f"[deposit] SKIP: global daily limit reached ({used_global})")
        return 2

    try:
        CerebellumMemory, exp_record = _import_cerebellum()
    except Exception as e:  # noqa: BLE001
        print(f"[deposit] SKIP: cerebellum unavailable: {e}")
        return 2

    value = args.value if args.value is not None else "{}"
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]

    # 1) KV + 语义索引 (同名 key 覆盖 = 幂等, 不产生重复条目)
    mem = CerebellumMemory()
    if not args.dry_run:
        saved = mem.save(key=args.key, value=value, tags=tags)
        print(f"[deposit] KV: key={args.key} backends={saved.get('backends')} "
              f"indexed={saved.get('indexed')} source={src}")
    else:
        print(f"[deposit] DRY-RUN: would save key={args.key} tags={tags} source={src}")

    # 2) 经验提炼 (本地模型) — 幂等: 同 task 前缀已存在则跳过
    if args.task and not args.no_lesson:
        import sqlite3
        from cerebellum_core import DEFAULT_DB
        prefix = args.task[:40]
        existing = []
        try:
            conn = sqlite3.connect(str(DEFAULT_DB))
            existing = conn.execute(
                "SELECT id FROM experience_entries WHERE task LIKE ? "
                "ORDER BY id DESC LIMIT 1", (prefix + "%",)).fetchall()
            conn.close()
        except Exception as e:  # noqa: BLE001
            print(f"[deposit] 经验去重检查失败(继续): {e}")
        if existing:
            print(f"[deposit] 经验已存在 id={existing[0][0]} (幂等, 跳过提炼)")
        elif not args.dry_run:
            rec = exp_record(args.task)
            eid = rec.get("id") or rec.get("experience_id") if isinstance(rec, dict) else None
            print(f"[deposit] 经验: id={eid} task={args.task[:60]}...")
        else:
            print(f"[deposit] DRY-RUN: would record experience task={args.task[:60]}...")

    if not args.dry_run:
        _bump_deposit_usage(src, day)
    print(f"[deposit] ✅ {src} 沉淀完成" if not args.dry_run else "[deposit] (dry-run 未写入)")
    return 0


# ── 生命周期 hooks 代理 ─────────────────────────────────


def _proxy_cli(cmd: str, extra: list, policy_key: str) -> int:
    """把命令透传给 cerebellum_cli, stdin 原样透传; 受 policy.lifecycle 开关控制。"""
    policy = _load_policy().get("lifecycle", {})
    if policy.get(policy_key) is False:
        print(f"[scheduler] SKIP: lifecycle.{policy_key} disabled by policy")
        return 2
    argv = [sys.executable, str(_CEREBELLUM_CLI), cmd, *extra]
    try:
        proc = subprocess.run(
            argv, stdin=sys.stdin, text=True, encoding="utf-8",
            errors="replace", timeout=300,
        )
        return proc.returncode
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] {cmd} 代理失败: {e}", file=sys.stderr)
        return 1


def cmd_session_start(args) -> int:
    extra = ["--task-hint", args.task_hint] if args.task_hint else []
    return _proxy_cli("session_start", extra, "session_start")


def cmd_session_end(args) -> int:
    return _proxy_cli("session_end", ["--session-id", args.session_id], "session_end")


def cmd_pre_compact(args) -> int:
    return _proxy_cli("pre_compact", ["--session-id", args.session_id], "pre_compact")


def cmd_on_error(args) -> int:
    extra = []
    if args.error:
        extra += ["--error", args.error]
    if args.tool:
        extra += ["--tool", args.tool]
    return _proxy_cli("on_error", extra, "on_error")


def cmd_post_task(args) -> int:
    return _proxy_cli("post_task", ["--task", args.task], "post_task")


# ── dreaming / learning-loop ────────────────────────────


def cmd_dreaming(args) -> int:
    policy = _load_policy().get("dreaming", {})
    if not policy.get("enabled", True):
        print("[dreaming] SKIP: policy.dreaming.enabled=false")
        return 2
    usage = _load_usage()
    last = usage.get("dreaming", {}).get("last_run", "")
    if last:
        try:
            delta_h = (datetime.now() - datetime.fromisoformat(last)).total_seconds() / 3600
        except Exception:  # noqa: BLE001
            delta_h = 10**9
        if delta_h < policy.get("min_interval_hours", 0):
            print(f"[dreaming] SKIP: 距上次巩固 {delta_h:.1f}h < "
                  f"{policy.get('min_interval_hours')}h (上次 {last[:19]})")
            return 2
    if args.dry_run:
        print(f"[dreaming] DRY-RUN: would run kind={args.kind} "
              f"last_run={last or 'never'} policy_ok=True")
        return 0
    rc = _proxy_cli("dreaming", ["--kind", args.kind] + (["--no-llm"] if args.no_llm else []),
                    "dreaming")
    if rc == 0:
        usage.setdefault("dreaming", {})["last_run"] = _now_iso()
        _save_usage(usage)
    return rc


def cmd_loop_detect(args) -> int:
    policy = _load_policy().get("learning_loop", {})
    if not policy.get("enabled", True):
        print("[loop] SKIP: policy.learning_loop.enabled=false")
        return 2
    try:
        from cerebellum_evolution import learning_loop_detect, learning_loop_save
    except Exception as e:  # noqa: BLE001
        print(f"[loop] SKIP: learning loop unavailable: {e}")
        return 2
    res = learning_loop_detect(min_priority=policy.get("min_priority", 0), limit=50)
    cands = res.get("candidates", []) if isinstance(res, dict) else []
    print(f"[loop] 检测: {len(cands)} 条候选 (min_priority={policy.get('min_priority')})")
    for c in cands[:10]:
        print(f"  - {c.get('patternId', '?')}: {str(c.get('observedBehavior', ''))[:100]}")
    if cands and (args.persist or policy.get("persist")):
        for c in cands:
            try:
                learning_loop_save(candidate=c)
            except Exception as e:  # noqa: BLE001
                print(f"[loop] 持久化失败 {c.get('patternId')}: {e}")
        print(f"[loop] 已持久化 {len(cands)} 条候选")
    return 0


# ── monitor (Hermes Monitor Gate) ───────────────────────


def cmd_monitor(args) -> int:
    """Monitor gate: 脚本/URL 变更检测，无变化 → silent（跳过 LLM）。"""
    try:
        # 把 core 加入 sys.path（确保可导入 core.schedule.monitor）
        root = Path(__file__).resolve().parent.parent.parent  # C:/DEEPCODE
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from core.schedule.monitor import MonitorStore, monitor_gate
    except Exception as e:  # noqa: BLE001
        print(f"[monitor] SKIP: import failed: {e}")
        return 2

    store = MonitorStore(args.db) if args.db else MonitorStore(Path.cwd() / "monitor_state.db")
    outcome = monitor_gate(
        job_id=args.job_id,
        monitor_script=args.script,
        monitor_url=args.url,
        store=store,
    )

    if outcome.error:
        print(f"[monitor] ERROR: {outcome.error}")
        return 1
    if not outcome.changed:
        print(f"[monitor] no_change: {args.job_id}")
    else:
        print(f"[monitor] changed: {args.job_id}")
        if outcome.context_block:
            print(outcome.context_block)
    return 0


# ── status ──────────────────────────────────────────────


def cmd_status(_args) -> int:
    policy = _load_policy()
    usage = _load_usage()
    print(json.dumps({
        "scheduler": str(_SCHED_DIR),
        "cerebellum": str(_CEREBELLUM_DIR),
        "state_dir": str(_STATE_DIR),  # 台账归属: 默认=scheduler 目录; 多宿主时由 CEREBELLUM_STATE_DIR 分账
        "policy": policy,
        "usage_today": {
            src: counts.get(_today(), 0)
            for src, counts in usage.get("deposit", {}).items()
        },
        "dreaming_last_run": usage.get("dreaming", {}).get("last_run", "never"),
    }, ensure_ascii=False, indent=2))
    return 0


# ── main ────────────────────────────────────────────────


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="cerebellum-scheduler", description="DSH 统一记忆调度器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_dep = sub.add_parser("deposit", help="通用沉淀收口")
    p_dep.add_argument("--source", required=True, help="提交者标识 (monster/deepcode/dsh/...)")
    p_dep.add_argument("--key", required=True, help="记忆 key (同名覆盖=幂等)")
    p_dep.add_argument("--tags", default="", help="逗号分隔 tags")
    p_dep.add_argument("--value", default=None, help="JSON 载荷字符串")
    p_dep.add_argument("--task", default=None, help="任务描述文本 (用于经验提炼)")
    p_dep.add_argument("--no-lesson", action="store_true", help="跳过经验提炼")
    p_dep.add_argument("--dry-run", action="store_true", help="只打印决策, 不写库")

    p_ss = sub.add_parser("session_start")
    p_ss.add_argument("--task-hint", default="")
    p_se = sub.add_parser("session_end")
    p_se.add_argument("--session-id", default="adhoc")
    p_pc = sub.add_parser("pre_compact")
    p_pc.add_argument("--session-id", default="adhoc")
    p_oe = sub.add_parser("on_error")
    p_oe.add_argument("--error", default="")
    p_oe.add_argument("--tool", default="")
    p_pt = sub.add_parser("post_task")
    p_pt.add_argument("--task", default="")

    p_dr = sub.add_parser("dreaming")
    p_dr.add_argument("--kind", choices=["session", "experience", "knowledge"], default="session")
    p_dr.add_argument("--no-llm", action="store_true")
    p_dr.add_argument("--dry-run", action="store_true")

    p_ll = sub.add_parser("loop_detect")
    p_ll.add_argument("--persist", action="store_true", help="把候选写入 learning_loop_candidates")

    p_m = sub.add_parser("monitor", help="Monitor gate: 脚本/URL 变更检测，跳过 LLM 无变化调用")
    p_m.add_argument("--job-id", required=True, help="作业标识")
    p_m.add_argument("--script", default="", help="监控脚本 (shell)")
    p_m.add_argument("--url", default="", help="监控 URL")
    p_m.add_argument("--db", default="", help="monitor_state.db 路径 (默认 data/monitor_state.db)")

    sub.add_parser("status", help="调度器状态")

    args = ap.parse_args()
    handlers = {
        "deposit": cmd_deposit,
        "session_start": cmd_session_start,
        "session_end": cmd_session_end,
        "pre_compact": cmd_pre_compact,
        "on_error": cmd_on_error,
        "post_task": cmd_post_task,
        "dreaming": cmd_dreaming,
        "loop_detect": cmd_loop_detect,
        "monitor": cmd_monitor,
        "status": cmd_status,
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
