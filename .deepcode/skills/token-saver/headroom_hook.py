#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HEADROOM Hook v2.0 — Claude Code 风格压缩钩子
===============================================
双模式触发:
  PostToolUse  → 拦截大工具结果，单文本压缩（不阻塞）
  Stop         → 检查会话水位，必要时触发会话级 compact

环境变量 (Deep Code 注入):
  DEEPCODE_SESSION_FILE  — 会话 JSONL 路径（Stop 模式使用）
  TOOL_RESULT            — 刚完成的工具返回文本
  TOOL_NAME              — 工具名称

用法:
  # PostToolUse hook (自动，在 SKILL.md 中配置)
  python3 headroom_hook.py

  # Stop hook (会话级检查)
  python3 headroom_hook.py --mode stop
"""

import os
import sys
import json
import time
from pathlib import Path
from datetime import datetime

SKILL_DIR = Path(__file__).resolve().parent
DATA_DIR = SKILL_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

STATE_FILE = DATA_DIR / "watchdog_state.json"
COMPRESS_LOG = DATA_DIR / "headroom_compress_log.jsonl"
STOP_LOG = DATA_DIR / "headroom_stop_log.jsonl"

# 阈值
LARGE_TOOL_CHARS = 3000
LARGE_TOOL_TOKENS = 800

# 添加 core/ 到路径以加载 compact_engine
CORE_DIR = SKILL_DIR.parent.parent.parent / "core"
sys.path.insert(0, str(CORE_DIR))


def _load_engine():
    """延迟加载 CompactEngine"""
    from compact_engine import CompactEngine
    session_file = os.environ.get("DEEPCODE_SESSION_FILE", "")
    if not session_file:
        # 尝试自动发现
        home = os.environ.get("HOME", os.environ.get("USERPROFILE", ""))
        projects = Path(home) / ".deepcode" / "projects"
        if projects.exists():
            for proj_dir in projects.iterdir():
                if proj_dir.is_dir():
                    files = sorted(proj_dir.glob("*.jsonl"),
                                   key=lambda f: f.stat().st_mtime, reverse=True)
                    if files:
                        session_file = str(files[0])
                        break
    return CompactEngine(session_file=session_file)


# ══════════════════════════════════════════════
# PostToolUse: 单文本压缩
# ══════════════════════════════════════════════

def handle_post_tool_use():
    """PostToolUse hook — 拦截大工具返回结果并压缩"""
    tool_name = os.environ.get("TOOL_NAME", "unknown")
    tool_result = ""

    # stdin 优先
    if not sys.stdin.isatty():
        try:
            tool_result = sys.stdin.read()
        except Exception:
            pass

    if not tool_result:
        tool_result = os.environ.get("TOOL_RESULT", "")

    if not tool_result:
        return

    chars = len(tool_result)
    tokens = _estimate_tokens(tool_result)

    if chars < LARGE_TOOL_CHARS and tokens < LARGE_TOOL_TOKENS:
        return

    # ── 压缩 ──
    try:
        from compact_engine import CompactEngine
        result = CompactEngine.compress_single(tool_result)
    except ImportError:
        result = _fallback_compress(tool_result)

    compressed = result.get("compressed", tool_result)
    saved = result.get("saved_tokens", 0)
    ratio = result.get("ratio", 0)

    if saved <= 0:
        return

    # ── 日志 ──
    _log_compress(tool_name, chars, tokens, result)

    # ── 输出压缩结果到 stdout ──
    header = (
        f"\n[HEADROOM] 工具 [{tool_name}] 返回 {chars} 字符 "
        f"(~{_fmt(tokens)}t), 自动压缩节省 ~{_fmt(saved)}t ({ratio}%)\n"
        f"{'─' * 40}\n"
    )
    print(header + compressed, flush=True)

    # ── stderr 通知 ──
    print(f"[HEADROOM] PostToolUse: {tool_name} — 节省 {_fmt(saved)}t ({ratio}%)",
          file=sys.stderr, flush=True)


# ══════════════════════════════════════════════
# Stop: 会话级压缩
# ══════════════════════════════════════════════

def handle_stop():
    """Stop hook — 会话轮次结束后检查水位并触发 compact"""
    try:
        engine = _load_engine()
    except Exception as e:
        print(f"[HEADROOM] Stop hook: 无法加载引擎: {e}", file=sys.stderr)
        return

    if not engine.session_file:
        print("[HEADROOM] Stop hook: 找不到会话文件，跳过", file=sys.stderr)
        return

    # 检查水位
    watermark = engine.get_watermark()
    token_usage = engine.get_token_usage()

    # 记录状态
    _update_state(watermark, token_usage)

    # 低于阈值不做任何事
    if watermark < 0.70:
        return

    # 选择压缩级别
    if watermark >= 0.95:
        level = "deep"
    elif watermark >= 0.85:
        level = "compact"
    else:
        level = "micro"

    # 执行压缩
    try:
        result = engine.compact(level)
    except Exception as e:
        print(f"[HEADROOM] Stop hook: compact 失败: {e}", file=sys.stderr)
        return

    # 记录
    _log_stop(watermark, level, result)

    action = result.get("action", "error")
    saved = result.get("tokens_saved", 0)
    count = result.get("compacted_messages", 0)

    if action == "compact" and saved > 0:
        print(
            f"[HEADROOM] Stop: 水位 {watermark*100:.0f}% 触发 {level} compact, "
            f"压缩 {count} 条消息, 节省 ~{_fmt(saved)}t",
            file=sys.stderr, flush=True
        )


# ══════════════════════════════════════════════
# 辅助函数
# ══════════════════════════════════════════════

def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    chinese = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    other = len(text) - chinese
    return int(chinese * 2.0 + other * 0.4)


def _fmt(n: int) -> str:
    return f"{n/1000:.1f}K" if n >= 1000 else str(n)


def _log_compress(tool_name: str, chars: int, tokens: int, result: dict):
    entry = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tool": tool_name,
        "original_chars": chars,
        "original_tokens": tokens,
        "compressed_tokens": result.get("compressed_tokens", 0),
        "saved_tokens": result.get("saved_tokens", 0),
        "ratio": result.get("ratio", 0),
    }
    with open(COMPRESS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _log_stop(watermark: float, level: str, result: dict):
    entry = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "watermark": f"{watermark:.1%}",
        "level": level,
        "action": result.get("action", "?"),
        "compacted": result.get("compacted_messages", 0),
        "saved": result.get("tokens_saved", 0),
    }
    with open(STOP_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _update_state(watermark: float, token_usage: int):
    try:
        if STATE_FILE.exists():
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        else:
            state = {"history": []}

        state["last_check"] = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "watermark": f"{watermark:.1%}",
            "token_usage": token_usage,
        }
        state["history"].append(state["last_check"])
        state["history"] = state["history"][-30:]

        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    except Exception:
        pass


def _fallback_compress(text: str) -> dict:
    """无 compact_engine 时的简单回退压缩"""
    chars = len(text)
    tokens = _estimate_tokens(text)
    if chars <= 2000:
        return {"compressed": text, "original_tokens": tokens,
                "compressed_tokens": tokens, "saved_tokens": 0, "ratio": 0}
    truncated = text[:2000] + f"\n[... 截断: {chars} 字符总计, 显示前 2000]"
    comp_tokens = _estimate_tokens(truncated)
    return {"compressed": truncated, "original_tokens": tokens,
            "compressed_tokens": comp_tokens, "saved_tokens": max(0, tokens - comp_tokens),
            "ratio": round(max(0, tokens - comp_tokens) / tokens * 100, 1)}


# ══════════════════════════════════════════════
# 入口
# ══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="post_tool_use",
                        choices=["post_tool_use", "stop"],
                        help="触发模式")
    args = parser.parse_args()

    if args.mode == "stop":
        handle_stop()
    else:
        handle_post_tool_use()
