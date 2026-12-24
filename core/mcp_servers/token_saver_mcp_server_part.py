try:
    from .token_saver_mcp_server_common import (
        COST_IN,
        COST_OUT,
        DB_PATH,
        _connect,
        _init_db,
        health,
        prewarm,
        stats,
        summarize,
        trim_tool_output,
    )
except ImportError:
    from token_saver_mcp_server import (
        COST_IN,
        COST_OUT,
        DB_PATH,
        _connect,
        _init_db,
        health,
        prewarm,
        stats,
        summarize,
        trim_tool_output,
    )

"""
█▀█ █▀█ █▀█ █▀█ █▀▀ █▀▀ █▀▄▀█ █▀▀ █▀█
█▄█ █▀▄ █▄█ █▄█ █▄▄ █▄▄ █░▀░█ ██▄ █▄█

Token-Saver-MCP · 纯本地 Token 压缩引擎
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  在线轨(毫秒级·零 LLM)   语义缓存 / 工具输出裁剪 / 实体保护
  离线轨(后台·小模型)     分层摘要压缩 (Ollama + Qwen2.5-3B)

  降级设计:LLM 后端不可用时自动退化为纯规则模式,绝不报错。

  工具清单:
    health            → 后端/模型/缓存状态
    estimate_tokens   → 本地 token 估算
    extract_entities  → 实体提取(保护层)
    compress_context  → 分层压缩对话历史(核心)
    summarize         → 单段文本摘要
    trim_tool_output  → 工具输出裁剪(零延迟)
    cache_lookup      → 语义缓存查询
    cache_store       → 写入缓存
    cache_stats       → 缓存统计
    stats             → token 节省记账
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""


import os
import re
import json
import time
import hashlib
import sqlite3
import sys
import urllib.request
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any
from pathlib import Path
from core.ollama_client import chat as _oc_chat
from core.ollama_client import status as _oc_status
from mcp.server.fastmcp import FastMCP


def weekly_report(weeks: int = 8) -> Dict[str, Any]:
    """Token 节省周报:按周聚合 saved/ops/金额,附带操作分布。"""
    try:
        conn = _connect(DB_PATH)
        _init_db(conn)
        rows = conn.execute(
            "SELECT strftime('%Y-W%W', ts) AS wk,"
            " COUNT(*) AS ops,"
            " SUM(saved_tokens) AS saved,"
            " SUM(input_tokens) AS inp,"
            " SUM(output_tokens) AS out"
            " FROM accounting GROUP BY wk ORDER BY wk DESC LIMIT ?",
            (weeks,),
        ).fetchall()
        by_op = conn.execute(
            "SELECT op, COUNT(*), COALESCE(SUM(saved_tokens),0)"
            " FROM accounting GROUP BY op ORDER BY 3 DESC"
        ).fetchall()
        conn.close()
        series = [
            {
                "week": w,
                "ops": o,
                "saved_tokens": s,
                "input_tokens": i,
                "output_tokens": oo,
            }
            for w, o, s, i, oo in rows
        ]
        total_saved = sum(s["saved_tokens"] for s in series)
        return {
            "weeks": series,
            "by_op": [{"op": o, "ops": c, "saved_tokens": s} for o, c, s in by_op],
            "total_saved_tokens": total_saved,
            "estimated_cost_saved_yuan": round(total_saved / 1e6 * COST_IN, 4),
            "cost_rate": "¥%s/M input, ¥%s/M output" % (COST_IN, COST_OUT),
        }
    except Exception as e:
        return {"error": str(e)}


def weekly_report_md(weeks: int = 8) -> str:
    """周报的 Markdown 表格形式(便于贴到聊天/文档)。"""
    r = weekly_report(weeks)
    if "error" in r:
        return "周报生成失败: %s" % r["error"]
    lines = ["## 📊 Token-Saver 周报", ""]
    lines.append("| 周 | 操作数 | 节省 token | 输入 token | 输出 token |")
    lines.append("|:--|--:|--:|--:|--:|")
    for w in r["weeks"]:
        lines.append(
            "| %s | %d | %d | %d | %d |"
            % (
                w["week"],
                w["ops"],
                w["saved_tokens"],
                w["input_tokens"],
                w["output_tokens"],
            )
        )
    if not r["weeks"]:
        lines.append("| (暂无数据) | 0 | 0 | 0 | 0 |")
    lines.append("")
    lines.append(
        "**累计节省**: %s token ≈ ¥%.4f"
        % (r["total_saved_tokens"], r["estimated_cost_saved_yuan"])
    )
    if r["by_op"]:
        lines.append("")
        lines.append(
            "**按操作**: "
            + " | ".join(
                "%s×%d(省%s)" % (o["op"], o["ops"], o["saved_tokens"])
                for o in r["by_op"]
            )
        )
    return "\n".join(lines)


def _cli() -> None:
    import sys

    args = sys.argv[1:]
    if not args:
        print(
            "usage: python token_saver_mcp_server.py --cli {health|stats|summarize|trim|prewarm|weekly} [args]"
        )
        return
    if args[0] == "--cli":
        args = args[1:]
    cmd = args[0] if args else "health"
    if cmd == "health":
        print(json.dumps(health(), ensure_ascii=False, indent=2))
    elif cmd == "stats":
        print(json.dumps(stats(), ensure_ascii=False, indent=2))
    elif cmd == "summarize" and len(args) >= 2:
        print(json.dumps(summarize(args[1]), ensure_ascii=False, indent=2))
    elif cmd == "trim" and len(args) >= 2:
        print(json.dumps(trim_tool_output(args[1]), ensure_ascii=False, indent=2))
    elif cmd == "prewarm":
        print(json.dumps(prewarm(), ensure_ascii=False, indent=2))
    elif cmd == "weekly":
        weeks = int(args[1]) if len(args) >= 2 and args[1].isdigit() else 8
        if len(args) >= 2 and args[1] in ("md", "markdown", "--md"):
            print(weekly_report_md(weeks))
        else:
            print(json.dumps(weekly_report(weeks), ensure_ascii=False, indent=2))
    else:
        print(json.dumps({"error": "unknown cmd"}, ensure_ascii=False))
