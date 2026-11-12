#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PostToolUse 失败信号钩子 — 只有工具真的失败时才通知小脑。

为什么需要这个脚本（2026-09-27 实测得出，不是设计偏好）：

  * 引擎的 PostToolUse 只把 JSON 喂到 stdin，命令串里**没有占位符替换**
    （`core/harness/hooks/execution.py` 只做 stdin，不做 `{...}` 展开）。
    所以"仅失败才调用"这件事无法在 hooks.json 的命令串里表达，必须由脚本判断。
  * `cerebellum_cli.cmd_on_error` 是**无条件**记录的（它信任调用方只在失败时调它）：
    它写 skill_signals(failure) + feedback_entries(rating=-1)，并在信号攒够 3 条时
    **自动触发 skill_evolution_propose（会调 LLM）**。若把 PostToolUse 直接接上去，
    每一次成功的工具调用都会被记成一次失败，很快伪造出提案。
    ⇒ 过滤器是这条接线的必要组件，不是优化。

失败判据（镜像引擎自己的口径，不另立标准）：

  * `core/events/session.py::_is_error_result` 对字符串结果：以 "Error" 开头，
    或前 40 字符含 "permission denied"。
  * 上面这条漏掉 bash 的非零退出：`core/harness/tools/shell.py:233` 生成 `[exit N]`
    头（成功时无头），实测失败返回 `"[exit 9]\nfailed"`。故补这一条。
  * 只能按文本判：payload 里的 `tool_response` 是**字符串**——`ToolResult` 是 str
    子类，`json.dumps` 之后 `is_error` 已经丢了（实测 2026-09-27）。

行为契约（对齐引擎退出码协议，见 execution.py 顶部文档）：

  * 不失败 / 一切正常 → 不打印任何东西，exit 0（空 stdout = no-op，绝不 block）。
  * 失败 → 以分离进程通知调度器后**立刻** exit 0，绝不等待（小脑可能调 LLM）。
  * 自身异常 → 写 stderr 并 exit 0（fail-open：信号丢了也不该影响主流程）。

开关：环境变量 `DEEPCODE_CEREBELLUM_FAILURE_SIGNAL=0` 可整体关掉（新上线的钩子
若噪声过大，需要一个不改 JSON 就能止损的开关）。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

# 库的选择**不在这里**决定：统一由 hooks/cerebellum_dispatch.py 把 CEREBELLUM_DB 钉到
# **本宿主自己的库**（决策 (b)「各宿主各库」，2026-09-27）。本脚本只负责"判失败 + 转交"。
# 路径由自身位置推导，不写死绝对路径：仓库改名/搬移都不失效。
_DISPATCH = Path(__file__).resolve().parent / "cerebellum_dispatch.py"

# shell.py:233 只在 rc 非零时加这个头，所以"有头"约等于"退出码非零"。
_EXIT_HEADER = re.compile(r"^\s*\[exit\s+(\d+)\]")


def _response_text(payload: dict) -> str:
    resp = payload.get("tool_response")
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        for key in ("error", "stderr", "content", "output"):
            value = resp.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return json.dumps(resp, ensure_ascii=False, default=str)
    return "" if resp is None else str(resp)


def _looks_failed(text: str) -> bool:
    stripped = text.lstrip()
    if stripped.startswith("Error"):
        return True
    if "permission denied" in stripped[:40]:
        return True
    match = _EXIT_HEADER.match(stripped)
    return bool(match) and int(match.group(1)) != 0


def _disabled() -> bool:
    raw = os.environ.get("DEEPCODE_CEREBELLUM_FAILURE_SIGNAL", "1")
    return raw.strip().lower() in {"0", "false", "off", "no"}


def _dispatch(tool: str, reason: str) -> None:
    """把失败交给接线层（cerebellum_dispatch.py），立刻返回。

    子进程必须**脱离**宿主的 stdio：stdout/stderr 一旦继承，引擎会等到小脑把 LLM
    跑完才算这条钩子结束（钩子超时只有 10s）。stdin 不需要，给 DEVNULL。
    """
    subprocess.Popen(
        [
            sys.executable, str(_DISPATCH),
            "on_error", "--tool", tool, "--error", reason,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
    )


def main() -> int:
    if _disabled():
        return 0
    try:
        raw = sys.stdin.read()
    except Exception:  # noqa: BLE001 - stdin 不可读不是主流程的问题
        return 0
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0

    text = _response_text(payload)
    if not _looks_failed(text):
        return 0

    tool = str(payload.get("tool_name") or "unknown")[:80]
    reason = " ".join(text.split())[:180] or "(empty)"
    try:
        _dispatch(tool, reason)
    except Exception as exc:  # noqa: BLE001 - fail-open
        print(f"cerebellum failure signal: dispatch failed: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
