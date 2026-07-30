#!/usr/bin/env python3
"""
HEADROOM v1.0 — 透明上下文压缩引擎
====================================
模仿 Claude Code Context Compact 的会话感知压缩。

核心设计:
  - 读取会话 JSONL，理解对话结构
  - 保留最近 N 轮完整内容
  - 旧轮次中：压缩大工具结果、保留用户问题、摘要助手回复
  - 结构化数据感知：JSON/表格/CSV 用统计摘要替代原始数据

与 v5.x 的本质区别:
  v5.x: LLM 手动调用 watchdog → compress_context → 自己管理压缩
  v6.0: headroom() 一次调用返回压缩后的完整上下文，透明无感

用法:
  from headroom import headroom, estimate_tokens
  result = headroom(session_file, mode="auto")
  print(result["compact_context"])  # 压缩后的上下文文本
  print(result["stats"])            # {"saved_tokens": 12345, "ratio": 0.65, ...}
"""

import json
import os
import re
import math
import sys
from pathlib import Path
from typing import Optional


# ══════════════════════════════════════════════
# Token 估算（从 token_saver_server.py 提取）
# ══════════════════════════════════════════════

def _detect_code_type(text: str) -> str:
    """检测代码/数据的主要类型"""
    if re.search(r'\b(def|class|async\s+def|lambda)\s+\w+', text):
        return "python_func"
    if re.search(r'\b(import|from)\s+\w+', text):
        return "python_import"
    if re.search(r'^\s*[\[\{]', text, re.MULTILINE) and re.search(r'"[^"]*"\s*:', text):
        return "json"
    if re.search(r'<\w+[^>]*>.*</\w+>|<[a-zA-Z]+\s+\w+=', text):
        return "xml"
    if re.search(r'\b(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER)\s', text, re.IGNORECASE):
        return "sql"
    if re.search(r'^[\s]*[a-zA-Z_]\w*\s*=\s*', text, re.MULTILINE):
        return "config"
    indicators = sum(1 for c in text if c in '{}[]()<>:=+-*/|&!@#$%^.,;`')
    if indicators > len(text) * 0.03:
        return "code"
    return "text"


CODE_TYPE_COEFFICIENTS = {
    "python_func": 1.8,
    "python_import": 1.2,
    "json": 1.6,
    "xml": 1.7,
    "sql": 1.4,
    "config": 1.3,
    "code": 1.5,
    "text": 1.0,
}


def estimate_tokens(text: str) -> int:
    """估算文本的 Token 数量"""
    if not text:
        return 0
    chinese = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    code_indicators = sum(1 for c in text if c in '{}[]()<>:=+-*/|&!@#$%^.,;`')
    indent_lines = len(re.findall(r'^[ \t]{4,}', text, re.MULTILINE))
    other = len(text) - chinese

    is_code = bool(indent_lines > 3 or code_indicators > len(text) * 0.05)
    code_type = _detect_code_type(text) if is_code else "text"
    coeff = CODE_TYPE_COEFFICIENTS.get(code_type, 1.5)

    return int(chinese * 2.0 + other * 0.4 * (coeff if is_code else 1.0))


def format_tokens(n: int) -> str:
    if n >= 1000:
        return f"{n/1000:.1f}K"
    return str(n)


# ══════════════════════════════════════════════
# TextRank 语义压缩（从 token_saver_server.py 提取）
# ══════════════════════════════════════════════

def split_sentences(text: str) -> list:
    """中英文混合分句"""
    text = text.replace('\n\n', '。').replace('\n', '。')
    raw = re.split(r'(?<=[。！？.!?\n])\s*', text)
    sentences = []
    for s in raw:
        s = s.strip()
        if len(s) < 3:
            continue
        if not re.search(r'[\u4e00-\u9fff\w]', s):
            continue
        sentences.append(s)
    return sentences if sentences else [text]


def tokenize_cn(text: str) -> set:
    """中文分词：字符二元组 + 英文词"""
    cn_chars = re.findall(r'[\u4e00-\u9fff]', text)
    bigrams = set()
    for i in range(len(cn_chars) - 1):
        bigrams.add(cn_chars[i] + cn_chars[i + 1])
    words = set(re.findall(r'[a-zA-Z]+|\d+', text.lower()))
    return bigrams | words


def sentence_similarity(s1_tokens: set, s2_tokens: set) -> float:
    if not s1_tokens or not s2_tokens:
        return 0
    intersection = len(s1_tokens & s2_tokens)
    union = len(s1_tokens | s2_tokens)
    return intersection / union if union > 0 else 0


def textrank_summarize(text: str, target_ratio: float = 0.3) -> str:
    """
    TextRank 提取式摘要 — 返回压缩后的文本字符串。
    target_ratio: 保留的句子比例（0.3 = 保留 30%）
    """
    sentences = split_sentences(text)
    if len(sentences) <= 3:
        return text

    tokenized = [tokenize_cn(s) for s in sentences]
    n = len(sentences)

    # 相似度矩阵
    sim = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            s = sentence_similarity(tokenized[i], tokenized[j])
            sim[i][j] = s
            sim[j][i] = s

    # 归一化
    for i in range(n):
        row_sum = sum(sim[i])
        if row_sum > 0:
            for j in range(n):
                sim[i][j] /= row_sum

    # PageRank
    d = 0.85
    scores = [1.0 / n] * n
    for _ in range(50):
        new_scores = [(1 - d) / n + d * sum(
            sim[j][i] * scores[j] for j in range(n)
        ) for i in range(n)]
        diff = sum(abs(new_scores[i] - scores[i]) for i in range(n))
        scores = new_scores
        if diff < 1e-6:
            break

    n_keep = max(1, int(n * target_ratio))
    ranked = sorted(range(n), key=lambda i: scores[i], reverse=True)[:n_keep]
    ranked.sort()

    return ''.join(sentences[i] for i in ranked)


# ══════════════════════════════════════════════
# 结构化数据感知压缩
# ══════════════════════════════════════════════

def _is_json_data(text: str) -> bool:
    """检测是否为 JSON 数据（工具返回结果）"""
    stripped = text.strip()
    return (stripped.startswith('{') and stripped.endswith('}')) or \
           (stripped.startswith('[') and stripped.endswith(']'))


def _is_csv_table(text: str) -> bool:
    """检测是否为 CSV/表格数据"""
    lines = text.strip().split('\n')
    if len(lines) < 3:
        return False
    # 检查前几行是否有相同的分隔符模式
    commas = [line.count(',') for line in lines[:5] if line.strip()]
    tabs = [line.count('\t') for line in lines[:5] if line.strip()]
    pipes = [line.count('|') for line in lines[:5] if line.strip()]
    if commas and max(commas) - min(commas) <= 2 and min(commas) >= 2:
        return True
    if tabs and max(tabs) - min(tabs) <= 2 and min(tabs) >= 2:
        return True
    if pipes and max(pipes) - min(pipes) <= 2 and min(pipes) >= 2:
        return True
    return False


def _compress_json(data_text: str, max_items: int = 5) -> str:
    """压缩 JSON 数据为结构化摘要"""
    try:
        data = json.loads(data_text)
    except json.JSONDecodeError:
        return textrank_summarize(data_text, 0.3)

    if isinstance(data, list):
        total = len(data)
        if total == 0:
            return "[空数组]"
        # 提取关键字段
        if isinstance(data[0], dict):
            keys = list(data[0].keys())
            key_fields = [k for k in keys if k in (
                'ts_code', 'trade_date', 'name', 'close', 'open', 'high', 'low',
                'pct_chg', 'vol', 'amount', 'symbol', 'price', 'value',
                'net_amount', 'buy', 'sell', 'rank', 'score'
            )][:6]
            if not key_fields:
                key_fields = keys[:4]

            sample = data[:max_items]
            header = " | ".join(key_fields)
            rows = []
            for item in sample:
                row = " | ".join(str(item.get(k, "-")) for k in key_fields)
                rows.append(f"  {row}")
            rows_str = "\n".join(rows)
            return (
                f"[数据摘要] 共 {total} 条记录，显示前 {max_items} 条:\n"
                f"  {header}\n"
                f"{rows_str}\n"
                f"  ... 还有 {total - max_items} 条"
            )
        else:
            sample = data[:max_items]
            return f"[数据摘要] 共 {total} 项: {sample}..."

    elif isinstance(data, dict):
        # 检测是否为 Tushare 风格响应
        if 'items' in data or 'data' in data:
            items_key = 'items' if 'items' in data else 'data'
            items = data.get(items_key, [])
            fields = data.get('fields', [])
            total = len(items) if isinstance(items, list) else 0
            if total > 0:
                # 自动推断字段名: 优先用 data.fields, 否则从第一条数据提取
                if not fields and isinstance(items[0], dict):
                    fields = list(items[0].keys())
                elif not fields and isinstance(items[0], list):
                    fields = [f"col_{i}" for i in range(len(items[0]))]
                if not fields:
                    fields = ["value"]

                sample = items[:max_items]
                header = " | ".join(fields[:6])
                rows = []
                for item in sample:
                    if isinstance(item, list):
                        row = " | ".join(str(v) for v in item[:6])
                    else:
                        row = " | ".join(str(item.get(f, "-")) for f in fields[:6])
                    rows.append(f"  {row}")
                rows_str = "\n".join(rows)
                label = "Tushare数据" if data.get('fields') else "数据摘要"
                fields_note = f", 字段: {', '.join(fields[:8])}..." if len(fields) > 6 else ""
                return (
                    f"[{label}] 共 {total} 条{fields_note}\n"
                    f"  {header}\n"
                    f"{rows_str}\n"
                    f"  ... 还有 {total - max_items} 条"
                )
        # 普通 dict
        total_keys = len(data)
        key_sample = list(data.keys())[:10]
        return f"[对象摘要] {total_keys} 个键: {key_sample}..."

    return textrank_summarize(data_text, 0.3)


def _compress_table(text: str, max_rows: int = 5) -> str:
    """压缩 CSV/表格数据为统计摘要"""
    lines = text.strip().split('\n')
    total_rows = len(lines) - 1  # 减去表头

    # 检测分隔符
    first = lines[0]
    if first.count(',') >= 2:
        delim = ','
    elif first.count('\t') >= 2:
        delim = '\t'
    elif first.count('|') >= 2:
        delim = '|'
    else:
        delim = ','

    header = first.strip()
    columns = [c.strip() for c in header.split(delim)]

    # 保留表头 + 前几行
    kept = lines[:max_rows + 1]

    # 尝试对数值列计算统计
    numeric_stats = {}
    if total_rows > max_rows:
        for i, col in enumerate(columns):
            values = []
            for line in lines[1:]:
                parts = line.split(delim)
                if i < len(parts):
                    try:
                        values.append(float(parts[i].strip()))
                    except (ValueError, IndexError):
                        break
            if len(values) == total_rows:
                numeric_stats[col] = {
                    "min": round(min(values), 2),
                    "max": round(max(values), 2),
                    "avg": round(sum(values) / len(values), 2),
                }

    stats_lines = []
    if numeric_stats:
        stats_lines.append("  数值列统计:")
        for col, s in numeric_stats.items():
            stats_lines.append(f"    {col}: min={s['min']}, max={s['max']}, avg={s['avg']}")

    return (
        f"[表格摘要] {total_rows} 行 × {len(columns)} 列\n"
        f"  列: {', '.join(columns[:8])}"
        f"{'...' if len(columns) > 8 else ''}\n"
        + '\n'.join(stats_lines) +
        f"\n  前 {max_rows} 行:\n" +
        '\n'.join(f"  {line}" for line in kept)
    )


# ══════════════════════════════════════════════
# HEADROOM 核心：会话感知压缩
# ══════════════════════════════════════════════

# 阈值配置
LARGE_RESULT_THRESHOLD = 2000      # 超过此字符数的大结果
KEEP_RECENT_TURNS = 3               # 保留最近 N 轮完整内容
KEEP_RECENT_TOOLS = 5               # 保留最近 N 个工具结果完整
MAX_SUMMARY_LENGTH = 800            # 单个摘要最大长度

# 上下文窗口
CONTEXT_WINDOW = 16000
PCT_WARN = 40
PCT_COMPRESS = 60
PCT_CRITICAL = 85


def _extract_content(msg: dict) -> str:
    """从消息中提取文本内容"""
    content = msg.get('content', '')
    if isinstance(content, list):
        return ' '.join(
            str(t.get('text', '')) for t in content if isinstance(t, dict)
        )
    return str(content) if content else ''


def _make_summary(role: str, content: str, max_len: int = MAX_SUMMARY_LENGTH) -> str:
    """为一条消息生成摘要"""
    content = content.strip()
    if not content:
        return ""

    tokens = estimate_tokens(content)
    chars = len(content)

    # 短内容直接保留
    if chars <= LARGE_RESULT_THRESHOLD:
        return content

    # 结构化数据：用专用压缩
    if _is_json_data(content):
        summary = _compress_json(content)
    elif _is_csv_table(content):
        summary = _compress_table(content)
    else:
        # 普通文本：TextRank 摘要
        ratio = 0.2 if chars > 10000 else 0.3
        summary = textrank_summarize(content, ratio)

    # 截断过长摘要
    if len(summary) > max_len * 2:
        summary = summary[:max_len * 2] + "\n... [摘要截断]"

    return summary


def _compress_tool_result(content: str, tool_name: str = "") -> str:
    """
    压缩单个工具返回结果。
    返回格式: [tool_name 返回: N 条数据/XXX 字符 → 压缩为 YYY 字符摘要]
    """
    if not content:
        return ""

    orig_chars = len(content)
    orig_tokens = estimate_tokens(content)

    # 不大就不压缩
    if orig_chars <= LARGE_RESULT_THRESHOLD:
        return content

    # 结构化数据优先
    if _is_json_data(content):
        compressed = _compress_json(content)
    elif _is_csv_table(content):
        compressed = _compress_table(content)
    else:
        ratio = 0.2 if orig_chars > 10000 else 0.3
        compressed = textrank_summarize(content, ratio)

    comp_tokens = estimate_tokens(compressed)
    saved = orig_tokens - comp_tokens

    label = tool_name or "tool"
    header = (
        f"[HEADROOM 压缩] {label} 返回了 {orig_chars} 字符 (~{format_tokens(orig_tokens)}t), "
        f"压缩至 {len(compressed)} 字符 (~{format_tokens(comp_tokens)}t), 节省 {format_tokens(saved)}t:\n"
    )
    return header + compressed


def headroom(session_file: str, mode: str = "auto",
             keep_turns: int = None, context_window: int = None) -> dict:
    """
    HEADROOM 透明上下文压缩 — 主入口。

    模仿 Claude Code Context Compact 的行为：
      1. 读取会话 JSONL
      2. 保留最近 N 轮完整内容
      3. 旧轮次中：保留用户问题、压缩大工具结果、摘要助手回复
      4. 返回压缩后的上下文 + 统计信息

    Args:
        session_file: 会话 JSONL 路径
        mode: auto/light/deep/extreme
        keep_turns: 保留最近 N 轮（默认从 mode 推断）
        context_window: 上下文窗口大小（默认 16000）

    Returns:
        {
            "compact_context": str,     # 压缩后的上下文
            "original_tokens": int,     # 原始 Token 数
            "compressed_tokens": int,   # 压缩后 Token 数
            "saved_tokens": int,        # 节省的 Token 数
            "compression_ratio": float, # 压缩比 (0-1)
            "stats": {                  # 详细统计
                "total_messages": int,
                "compressed_messages": int,
                "kept_messages": int,
                "kept_turns": int,
                "tool_results_compressed": int,
                "mode": str,
            },
            "action": str,              # ok/warn/compress/critical
        }
    """
    # 参数处理
    cw = context_window or CONTEXT_WINDOW
    if keep_turns is None:
        keep_turns = {"extreme": 1, "deep": 2, "light": 5, "auto": KEEP_RECENT_TURNS}.get(mode, KEEP_RECENT_TURNS)

    # 读取会话
    if not os.path.exists(session_file):
        return {
            "compact_context": "",
            "original_tokens": 0, "compressed_tokens": 0, "saved_tokens": 0,
            "compression_ratio": 0.0,
            "stats": {"error": "session file not found"},
            "action": "none",
        }

    messages = []
    try:
        with open(session_file, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    messages.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        return {
            "compact_context": "",
            "original_tokens": 0, "compressed_tokens": 0, "saved_tokens": 0,
            "compression_ratio": 0.0,
            "stats": {"error": str(e)},
            "action": "none",
        }

    if not messages:
        return {
            "compact_context": "",
            "original_tokens": 0, "compressed_tokens": 0, "saved_tokens": 0,
            "compression_ratio": 0.0,
            "stats": {"total_messages": 0},
            "action": "none",
        }

    # ── 分轮次 ──
    # 识别用户消息作为轮次边界
    turns = []  # [(user_msg, [assistant_msgs, tool_msgs]), ...]
    current_user = None
    current_assistant_tools = []

    for msg in messages:
        role = msg.get('role', '')
        if role == 'user':
            if current_user is not None:
                turns.append((current_user, current_assistant_tools))
            current_user = msg
            current_assistant_tools = []
        elif role in ('assistant', 'tool'):
            current_assistant_tools.append(msg)
        # system/skill 消息：归入第一轮之前
        elif role in ('system', 'skill') and current_user is None:
            if not turns or turns[0][0] is not None:
                turns.append((None, [msg]))
            else:
                turns[0][1].append(msg)

    if current_user is not None:
        turns.append((current_user, current_assistant_tools))

    # ── 构建压缩上下文 ──
    compact_parts = []
    total_orig_tokens = 0
    total_comp_tokens = 0
    compressed_count = 0
    kept_count = 0
    tools_compressed = 0

    # 确定哪些轮次要压缩
    n_turns = len(turns)
    recent_start = max(0, n_turns - keep_turns)

    for i, (user_msg, at_msgs) in enumerate(turns):
        is_recent = (i >= recent_start)

        # 用户消息：始终保留
        if user_msg:
            user_content = _extract_content(user_msg)
            total_orig_tokens += estimate_tokens(user_content)
            compact_parts.append(f"## 用户\n{user_content}")
            total_comp_tokens += estimate_tokens(user_content)
            kept_count += 1

        # 处理 assistant/tool 消息
        if is_recent:
            # 最近轮次：完整保留
            for msg in at_msgs:
                role = msg.get('role', '')
                content = _extract_content(msg)
                total_orig_tokens += estimate_tokens(content)

                if role == 'tool':
                    tool_name = msg.get('name', msg.get('tool_name', 'unknown'))
                    # 即使是最近轮次，超大结果也要压缩
                    if len(content) > LARGE_RESULT_THRESHOLD * 3:
                        compressed = _compress_tool_result(content, tool_name)
                        compact_parts.append(f"### 工具 [{tool_name}]\n{compressed}")
                        total_comp_tokens += estimate_tokens(compressed)
                        tools_compressed += 1
                    else:
                        compact_parts.append(f"### 工具 [{tool_name}]\n{content}")
                        total_comp_tokens += estimate_tokens(content)
                else:
                    compact_parts.append(f"### 助手\n{content}")
                    total_comp_tokens += estimate_tokens(content)
                kept_count += 1
        else:
            # 旧轮次：压缩
            for msg in at_msgs:
                role = msg.get('role', '')
                content = _extract_content(msg)
                orig_t = estimate_tokens(content)
                total_orig_tokens += orig_t

                if role == 'tool':
                    tool_name = msg.get('name', msg.get('tool_name', 'unknown'))
                    if len(content) > LARGE_RESULT_THRESHOLD:
                        summary = _compress_tool_result(content, tool_name)
                        compact_parts.append(f"### [历史] 工具 [{tool_name}]\n{summary}")
                        total_comp_tokens += estimate_tokens(summary)
                        tools_compressed += 1
                        compressed_count += 1
                    else:
                        compact_parts.append(f"### [历史] 工具 [{tool_name}]\n{content}")
                        total_comp_tokens += estimate_tokens(content)
                        kept_count += 1
                elif role == 'assistant':
                    if len(content) > LARGE_RESULT_THRESHOLD:
                        summary = _make_summary('assistant', content)
                        compact_parts.append(f"### [历史] 助手\n{summary}")
                        total_comp_tokens += estimate_tokens(summary)
                        compressed_count += 1
                    else:
                        compact_parts.append(f"### [历史] 助手\n{content}")
                        total_comp_tokens += estimate_tokens(content)
                        kept_count += 1
                else:
                    compact_parts.append(content)
                    total_comp_tokens += estimate_tokens(content)

    compact_context = '\n\n'.join(compact_parts)
    saved = max(0, total_orig_tokens - total_comp_tokens)
    ratio = round(saved / total_orig_tokens * 100, 1) if total_orig_tokens > 0 else 0

    # 判定动作
    usage_pct = round(total_comp_tokens / cw * 100, 1) if cw > 0 else 0
    if usage_pct >= PCT_CRITICAL:
        action = "critical"
    elif usage_pct >= PCT_COMPRESS:
        action = "compress"
    elif usage_pct >= PCT_WARN:
        action = "warn"
    else:
        action = "ok"

    # ── 注入 HEADROOM 标记 ──
    header = (
        f"[HEADROOM v1.0] 上下文压缩完成\n"
        f"  模式: {mode} | 保留最近 {keep_turns} 轮 | "
        f"原始 ~{format_tokens(total_orig_tokens)}t → 压缩后 ~{format_tokens(total_comp_tokens)}t "
        f"(节省 {format_tokens(saved)}t, {ratio}%)\n"
        f"  水位: {usage_pct}%/{cw}t | 状态: {action}\n"
        f"{'─' * 50}\n\n"
    )

    return {
        "compact_context": header + compact_context,
        "original_tokens": total_orig_tokens,
        "compressed_tokens": total_comp_tokens,
        "saved_tokens": saved,
        "compression_ratio": ratio,
        "context_usage_pct": usage_pct,
        "context_window": cw,
        "action": action,
        "mode": mode,
        "stats": {
            "total_messages": len(messages),
            "total_turns": n_turns,
            "kept_turns": keep_turns,
            "compressed_messages": compressed_count,
            "kept_messages": kept_count,
            "tool_results_compressed": tools_compressed,
            "context_usage": f"{usage_pct}%",
        },
        "instruction": (
            "OK — 上下文充裕" if action == "ok" else
            "建议尽快结束当前任务" if action == "warn" else
            "必须结束当前任务" if action == "compress" else
            "紧急！立即结束并压缩"
        ),
    }


# ══════════════════════════════════════════════
# 工具函数：单文本压缩（供 MCP 工具调用）
# ══════════════════════════════════════════════

def compress_single(text: str, mode: str = "auto") -> dict:
    """
    压缩单段文本（非会话感知，用于 MCP headroom 工具的 force 模式）。
    """
    if not text:
        return {"compressed": "", "original_tokens": 0, "compressed_tokens": 0,
                "saved_tokens": 0, "ratio": 0}

    orig = estimate_tokens(text)
    chars = len(text)

    if _is_json_data(text):
        compressed = _compress_json(text)
    elif _is_csv_table(text):
        compressed = _compress_table(text)
    else:
        ratio_map = {"extreme": 0.15, "deep": 0.30, "light": 0.50, "auto": 0.35}
        ratio = ratio_map.get(mode, 0.35)
        compressed = textrank_summarize(text, ratio)

    comp = estimate_tokens(compressed)
    saved = max(0, orig - comp)
    r = round(saved / orig * 100, 1) if orig > 0 else 0

    return {
        "compressed": compressed,
        "original_tokens": orig,
        "compressed_tokens": comp,
        "saved_tokens": saved,
        "ratio": r,
        "mode": mode,
    }


# ══════════════════════════════════════════════
# CLI: 可单独运行进行测试
# ══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="HEADROOM 透明上下文压缩引擎")
    parser.add_argument("session_file", nargs="?", help="会话 JSONL 文件路径")
    parser.add_argument("--mode", default="auto", choices=["auto", "light", "deep", "extreme"])
    parser.add_argument("--keep-turns", type=int, default=None, help="保留最近 N 轮")
    parser.add_argument("--context-window", type=int, default=16000, help="上下文窗口大小")
    parser.add_argument("--output", "-o", help="输出压缩结果到文件")
    parser.add_argument("--stats-only", action="store_true", help="仅输出统计信息")

    args = parser.parse_args()

    if not args.session_file:
        # 尝试自动发现会话文件
        projects_dir = Path.home() / ".deepcode" / "projects" / "F-DEEPCODE"
        if projects_dir.exists():
            files = sorted(projects_dir.glob("*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)
            if files:
                args.session_file = str(files[0])
                print(f"[HEADROOM] 自动发现会话文件: {args.session_file}", file=sys.stderr)

    if not args.session_file or not os.path.exists(args.session_file):
        print("错误: 未找到会话 JSONL 文件", file=sys.stderr)
        sys.exit(1)

    result = headroom(
        args.session_file,
        mode=args.mode,
        keep_turns=args.keep_turns,
        context_window=args.context_window,
    )

    if args.stats_only:
        print(json.dumps({
            "original_tokens": result["original_tokens"],
            "compressed_tokens": result["compressed_tokens"],
            "saved_tokens": result["saved_tokens"],
            "compression_ratio": result["compression_ratio"],
            "context_usage_pct": result["context_usage_pct"],
            "action": result["action"],
            "stats": result["stats"],
        }, ensure_ascii=False, indent=2))
    else:
        if args.output:
            with open(args.output, 'w', encoding='utf-8') as f:
                f.write(result["compact_context"])
            print(f"[HEADROOM] 压缩结果已写入: {args.output}", file=sys.stderr)
            print(json.dumps({
                "saved_tokens": result["saved_tokens"],
                "compression_ratio": result["compression_ratio"],
                "action": result["action"],
            }, ensure_ascii=False, indent=2))
        else:
            print(result["compact_context"])
