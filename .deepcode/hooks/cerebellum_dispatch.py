#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本宿主（.deepcode 副本）的钩子 → 调度器接线：把记忆锁进**本宿主自己的库**。

为什么需要这一层（2026-09-27 定，决策 (b)：各宿主各库）：

  * 调度器 `scheduler.py` 按**自身位置**解析库（`Path(__file__).parent.parent/skills/...`）。
    本机唯一的调度器住在 `.dsh` 下 ⇒ 直接调它，钩子就会写 **.dsh 的库**；
    而本宿主的 MCP 走 `.deepcode` 副本、读 `.deepcode` 的库
    ⇒ 就成了「钩子写的库 ≠ MCP 读的库」。这正是 deepcode-repair 记录过的静默失效模式：
    两边都不报错、退出码 0，检索面却不同（历史上靠 DB mtime 梯度才发现）。
  * `CEREBELLUM_DB` 是小脑**唯一被代码真正读取**的库入口（`cerebellum_core.py` 显式读它，
    见 SKILL.md「部署拓扑」②）。本层只做一件事：在本宿主进程里把它钉到本宿主的库，
    再把参数与 stdin 原样转交调度器。**不复制调度器的入库策略/限额/幂等逻辑。**
  * 路径全部由本文件位置推导（不写死绝对路径）：仓库改名、搬移都不失效。
  * 调度器与 cerebellum_cli 仍由**一个共享副本**提供（`.dsh` 那份），
    DB 与台账按宿主分离 —— 这是 `.deepcode/settings.json` 的 `CEREBELLUM_DB` 注入被撤掉之后，
    仍然满足「各宿主各库」的实现方式。
  * 台账（`policy.json` 配额策略 + `usage.json` 当日用量/巩固节奏）同理：调度器默认读
    自己目录下那两份，若不另指，本宿主会去消耗 `.dsh` 的每日配额，且出事后无法归属。
    因此本层同时把 `CEREBELLUM_STATE_DIR` 钉到 `.deepcode/cerebellum-scheduler/`（决策 (b)「各账」）。

行为契约（对齐引擎退出码协议，见 core/harness/hooks/execution.py）：

  * 一切正常 → 不打印任何东西，exit 0（空 stdout = no-op，绝不 block）。
  * 小脑可能跑 LLM，所以**必须分离**子进程后立刻返回，绝不等待。
  * 自身异常 → 写 stderr 并 exit 0（fail-open：记忆丢了也不该影响主流程）。
  * `DEEPCODE_HOOKS_DEBUG=1` → 不分离、继承 stdio，用来验证「到底解析到哪个库/哪本账」。

可观测性（2026-09-27 加，原因见 deepcode-repair 模式 19/28）：

  * 分离分支原先 stdout/stderr **双双**进 DEVNULL ⇒ 子进程的任何失败都无处可看，
    「钩子退出码 0 却什么都没写」只能是悬案（历史案例：PreCompact 时刻无写，无法归因）。
  * 现在：stdout 仍丢弃（引擎协议要求空 stdout = no-op），**stderr 追加到
    `<本宿主>/cerebellum-scheduler/dispatch.log`**；父进程在派生子进程前先写一行头部
    （时间戳 / 事件名 / 目标库 / 本进程 pid）——这样即使子进程一个字都没输出，
    也能从日志看出「这次事件到底跑没跑、跑的是哪个库」。
  * 日志只用于诊断，**不改变任何写入行为**；日志本身不可写时静默退回 DEVNULL（fail-open）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

_HOOKS_DIR = Path(__file__).resolve().parent
_HOST_ROOT = _HOOKS_DIR.parent  # <repo>/.deepcode
_HOST_DB = _HOST_ROOT / "skills" / "deepcode-cerebellum" / "data" / "cerebellum.db"
# 本宿主自己的台账目录（与 .dsh 侧对称：<host>/cerebellum-scheduler/{policy,usage}.json）
_HOST_STATE = _HOST_ROOT / "cerebellum-scheduler"
# 本机唯一的调度器副本（不在本宿主目录下：它属于 .dsh）。DB/台账由下面两个变量显式钉住。
_SCHEDULER = _HOST_ROOT.parent / ".dsh" / "cerebellum-scheduler" / "scheduler.py"
# 分离子进程的 stderr 落点（本宿主自己的日志，不跨宿主）。
_LOG = _HOST_STATE / "dispatch.log"
_LOG_MAX_BYTES = 1_000_000
# 分离子进程的 creationflags：Windows 上只要「无窗口」的控制台，不要 DETACHED。
_DETACHED_FLAGS = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
)


def _open_log(event: str, db: str) -> object | None:
    """打开追加日志并写一行头部；任何失败都返回 None（= 退回 DEVNULL，fail-open）。"""
    try:
        _LOG.parent.mkdir(parents=True, exist_ok=True)
        if _LOG.exists() and _LOG.stat().st_size > _LOG_MAX_BYTES:
            _LOG.replace(_LOG.with_name(_LOG.name + ".1"))  # 只留一代，避免无界增长
        fh = open(_LOG, "ab", buffering=0)
        stamp = datetime.now().isoformat(timespec="seconds")
        fh.write(f"[dispatch] {stamp} pid={os.getpid()} event={event} db={db}\n".encode("utf-8"))
        return fh
    except Exception:  # noqa: BLE001 - 日志不可写不能拖垮钩子
        return None


def _log_line(fh: object | None, text: str) -> None:
    if fh is None:
        return
    try:
        fh.write((text + "\n").encode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        pass


def _debug() -> bool:
    return os.environ.get("DEEPCODE_HOOKS_DEBUG", "").strip().lower() not in {
        "",
        "0",
        "false",
        "off",
        "no",
    }


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print("cerebellum dispatch: 缺少子命令（如 session_start）", file=sys.stderr)
        return 0

    try:
        payload = sys.stdin.buffer.read()
    except Exception:  # noqa: BLE001 - stdin 不可读不是主流程的问题
        payload = b""

    env = os.environ.copy()
    # 显式传入的值优先 —— 这是决策 (b) 里"核对/回写时显式使用"那条路径，
    # 也让 MCP 与钩子一起跟随宿主 env 的显式设置（两者的 env 都源自宿主进程）；
    # 缺省才钉到**本宿主自己的**库与本宿主自己的台账。
    env.setdefault("CEREBELLUM_DB", str(_HOST_DB))
    env.setdefault("CEREBELLUM_STATE_DIR", str(_HOST_STATE))
    cmd = [sys.executable, str(_SCHEDULER), *args]

    if _debug():
        print(f"cerebellum dispatch(debug): CEREBELLUM_DB={env['CEREBELLUM_DB']}", file=sys.stderr)
        print(f"cerebellum dispatch(debug): CEREBELLUM_STATE_DIR={env['CEREBELLUM_STATE_DIR']}", file=sys.stderr)
        print(f"cerebellum dispatch(debug): -> {' '.join(cmd)}", file=sys.stderr)
        return subprocess.run(cmd, input=payload, env=env).returncode

    log = _open_log(args[0], env["CEREBELLUM_DB"])
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=log if log is not None else subprocess.DEVNULL,
            env=env,
            # 脱离宿主管道：否则钩子进程退出后引擎仍会等 stdout/stderr EOF。
            # 不能用 DETACHED_PROCESS：没有控制台的父进程再派生控制台程序时，
            # Windows 会给它新开一个**可见**的控制台窗口（调度器 → cerebellum_cli
            # 实测每次 SessionStart 都闪黑框）。CREATE_NO_WINDOW 的子进程带一个
            # 隐藏控制台，后代继承它，既脱离宿主管道又不弹窗。
            creationflags=_DETACHED_FLAGS,
        )
        proc.stdin.write(payload)  # 引擎给的 payload 原样透传给调度器
        proc.stdin.close()
    except Exception as exc:  # noqa: BLE001 - fail-open
        print(f"cerebellum dispatch: failed: {exc}", file=sys.stderr)
        # 分离父进程的 stderr 引擎看不到 ⇒ 同一句话也进日志，否则「连进程都没起来」也没痕迹。
        _log_line(log, f"  spawn-failed: {exc!r}")
    finally:
        if log is not None:
            try:
                log.close()  # 只关父进程这一份；子进程已持自己的句柄
            except Exception:  # noqa: BLE001
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
