#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Compact Interceptor v1.0 — Universal PostToolUse Hook
=====================================================
Claude Code 风格: 每次工具调用后自动检查会话水位并触发压缩。

与现有 deepcode-engine handle() 的区别:
  - handle() 仅覆盖 mcp__deepcode-engine__* 工具调用
  - 本 hook 覆盖 ALL 工具 (built-in + 所有 MCP server)
  - 两者互补: handle() 在引擎工具调用时触发, 本 hook 在其余工具调用时触发

触发方式: PostToolUse hook (matcher="*")
运行环境: 独立 Python 进程 (通过 hook 机制触发)
数据共享: 通过会话 JSONL 文件 (与 CompactEngine 共享)

用法:
  # 作为 hook 命令被 CLI 触发, 参数从环境变量/stdin 获取
  python compact_interceptor.py
"""

import json
import os
import sys
import time
from pathlib import Path
from datetime import datetime

# ── 定位 compact_engine ──
_CORE_PATHS = [
    "F:/DEEPCODE/core",
    "F:/DEEPCODE/DeepCode (CLONE)",
]
for p in _CORE_PATHS:
    if p not in sys.path and os.path.isdir(p):
        sys.path.insert(0, p)

# 回退: 从当前文件推断
_cur = Path(__file__).resolve().parent
for _ in range(4):
    engine_path = _cur / "core" / "compact_engine.py"
    if engine_path.exists():
        sys.path.insert(0, str(_cur / "core"))
        break
    _cur = _cur.parent

try:
    from compact_engine import CompactEngine
    ENGINE_AVAILABLE = True
except ImportError:
    ENGINE_AVAILABLE = False

# ── 配置 ──
CHECK_INTERVAL_S = 3.0          # 最小检查间隔 (避免每次工具调用都扫描 JSONL)
STATE_FILE = Path(__file__).resolve().parent / "data" / "interceptor_state.json"
STATE_FILE.parent.mkdir(exist_ok=True)

# 上次检查时间戳文件
_timestamp_file = STATE_FILE.parent / ".last_interceptor_check"


def _should_check() -> bool:
    """频率控制: 至少间隔 CHECK_INTERVAL_S 秒才重新检查"""
    try:
        if _timestamp_file.exists():
            last = float(_timestamp_file.read_text().strip())
            if time.time() - last < CHECK_INTERVAL_S:
                return False
    except Exception:
        pass
    _timestamp_file.write_text(str(time.time()))
    return True


def _find_session_file() -> str:
    """多路径回退定位当前会话 JSONL"""
    # 1. 环境变量
    sf = os.environ.get("DEEPCODE_SESSION_FILE", "")
    if sf and os.path.exists(sf):
        return sf

    # 2. 搜索最新
    home = os.environ.get("HOME", os.environ.get("USERPROFILE", ""))
    projects = Path(home) / ".deepcode" / "projects"
    if projects.is_dir():
        latest = None
        latest_mtime = 0
        for pd in projects.iterdir():
            if pd.is_dir():
                for f in sorted(pd.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True):
                    mtime = f.stat().st_mtime
                    if mtime > latest_mtime:
                        latest_mtime = mtime
                        latest = str(f)
                    break  # 每个项目目录只取最新的
        if latest:
            return latest
    return ""


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"checks": 0, "compacts_triggered": 0, "errors": 0, "history": []}


def _save_state(state: dict):
    state["history"] = state.get("history", [])[-20:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))


def intercept():
    """
    主入口 — PostToolUse hook 调用。
    
    被 CLI 的 PostToolUse hook 触发 (matcher="*")。
    环境变量:
      TOOL_NAME   — 刚完成的工具名称
      TOOL_RESULT — 工具返回结果 (可选, stdin 也可)
    """
    if not ENGINE_AVAILABLE:
        # 静默退出，不阻塞工具调用
        return

    if not _should_check():
        return

    tool_name = os.environ.get("TOOL_NAME", os.environ.get("DEEPCODE_TOOL_NAME", "unknown"))
    session_file = _find_session_file()

    if not session_file:
        return

    state = _load_state()
    state["checks"] = state.get("checks", 0) + 1

    try:
        engine = CompactEngine(session_file=session_file)
        watermark = engine.get_watermark()
        token_usage = engine.get_token_usage()

        # 记录水位
        state["last_watermark"] = f"{watermark:.1%}"
        state["last_token_usage"] = token_usage
        state["last_check_time"] = datetime.now().isoformat()

        # 低于阈值不触发
        if watermark < 0.70:
            _save_state(state)
            return

        # 触发压缩
        result = engine.monitor()
        action = result.get("action", "none")

        if action == "compact":
            state["compacts_triggered"] = state.get("compacts_triggered", 0) + 1
            saved = result.get("tokens_saved", 0)
            level = result.get("level", "?")
            
            # 通知 (stderr, 不干扰 tool 输出)
            print(
                f"[CompactInterceptor] {tool_name}: "
                f"watermark={watermark:.0%} -> {level} compact, "
                f"saved ~{saved/1000:.1f}K tokens | "
                f"check #{state['checks']}",
                file=sys.stderr, flush=True,
            )

            state["history"].append({
                "time": datetime.now().isoformat(),
                "tool": tool_name,
                "watermark_before": f"{watermark:.1%}",
                "watermark_after": f"{engine.get_watermark():.1%}",
                "level": level,
                "saved": saved,
            })

        _save_state(state)

    except Exception as e:
        state["errors"] = state.get("errors", 0) + 1
        _save_state(state)
        # 静默处理，不阻塞工具调用
        print(f"[CompactInterceptor] ERROR: {e}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    intercept()
