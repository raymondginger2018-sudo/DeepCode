from .token_saver_mcp_server_common import COST_IN, COST_OUT, DB_PATH, _connect, _init_db, health, prewarm, stats, summarize, trim_tool_output, KEEP_RECENT_ROUNDS, MAX_SUMMARY_TOKENS, THRESHOLD_L2, THRESHOLD_SKIP, TRIM_HEAD_LINES, TRIM_TAIL_LINES, _CODE_BLOCK_RE, _SUMMARY_SYSTEM, _backend, _enforce_entities, _ratio_result, _record, _remote, _truncate_json_text, cache_lookup, cache_stats, cache_store, entities_to_guard_text, estimate_tokens, extract_entities, mcp, CACHE_DB, DeepSeekBackend, LLMBackend, TRIM_MAX_ITEMS, _CJK_RE, _ENTITY_PATTERNS, _hash_key, _norm, _similarity, DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEEPSEEK_MODEL, MODEL, OLLAMA_HOST

# -*- coding: utf-8 -*-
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

# Windows 控制台默认 GBK,统一 stdout/stderr 为 UTF-8,防中文/¥ 崩溃
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from pathlib import Path

# 共享 Ollama 接入层 (core/ollama_client.py) — 统一小脑/router_cascade/token_saver/ollama-mcp 的 HTTP 调用
if __package__ in (None, ""):
    _ROOT = Path(__file__).resolve().parents[2]
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
from core.ollama_client import chat as _oc_chat
from core.ollama_client import status as _oc_status
from mcp.server.fastmcp import FastMCP



# ════════════════════════════════════════════════════════════════
# 配置(env 可覆盖)
# ════════════════════════════════════════════════════════════════


# 云端深度摘要 (DeepSeek API, 可选) — 日常走本地 3b, deep=True 走云端高质量

# 安全改进：验证 API 基址是否为可信主机
ALLOWED_API_HOSTS = {
    "api.deepseek.com",
    "api.xiaomimimo.com",
    "token-plan-cn.xiaomimimo.com",
    "api.scnet.cn",
}


def _validate_api_host(base_url: str) -> bool:
    """验证 API 基址是否为可信主机"""
    try:
        from urllib.parse import urlparse

        parsed = urlparse(base_url)
        hostname = parsed.hostname or ""
        # 检查主机名是否在白名单中
        for allowed_host in ALLOWED_API_HOSTS:
            if hostname == allowed_host or hostname.endswith("." + allowed_host):
                return True
        return False
    except Exception:
        return False


# 验证 API 基址
if DEEPSEEK_BASE_URL and not _validate_api_host(DEEPSEEK_BASE_URL):
    print(f"警告：API 基址 {DEEPSEEK_BASE_URL} 不在可信主机白名单中")
    # 可以选择拒绝使用或使用默认值
    # DEEPSEEK_BASE_URL = "https://api.deepseek.com"

# 压缩阈值(tokens)与分层

# 成本表(¥/百万 tokens,用于记账换算)

# 工具输出裁剪默认值

os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
os.makedirs(os.path.dirname(CACHE_DB), exist_ok=True)

# ════════════════════════════════════════════════════════════════
# Token 估算(中英混合规则,无外部依赖)
# ════════════════════════════════════════════════════════════════





def count_effective_tokens(messages: List[Dict[str, str]]) -> int:
    return sum(estimate_tokens(m.get("content", "")) for m in messages)


# ════════════════════════════════════════════════════════════════
# 实体保护层(正则抽取,压缩时强制保留)
# ════════════════════════════════════════════════════════════════









# ════════════════════════════════════════════════════════════════
# 规则压缩器(纯本地,零延迟,零损耗控制)
# ════════════════════════════════════════════════════════════════









def dedupe_repeated(text: str) -> str:
    """删除连续重复行(工具结果重复输出的常见形态)。"""
    lines = text.splitlines()
    out = []
    prev = None
    dup = 0
    for ln in lines:
        if ln == prev:
            dup += 1
        else:
            if dup >= 3:
                out.append("…<%d duplicate lines>…" % dup)
            out.append(ln)
            prev, dup = ln, 0
    if dup >= 3:
        out.append("…<%d duplicate lines>…" % dup)
    return "\n".join(out)


# ════════════════════════════════════════════════════════════════
# LLM 后端(Ollama 通道,带降级)
# ════════════════════════════════════════════════════════════════







# ════════════════════════════════════════════════════════════════
# SQLite 存储(缓存 + 记账)
# ════════════════════════════════════════════════════════════════








# ════════════════════════════════════════════════════════════════
# 语义缓存(精确 hash + Jaccard 相似度近似)
# ════════════════════════════════════════════════════════════════














# ════════════════════════════════════════════════════════════════
# 分层压缩(核心)
# ════════════════════════════════════════════════════════════════



def _parse_messages(raw: Any) -> List[Dict[str, str]]:
    if isinstance(raw, str):
        raw = raw.strip()
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list) and all(
                    isinstance(m, dict) for m in parsed
                ):
                    return [
                        {
                            "role": str(m.get("role", "user")),
                            "content": str(m.get("content", "")),
                        }
                        for m in parsed
                    ]
            except (ValueError, TypeError):
                pass
        return [{"role": "user", "content": raw}]
    if isinstance(raw, list):
        return [
            {"role": str(m.get("role", "user")), "content": str(m.get("content", ""))}
            for m in raw
            if isinstance(m, dict)
        ]
    return [{"role": "user", "content": str(raw)}]


def _rule_compress_message(content: str) -> str:
    """消息级规则压缩:工具输出裁剪 + 重复行删除。"""
    out = trim_tool_output(
        content, head_lines=TRIM_HEAD_LINES, tail_lines=TRIM_TAIL_LINES, keep_code=True
    )
    if out["ratio"] > 0.05:
        return out["text"]
    return dedupe_repeated(content)


def compress_context(
    raw: Any,
    keep_recent: int = KEEP_RECENT_ROUNDS,
    force_level: Optional[int] = None,
    deep: bool = False,
) -> Dict[str, Any]:
    """分层压缩对话历史。

    层级:
      skip — 低于阈值,原文返回
      L1   — 规则裁剪(工具输出/重复),零延迟
      L2/L3 — LLM 摘要(带实体保护),后端不可用则退回规则
    双通道: deep=False 本地(零成本); deep=True 云端 DeepSeek(高质量)。
    """
    messages = _parse_messages(raw)
    if not messages:
        return {"ok": False, "error": "empty input"}

    total_tokens = count_effective_tokens(messages)
    if total_tokens < THRESHOLD_SKIP and force_level is None:
        return {
            "ok": True,
            "text": raw
            if isinstance(raw, str)
            else json.dumps(messages, ensure_ascii=False),
            "original_tokens": total_tokens,
            "compressed_tokens": total_tokens,
            "saved_tokens": 0,
            "ratio": 0.0,
            "level": "skip",
            "mode": "none",
        }

    # 实体保护:从全部内容抽取,摘要时强制保留
    full_text = "\n".join(m.get("content", "") for m in messages)
    entities = extract_entities(full_text)
    guard = entities_to_guard_text(entities)

    # 分层:最近 keep_recent 轮保留原文,其余压缩
    n = len(messages)
    recent = messages[n - keep_recent * 2 :] if n > keep_recent * 2 else messages
    older = messages[: n - keep_recent * 2] if n > keep_recent * 2 else []

    recent_text = "\n".join("[%s] %s" % (m["role"], m["content"]) for m in recent)

    if not older:
        # 全部是最近轮次 → 只做规则裁剪
        parts = [m["content"] for m in recent]
        compressed = "\n".join(_rule_compress_message(p) for p in parts)
        mode, level = "rule", "L1"
    else:
        older_text = "\n".join("[%s] %s" % (m["role"], m["content"]) for m in older)
        # 先规则裁剪老消息(工具输出大 JSON 用规则,省 LLM 负担)
        older_ruled = "\n".join(_rule_compress_message(m["content"]) for m in older)

        # 缓存闭环: 相同老历史直接命中压缩摘要 (免 LLM)
        cache_hit = cache_lookup(older_text) if len(older_text) >= 200 else None
        if cache_hit:
            compressed = cache_hit["value"]
            mode, level = "cache", "L2"
        else:
            summary = None
            mode = "llm"
            # 双通道: deep → 云端优先; 日常 → 本地
            if deep and _remote.available():
                summary = _remote.chat(
                    system=_SUMMARY_SYSTEM
                    + ("\n必须保留的实体:\n" + guard if guard else ""),
                    user="压缩以下对话历史(保留关键事实/决定/数字/代码):\n\n"
                    + older_ruled[:20000],
                    max_tokens=MAX_SUMMARY_TOKENS,
                )
                mode = "deep"
            if (
                summary is None
                and _backend.model_ready()
                and (force_level is None or force_level >= 2)
            ):
                summary = _backend.chat(
                    system=_SUMMARY_SYSTEM
                    + ("\n必须保留的实体:\n" + guard if guard else ""),
                    user="压缩以下对话历史(保留关键事实/决定/数字/代码):\n\n"
                    + older_ruled[:20000],
                    max_tokens=MAX_SUMMARY_TOKENS,
                )
            if summary:
                compressed = "[摘要] " + _enforce_entities(summary["text"], entities)
                level = "L2" if total_tokens < 12000 else "L3"
                # 自动回填缓存 (下次同历史直接命中)
                cache_store(older_text, compressed)
            else:
                compressed = older_ruled
                mode, level = "rule", "L1"

    out_text = compressed + "\n\n--- 最近对话(原文) ---\n" + recent_text
    out_tokens = estimate_tokens(out_text)
    saved = max(0, total_tokens - out_tokens)

    _record(
        "compress_context",
        saved,
        mode,
        total_tokens,
        out_tokens,
        "level=%s entities=%d" % (level, sum(len(v) for v in entities.values())),
    )

    return {
        "ok": True,
        "text": out_text,
        "original_tokens": total_tokens,
        "compressed_tokens": out_tokens,
        "saved_tokens": saved,
        "ratio": round(saved / total_tokens, 4) if total_tokens else 0,
        "level": level,
        "mode": mode,
        "entities_guarded": sum(len(v) for v in entities.values()),
    }


# ════════════════════════════════════════════════════════════════
# FastMCP 工具层
# ════════════════════════════════════════════════════════════════




@mcp.tool()
def estimate_tokens_tool(text: str) -> Dict[str, Any]:
    """估算文本 token 数(本地规则,无外部依赖)。"""
    n = estimate_tokens(text)
    return {
        "text_chars": len(text),
        "estimated_tokens": n,
        "cjk_chars": len(_CJK_RE.findall(text)),
    }


@mcp.tool()
def extract_entities_tool(text: str) -> Dict[str, Any]:
    """提取保护实体:股票代码/文件路径/数字/UUID/哈希等。密钥类脱敏。"""
    ent = extract_entities(text)
    return {"entities": ent, "total": sum(len(v) for v in ent.values())}


@mcp.tool()
def trim_tool_output_tool(
    text: str,
    head_lines: int = TRIM_HEAD_LINES,
    tail_lines: int = TRIM_TAIL_LINES,
    keep_code: bool = True,
) -> Dict[str, Any]:
    """裁剪工具输出:JSON 结构化截断/文本头尾保留/代码块保护。零延迟。"""
    res = trim_tool_output(text, head_lines, tail_lines, keep_code)
    saved_tokens = estimate_tokens(text) - estimate_tokens(res["text"])
    _record("trim_tool_output", max(0, saved_tokens), res["mode"])
    return res




@mcp.tool()
def compress_context_tool(
    raw: Any,
    keep_recent: int = KEEP_RECENT_ROUNDS,
    force_level: Optional[int] = None,
    deep: bool = False,
) -> Dict[str, Any]:
    """分层压缩对话历史(核心工具)。
    raw: 消息列表 JSON 或纯文本。
    force_level: 1=仅规则, 2+=强制 LLM 摘要。
    deep: True 走云端 DeepSeek(高质量,按量计费); False 走本地(零成本)。
    """
    return compress_context(raw, keep_recent, force_level, deep=deep)


@mcp.tool()
def cache_lookup_tool(key_text: str, sim_threshold: float = 0.82) -> Dict[str, Any]:
    """语义缓存查询:精确 hash + 相似度近似。命中返回缓存值。"""
    hit = cache_lookup(key_text, sim_threshold)
    if hit:
        return hit
    return {"hit": False}


@mcp.tool()
def cache_store_tool(key_text: str, value: str) -> Dict[str, Any]:
    """写入语义缓存。"""
    return cache_store(key_text, value)


@mcp.tool()
def cache_stats_tool() -> Dict[str, Any]:
    """缓存统计:条目数/命中次数。"""
    return cache_stats()




@mcp.tool()
def record_llm_call(
    input_tokens: int = 0,
    output_tokens: int = 0,
    saved_tokens: int = 0,
    mode: str = "llm",
    op: str = "call",
    detail: str = "",
) -> Dict[str, Any]:
    """全量记账: 记录一次 LLM 调用消耗。供外部每次调用前后调用。

    input_tokens: 本次调用输入 tokens (含 history)
    output_tokens: 本次调用输出 tokens
    saved_tokens: 本次因缓存/压缩节省的 tokens (0 表示未节省)
    mode: llm / cache / rule / local / cloud
    op: call / compress / cache_hit / summarize
    返回累计统计, 便于外部展示。
    """
    if input_tokens < 0 or output_tokens < 0 or saved_tokens < 0:
        return {"error": "tokens 不能为负"}
    _record(
        op, saved_tokens, mode=mode, inp=input_tokens, out=output_tokens, detail=detail
    )
    return stats()








# ════════════════════════════════════════════════════════════════
# CLI 入口(供 PreCompact hook 等脚本直接调用)
# ════════════════════════════════════════════════════════════════





try:
    from .token_saver_mcp_server_part import weekly_report, weekly_report_md, _cli
except ImportError:
    from token_saver_mcp_server_part import weekly_report, weekly_report_md, _cli

if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        _cli()
    else:
        mcp.run()
