# -*- coding: utf-8 -*-
"""小脑看门狗（SessionStart 钩子，只读自检）。

背景：2026-11-02 小脑钩子链路因 `python3` 解析到无 numpy 的解释器而**静默失效 14 天**
（fail-open、exit 0、无任何报错），唯一外部信号是 `dispatch.log` 不再增长。
本脚本把那个信号变成可自动发现的告警：健康时不输出（空 stdout = no-op），
不健康时只往 stdout 打一行摘要（引擎会作为 additionalContext 注入），并 exit 0（绝不 block）。

检查项：
  1. dispatch.log mtime  —— 钩子是否还在跑（默认 24h）
  2. 最近 session_summaries —— 会话摘要是否还在沉淀（默认 7d）
  3. 最近 semantic_entries —— 记忆写入是否还活着（默认 7d）
  4. DB quick_check      —— 库是否损坏
  5. Ollama /api/ps     —— 嵌入模型是否常驻（bge-m3）；服务不可达也报
  6. 钩子配置解释器      —— .deepcode/hooks.json 里是否又出现裸 python/python3

用法：
  py scripts/cerebellum_watchdog.py                # 正常模式（健康则无输出）
  py scripts/cerebellum_watchdog.py --max-age-hours 0   # 强制触发告警（自测）
  py scripts/cerebellum_watchdog.py --json         # 机器可读
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / ".deepcode" / "skills" / "deepcode-cerebellum" / "data" / "cerebellum.db"
DISPATCH_LOG = ROOT / ".deepcode" / "cerebellum-scheduler" / "dispatch.log"
HOOKS_JSON = ROOT / ".deepcode" / "hooks.json"
OLLAMA = os.environ.get("CEREBELLUM_OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
DEAD_INTERPRETERS = ("python ", "python3 ", "python.exe ", "python3.exe ")


def _age_h(path: Path) -> float | None:
    try:
        return (time.time() - path.stat().st_mtime) / 3600.0
    except OSError:
        return None


def _last_ts(db: Path, table: str, col: str = "created_at") -> str | None:
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        row = c.execute(f"select max({col}) from {table}").fetchone()
        c.close()
        return row[0] if row else None
    except Exception:
        return None


def _age_days(ts: str | None) -> float | None:
    if not ts:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return (time.time() - datetime.strptime(ts[:19], fmt).timestamp()) / 86400.0
        except ValueError:
            continue
    return None


def _db_ok(db: Path) -> str:
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        r = c.execute("pragma quick_check").fetchone()
        c.close()
        return r[0] if r else "unknown"
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"


def _embed_resident() -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/ps", timeout=3) as r:
            d = json.load(r)
    except Exception as e:  # noqa: BLE001
        return False, f"Ollama 不可达: {e}"
    names = [m.get("name", "") for m in d.get("models", [])]
    if any(n.startswith("bge-m3") for n in names):
        return True, ""
    return False, f"bge-m3 未常驻（当前: {', '.join(names) or '空'}）"


def _hook_interp_problems() -> list[str]:
    try:
        d = json.load(open(HOOKS_JSON, encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return [f"hooks.json 解析失败: {e}"]
    bad = []
    for ev, arr in (d.get("hooks") or {}).items():
        if ev.startswith("//") or not isinstance(arr, list):
            continue
        for item in arr:
            for sub in item.get("hooks", []) if isinstance(item, dict) else []:
                cmd = str(sub.get("command", ""))
                if any(
                    f" {p}" in f" {cmd}" or cmd.startswith(p) for p in DEAD_INTERPRETERS
                ):
                    bad.append(f"{ev}: {cmd[:90]}")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--max-age-hours",
        type=float,
        default=24.0,
        help="dispatch.log 允许的最大静默小时数",
    )
    ap.add_argument("--max-summary-days", type=float, default=7.0)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--quiet-when-healthy", action="store_true", default=True)
    args = ap.parse_args()

    problems: list[str] = []
    if not DB.exists():
        problems.append(f"DB 不存在: {DB}")
    else:
        qc = _db_ok(DB)
        if qc != "ok":
            problems.append(f"DB quick_check={qc}")

    age_log = _age_h(DISPATCH_LOG)
    if age_log is None:
        problems.append(f"dispatch.log 不存在: {DISPATCH_LOG}")
    elif age_log > args.max_age_hours:
        problems.append(
            f"钩子链路静默 {age_log:.1f}h（阈值 {args.max_age_hours:g}h）— 最近一次 dispatch 在 {datetime.fromtimestamp(DISPATCH_LOG.stat().st_mtime):%m-%d %H:%M}"
        )

    if DB.exists():
        d = _age_days(_last_ts(DB, "session_summaries"))
        if d is None:
            problems.append("session_summaries 为空")
        elif d > args.max_summary_days:
            problems.append(
                f"{d:.1f} 天没有新会话摘要（阈值 {args.max_summary_days:g} 天）"
            )
        d = _age_days(_last_ts(DB, "semantic_entries"))
        if d is None:
            problems.append("semantic_entries 为空")
        elif d > args.max_summary_days:
            problems.append(
                f"{d:.1f} 天没有新记忆写入（阈值 {args.max_summary_days:g} 天）"
            )

    ok, msg = _embed_resident()
    if not ok:
        problems.append(msg)

    problems.extend(f"钩子命令用了裸解释器 -> {b}" for b in _hook_interp_problems())

    if args.json:
        print(
            json.dumps({"ok": not problems, "problems": problems}, ensure_ascii=False)
        )
        return 0

    if not problems:
        return 0  # 空 stdout = no-op

    stamp = datetime.now().strftime("%m-%d %H:%M")
    print(f"[cerebellum-watchdog {stamp}] 小脑自检发现 {len(problems)} 个问题：")
    for p in problems:
        print(f"  - {p}")
    print(
        "  修复参考：deepcode-cerebellum SKILL.md「部署拓扑」⑦ / deepcode-repair 模式 19-20"
    )
    return 0  # fail-open：钩子绝不 block


if __name__ == "__main__":
    sys.exit(main())
