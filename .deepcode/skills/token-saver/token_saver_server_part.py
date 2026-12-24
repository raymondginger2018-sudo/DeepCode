"""
Token Saver MCP Server v6.0 — HEADROOM 透明压缩引擎
====================================================
模仿 Claude Code Context Compact，会话感知 + 结构化数据压缩 + 零 LLM 参与。

核心能力:
  - HEADROOM 一站式上下文压缩 (headroom.py)
  - 跨会话记忆管理（SQLite + TTL 过期）
  - Token 用量估算 + 节省报告
  - Watchdog 会话 Token 跟踪

v6.0 变更:
  🆕 headroom        — 一站式上下文压缩 (取代 v5.x 的多个压缩工具)
  ❌ compress_context — 废弃 (LLM 手动压缩 → post-tool hook 自动透明压缩)
  ❌ auto_compress    — 废弃 (合并到 headroom)
  ❌ micro_compact    — 废弃 (合并到 headroom)
  ❌ auto_protect     — 废弃 (合并到 headroom)
  ❌ set_budget       — 废弃 (不再需要)
  ❌ usage_stats      — 废弃 (合并到 savings_report)
"""


import json
import sys
import os
import math
import time
import re
import sqlite3
import uuid
from datetime import datetime, timedelta
from collections import defaultdict
import re


def tool_auto_protect(args: dict) -> dict:
    """
    预任务守卫 v1.0 — 一站式水位检查+自动压缩。
    
    在每次大任务前调用，自动：
      1. 检查 watchdog Token 水位
      2. 如果 >70%，自动从会话 JSONL 压缩工具结果
      3. 报告剩余预算和行动建议
    
    这是 LLM 应该在"每次任务开始前"调用的核心工具。
    替代之前需要手动组合 watchdog + auto_compress + compress_context 的繁琐流程。
    """
    mode = args.get("mode", "check")  # check / force_compress / dry_run
    budget = args.get("budget", 0)    # 0=使用全局预算
    
    # 1. 读取 watchdog 状态
    wd_total, wd_count, wd_action = _read_watchdog_tokens()
    
    if wd_total == 0:
        return {
            "protected": False,
            "status": "cold_start",
            "level": "unknown",
            "context_pct": 0,
            "estimated_tokens": 0,
            "action_taken": "none",
            "budget_remaining": budget or MAX_TOKENS_PER_ROUND,
            "detail": "Watchdog 尚未触发 — 这是会话首轮。正常进行，完成1-2轮后 watchdog 会初始化。",
            "hint": "无需操作，正常开始任务"
        }
    
    pct = round(wd_total / MAX_TOKENS_PER_ROUND * 100, 1) if MAX_TOKENS_PER_ROUND > 0 else 0
    
    # 2. 判断水位
    if pct >= PCT_CRITICAL:
        level = "critical"
        action_needed = "extreme_compress"
    elif pct >= PCT_COMPRESS:
        level = "high"
        action_needed = "deep_compress"
    elif pct >= PCT_WARN:
        level = "warn"
        action_needed = "light_compress"
    else:
        level = "ok"
        action_needed = "none"
    
    # 3. 执行保护动作
    action_taken = "none"
    compress_result = None
    
    if mode == "dry_run":
        action_taken = "dry_run"
    elif level != "ok" and mode != "skip":
        # 自动压缩会话中的工具结果
        session_text = _read_session_tool_results()
        if session_text:
            cmode = {"critical": "extreme", "high": "deep", "warn": "light"}.get(level, "light")
            compress_result = tool_compress_context({"text": session_text, "mode": cmode})
            action_taken = f"auto_compressed ({cmode})"
    
    # 4. 计算剩余预算
    remaining = MAX_TOKENS_PER_ROUND - wd_total
    if compress_result and compress_result.get("saved_tokens", 0) > 0:
        remaining += compress_result["saved_tokens"]
    
    return {
        "protected": action_taken != "none",
        "status": "guarded",
        "level": level,
        "context_pct": pct,
        "estimated_tokens": wd_total,
        "max_tokens": MAX_TOKENS_PER_ROUND,
        "response_count": wd_count,
        "action_taken": action_taken,
        "budget_remaining": min(remaining, MAX_TOKENS_PER_ROUND),
        "compress_saved": compress_result.get("saved_tokens", 0) if compress_result else 0,
        "detail": {
            "ok": "✅ Token 充裕 — 可以放心开始大任务",
            "warn": f"⚠️ 已用 {pct}% — 已自动轻度压缩，建议精简工具调用",
            "high": f"🔴 已用 {pct}% — 已自动中度压缩，请精简数据拉取",
            "critical": f"🚨 已用 {pct}% — 已自动重度压缩，请降至最小数据集"
        }.get(level, ""),
        "verdict": "GO" if level in ("ok", "warn") else ("CAUTION" if level == "high" else "STOP_AND_COMPRESS")
    }


def tool_memory(args: dict) -> dict:
    """
    跨会话记忆管理（取代 headroom_memory）
    
    action: save / load / list / delete / clear_expired
    """
    action = args.get("action", "list")
    code = args.get("code", "")
    data = args.get("data", "")
    ttl_days = args.get("ttl_days", 7)
    tags = args.get("tags", "")
    limit = args.get("limit", 20)
    mem_id = args.get("id", "")
    
    if action == "save":
        if not code or not data:
            return {"error": "save 需要 code 和 data 参数"}
        return memory_save(code, data, ttl_days, tags)
    
    elif action == "load":
        if not code:
            return {"error": "load 需要 code 参数"}
        return memory_load(code, limit)
    
    elif action == "list":
        return memory_list(limit)
    
    elif action == "delete":
        if not mem_id:
            return {"error": "delete 需要 id 参数"}
        return memory_delete(mem_id)
    
    elif action == "clear_expired":
        conn = _get_memory_db()
        try:
            before = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            _clean_expired_memory(conn)
            after = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            return {"cleaned": before - after, "remaining": after}
        finally:
            conn.close()
    
    return {"error": f"未知 action: {action}"}


def tool_savings_report(args: dict) -> dict:
    """Token 节省报告（取代 headroom_savings）"""
    days = args.get("days", 30)
    return savings_report(days)


def tool_watchdog(args: dict) -> dict:
    """
    Token 看门狗 v2.1 — 读取通知钩子生成的会话 Token 状态。
    同时输出 raw（仅 BODY 文本）和 calibrated（含系统开销估算）。

    工作流:
      1. notify 钩子 (token_hook.py) 在每轮任务完成后运行
      2. 累积 Token 计数（raw + calibrated）写入 watchdog_state.json
      3. LLM 调用 watchdog 检查状态
      4. 如果 action="compress"，LLM 调用 compress_context 并重置计数器
    """
    import os
    state_file = os.path.join(MEMORY_DB_DIR, "watchdog_state.json")
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        return {
            "watchdog": "idle",
            "session_total_tokens": 0,
            "calibrated_total_tokens": 0,
            "response_count": 0,
            "action": "none",
            "note": "No watchdog state yet — token_hook.py notify script may not be configured"
        }

    total_raw = state.get("session_total_tokens", 0)
    total_cal = state.get("calibrated_total_tokens", total_raw)
    action = state.get("last_action", "none")
    history = state.get("history", [])
    last_entries = history[-3:] if history else []

    gap = total_cal - total_raw
    accuracy_note = (
        f"校准值比原始值高 {gap}t（系统提示词+工具调用等隐式开销）" if gap > 2000 else
        f"校准值比原始值高 {gap}t" if gap > 500 else
        "原始值接近校准值"
    )

    return {
        "watchdog": "active",
        "token_count": {
            "raw_bodies_only": total_raw,
            "calibrated_estimate": total_cal,
            "overhead": max(gap, 0),
        },
        "response_count": state.get("response_count", 0),
        "action": action,
        "recent_state": last_entries,
        "compress_log": str(os.path.join(MEMORY_DB_DIR, "watchdog_compress_log.jsonl")),
        "accuracy_note": accuracy_note,
        "instruction": "Run compress_context NOW" if action == "compress" else
                       "Approaching threshold — consider compress_context" if action == "warn" else
                       "All clear — no compression needed"
    }


def tool_headroom(args: dict) -> dict:
    """
    HEADROOM 透明上下文压缩 — v6.0 核心工具。
    模仿 Claude Code Context Compact 的会话感知压缩。

    一次调用完成：
      1. 读取会话 JSONL
      2. 识别大工具结果 → 自动压缩
      3. 旧轮次折叠 → 保留关键信息
      4. 结构化数据感知 → JSON/表格统计摘要
      5. 返回压缩后的完整上下文

    Args:
        mode: auto/light/deep/extreme（默认 auto）
        keep_turns: 保留最近 N 轮完整（默认自动）
        session_file: 会话 JSONL 路径（留空=自动发现）
        context_window: 上下文窗口大小（默认 16000）

    Returns:
        compact_context, saved_tokens, compression_ratio, action, stats
    """
    import os as _os

    mode = args.get("mode", "auto")
    keep_turns = args.get("keep_turns")
    context_window = args.get("context_window", 16000)
    session_file = args.get("session_file", "")

    # 自动发现会话文件
    if not session_file:
        session_file = _os.environ.get("DEEPCODE_SESSION_FILE", "")
    if not session_file:
        # 尝试从 watchdog 状态获取
        import json as _json
        state_file = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "data", "watchdog_state.json")
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                state = _json.load(f)
            session_file = state.get("last_session_file", "")
        except Exception:
            pass
    if not session_file:
        # 查找最新会话文件
        from pathlib import Path as _Path
        projects_dir = _Path.home() / ".deepcode" / "projects" / "F-DEEPCODE"
        if projects_dir.exists():
            files = sorted(projects_dir.glob("*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)
            if files:
                session_file = str(files[0])

    if not session_file or not _os.path.exists(session_file):
        # 尝试规范化路径（处理 Windows/Git Bash 混用斜杠）
        if session_file:
            normalized = _os.path.normpath(session_file)
            if normalized != session_file and _os.path.exists(normalized):
                session_file = normalized
            else:
                return {
                    "error": "session_file_not_found",
                    "tried_path": session_file,
                    "note": "无法找到会话 JSONL 文件。请指定 session_file 参数，"
                            "或确保 DEEPCODE_SESSION_FILE 环境变量已设置。"
                }
        else:
            return {
                "error": "session_file_not_found",
                "note": "无法找到会话 JSONL 文件。请指定 session_file 参数，"
                        "或确保 DEEPCODE_SESSION_FILE 环境变量已设置。"
            }

    if not _HEADROOM_AVAILABLE:
        return {
            "error": "headroom_module_not_available",
            "note": "headroom.py 模块未找到。请确保 headroom.py 与 token_saver_server.py 在同一目录。"
        }

    result = _headroom_compress(
        session_file,
        mode=mode,
        keep_turns=keep_turns,
        context_window=context_window,
    )

    return {
        "version": "6.0",
        "engine": "HEADROOM",
        "session_file": session_file,
        "mode": result["mode"],
        "action": result["action"],
        "context_usage_pct": result["context_usage_pct"],
        "context_window": result["context_window"],
        "original_tokens": result["original_tokens"],
        "compressed_tokens": result["compressed_tokens"],
        "saved_tokens": result["saved_tokens"],
        "compression_ratio": result["compression_ratio"],
        "stats": result["stats"],
        "instruction": result["instruction"],
        "compact_context": result["compact_context"],
        "note": "HEADROOM v6.0: 一次调用 = 旧版 watchdog + auto_compress + compress_context + auto_protect 的全部功能"
    }


def make_result(request: dict, result: dict) -> dict:
    """Wrap result in JSON-RPC 2.0 response."""
    return {
        "jsonrpc": "2.0",
        "id": request.get("id"),
        "result": result
    }


def make_error(request: dict, code: int, message: str) -> dict:
    """Wrap error in JSON-RPC 2.0 error response."""
    return {
        "jsonrpc": "2.0",
        "id": request.get("id"),
        "error": {"code": code, "message": message}
    }


def handle_request(request: dict) -> dict:
    method = request.get("method", "")
    
    if method == "initialize":
        return make_result(request, {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "token-saver", "version": "6.0.0"}
        })
    
    elif method == "tools/list":
        tools_list = [
            {
                "name": name,
                "description": info["description"],
                "inputSchema": info.get("input_schema", {"type": "object", "properties": {}})
            }
            for name, info in TOOLS.items()
        ]
        return make_result(request, {"tools": tools_list})
    
    elif method == "tools/call":
        tool_name = request.get("params", {}).get("name", request.get("tool", ""))
        args = request.get("params", {}).get("arguments", request.get("arguments", {}))
        if tool_name in TOOLS:
            _increment_usage(tool_name)  # v5.1: 用量计数
            result = TOOLS[tool_name]["handler"](args)
            return make_result(request, {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]
            })
        return make_error(request, -32601, f"Unknown tool: {tool_name}")
    
    elif method == "notifications/initialized":
        return None  # No response needed for notifications
    
    elif method == "ping":
        return make_result(request, {})
    
    return make_error(request, -32601, f"Unknown method: {method}")
