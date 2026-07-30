#!/usr/bin/env python3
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

# ── v6.0: 导入 HEADROOM 引擎 ──
_HEADROOM_AVAILABLE = False
try:
    _skill_dir = os.path.dirname(os.path.abspath(__file__))
    if _skill_dir not in sys.path:
        sys.path.insert(0, _skill_dir)
    from headroom import headroom as _headroom_compress, compress_single, estimate_tokens as _hr_estimate
    _HEADROOM_AVAILABLE = True
except ImportError:
    pass

# ── 配置 (v5.0: 统一百分比阈值) ──
MAX_TOKENS_PER_ROUND = 16000
PCT_WARN = 70
PCT_COMPRESS = 90
PCT_CRITICAL = 98
# 绝对值阈值（从百分比推导，向后兼容）
THRESHOLD_WARN = int(MAX_TOKENS_PER_ROUND * PCT_WARN / 100)
THRESHOLD_COMPRESS = int(MAX_TOKENS_PER_ROUND * PCT_COMPRESS / 100)
THRESHOLD_CRITICAL = int(MAX_TOKENS_PER_ROUND * PCT_CRITICAL / 100)
MEMORY_DB_DIR = os.environ.get(
    "TOKEN_SAVER_DATA_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
)
MEMORY_DB_PATH = os.path.join(MEMORY_DB_DIR, "token_saver_memory.db")
SAVINGS_DB_PATH = os.path.join(MEMORY_DB_DIR, "token_saver_savings.db")
os.makedirs(MEMORY_DB_DIR, exist_ok=True)

# ══════════════════════════════════════════════
# v5.1: 用量计数器 — 追踪每个工具调用次数
# ══════════════════════════════════════════════

USAGE_DB = os.path.join(MEMORY_DB_DIR, "token_saver_usage.json")

def _load_usage() -> dict:
    if os.path.exists(USAGE_DB):
        try:
            with open(USAGE_DB, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"_started": datetime.now().isoformat(), "tools": {}, "total_calls": 0}

def _increment_usage(tool_name: str):
    data = _load_usage()
    data["total_calls"] = data.get("total_calls", 0) + 1
    if tool_name not in data["tools"]:
        data["tools"][tool_name] = 0
    data["tools"][tool_name] += 1
    data["_updated"] = datetime.now().isoformat()
    with open(USAGE_DB, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def tool_usage_stats(args: dict) -> dict:
    """返回工具调用统计"""
    data = _load_usage()
    # 同时统计 memory 和 savings
    mem_count = 0
    try:
        conn = _get_memory_db()
        mem_count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        conn.close()
    except Exception:
        pass
    return {
        "server": "token-saver",
        "version": "5.1",
        "started": data.get("_started", "unknown"),
        "total_calls": data.get("total_calls", 0),
        "by_tool": data.get("tools", {}),
        "memory_entries": mem_count,
        "note": "用量追踪 v5.1 — 每次工具调用自动计数"
    }

# ── Token 估算 v5.0 (精细化代码类型系数) ──
# 代码类型特征检测
import re
def _detect_code_type(text: str) -> str:
    """检测代码/数据的主要类型，返回类型标签"""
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
    # 通用代码特征
    indicators = sum(1 for c in text if c in '{}[]()<>:=+-*/|&!@#$%^.,;`')
    if indicators > len(text) * 0.03:
        return "code"
    return "text"

# 代码类型 → Token密度系数
CODE_TYPE_COEFFICIENTS = {
    "python_func": 1.8,   # 函数/类定义 — Token密度最高
    "python_import": 1.2,  # import — 密度适中
    "json": 1.6,          # JSON — 结构化但简洁
    "xml": 1.7,           # XML — 标签冗长
    "sql": 1.4,           # SQL — 密度适中
    "config": 1.3,        # 配置文件
    "code": 1.5,          # 通用代码
    "text": 1.0,          # 普通文本
}

def estimate_tokens(text: str) -> int:
    """v5.0: 精细化 Token 估算 — 按代码类型分系数"""
    if not text:
        return 0
    chinese = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    code_indicators = sum(1 for c in text if c in '{}[]()<>:=+-*/|&!@#$%^.,;`')
    indent_lines = len(re.findall(r'^[ \t]{4,}', text, re.MULTILINE))
    other = len(text) - chinese
    
    # 代码特征判断
    is_code = bool(indent_lines > 3 or code_indicators > len(text) * 0.05)
    code_type = _detect_code_type(text) if is_code else "text"
    coeff = CODE_TYPE_COEFFICIENTS.get(code_type, 1.5)
    
    return int(chinese * 2.0 + other * 0.4 * (coeff if is_code else 1.0))

def format_tokens(n: int) -> str:
    if n >= 1000:
        return f"{n/1000:.1f}K"
    return str(n)

# ══════════════════════════════════════════════
# TextRank 语义压缩（纯 Python，零外部依赖）
# ══════════════════════════════════════════════

def split_sentences(text: str) -> list:
    """中英文混合分句"""
    # 按句号/问号/感叹号/换行分句，保留引号内的完整性
    text = text.replace('\n\n', '。').replace('\n', '。')
    # 中文分句
    raw = re.split(r'(?<=[。！？.!?\n])\s*', text)
    sentences = []
    for s in raw:
        s = s.strip()
        if len(s) < 3:
            continue
        # 过滤纯标点/空白行
        if not re.search(r'[\u4e00-\u9fff\w]', s):
            continue
        sentences.append(s)
    return sentences if sentences else [text]

def tokenize_cn(text: str) -> set:
    """简单中文分词：字符二元组 + 英文词 + 数字"""
    # 中文部分：字符二元组
    cn_chars = re.findall(r'[\u4e00-\u9fff]', text)
    bigrams = set()
    for i in range(len(cn_chars) - 1):
        bigrams.add(cn_chars[i] + cn_chars[i+1])
    # 英文词 + 数字
    words = set(re.findall(r'[a-zA-Z]+|\d+', text.lower()))
    return bigrams | words

def sentence_similarity(s1_tokens: set, s2_tokens: set) -> float:
    """Jaccard 相似度"""
    if not s1_tokens or not s2_tokens:
        return 0
    intersection = len(s1_tokens & s2_tokens)
    union = len(s1_tokens | s2_tokens)
    return intersection / union if union > 0 else 0

def textrank_compress(text: str, target_ratio: float = 0.4) -> dict:
    """
    TextRank 提取式摘要算法
    
    原理：
      1. 将文本分句
      2. 每个句子作为节点，Jaccard 相似度作为边权
      3. PageRank 迭代计算句子重要性
      4. 按重要性取 Top-N 句子
    
    返回: {"compressed": str, "stats": {...}}
    """
    sentences = split_sentences(text)
    
    if len(sentences) <= 2:
        return {"compressed": text, "stats": {"original_sentences": len(sentences), "kept": len(sentences), "algorithm": "passthrough"}}
    
    # 1. 分词
    tokenized = [tokenize_cn(s) for s in sentences]
    n = len(sentences)
    
    # 2. 构建相似度矩阵
    similarity_matrix = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            sim = sentence_similarity(tokenized[i], tokenized[j])
            similarity_matrix[i][j] = sim
            similarity_matrix[j][i] = sim
    
    # 3. 归一化（行和为1）
    for i in range(n):
        row_sum = sum(similarity_matrix[i])
        if row_sum > 0:
            for j in range(n):
                similarity_matrix[i][j] /= row_sum
    
    # 4. PageRank 迭代（damping factor = 0.85）
    d = 0.85
    scores = [1.0 / n] * n
    for _ in range(50):
        new_scores = [(1 - d) / n + d * sum(
            similarity_matrix[j][i] * scores[j] for j in range(n)
        ) for i in range(n)]
        # 收敛检查
        diff = sum(abs(new_scores[i] - scores[i]) for i in range(n))
        scores = new_scores
        if diff < 1e-6:
            break
    
    # 5. 按重要性排序取 Top-N
    n_keep = max(1, int(n * target_ratio))
    ranked_indices = sorted(range(n), key=lambda i: scores[i], reverse=True)[:n_keep]
    ranked_indices.sort()  # 恢复原文顺序
    
    compressed = ''.join(sentences[i] for i in ranked_indices)
    
    return {
        "compressed": compressed,
        "stats": {
            "original_sentences": n,
            "kept": n_keep,
            "algorithm": "textrank",
            "iterations": _ + 1,
            "top_scores": {f"s{i}": round(scores[i], 4) for i in ranked_indices[:5]}
        }
    }

def estimate_effective_tokens(text: str, mode: str = "auto") -> dict:
    """
    v5.0: 有效 Token 估算 — TextRank dry-run.
    估算压缩后的 Token 量，阈值判定时以有效Token为准。
    """
    orig_tokens = estimate_tokens(text)
    sentences = split_sentences(text)
    n = len(sentences)
    
    if n <= 2:
        return {"original_tokens": orig_tokens, "estimated_compressed": orig_tokens,
                "estimated_ratio": 0.0, "mode": "passthrough", "note": "文本过短"}
    
    usage_pct = round(orig_tokens / MAX_TOKENS_PER_ROUND * 100, 1) if MAX_TOKENS_PER_ROUND > 0 else 0
    target_ratio = {"extreme": 0.20, "deep": 0.40, "light": 0.70}.get(mode, None)
    if target_ratio is None:
        if usage_pct >= PCT_CRITICAL: target_ratio = 0.20
        elif usage_pct >= PCT_COMPRESS: target_ratio = 0.35
        elif usage_pct >= PCT_WARN: target_ratio = 0.50
        else: target_ratio = 1.0
    
    if target_ratio >= 1.0:
        return {"original_tokens": orig_tokens, "estimated_compressed": orig_tokens,
                "estimated_ratio": 0.0, "mode": "none_needed",
                "context_usage": f"{usage_pct}%",
                "note": f"上下文使用率 {usage_pct}% < {PCT_WARN}%，无需压缩"}
    
    avg_chars = sum(len(s) for s in sentences) / n if n > 0 else 0
    estimated_chars = int(avg_chars * n * target_ratio)
    total_chars = len(text)
    estimated_compressed = max(100, int(orig_tokens * estimated_chars / total_chars)) if total_chars > 0 else orig_tokens
    estimated_ratio = round((1 - estimated_compressed / orig_tokens) * 100, 1) if orig_tokens > 0 else 0
    
    return {
        "original_tokens": orig_tokens,
        "estimated_compressed": estimated_compressed,
        "estimated_saved": orig_tokens - estimated_compressed,
        "estimated_ratio": estimated_ratio,
        "mode": mode,
        "target_ratio": target_ratio,
        "sentences": n,
        "context_usage": f"{usage_pct}%",
        "note": f"预计压缩至 ~{estimated_compressed}t ({estimated_ratio}%) → 有效Token: {estimated_compressed}"
    }

# ══════════════════════════════════════════════
# 记忆管理（SQLite，取代 headroom_memory）
# ══════════════════════════════════════════════

def _get_memory_db():
    """获取记忆数据库连接 — v5.0 UTF-8 强制"""
    conn = sqlite3.connect(MEMORY_DB_PATH)
    conn.execute("PRAGMA encoding='UTF-8'")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY,
            code TEXT NOT NULL,
            data TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            tags TEXT DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_code ON memories(code)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_expires ON memories(expires_at)")
    conn.commit()
    return conn

def _clean_expired_memory(conn):
    """清理过期记忆"""
    now = time.time()
    conn.execute("DELETE FROM memories WHERE expires_at < ?", (now,))
    conn.commit()

def _sanitize(s: str) -> str:
    """移除代理字符(lone surrogates)避免SQLite UTF-8编码崩溃"""
    return s.encode('utf-8', errors='surrogateescape').decode('utf-8', errors='replace')

def memory_save(code: str, data: str, ttl_days: int = 7, tags: str = "") -> dict:
    """保存记忆"""
    code = _sanitize(code)
    data = _sanitize(data)
    tags = _sanitize(tags)
    conn = _get_memory_db()
    try:
        _clean_expired_memory(conn)
        now = time.time()
        mem_id = str(uuid.uuid4())[:8]
        expires_at = now + ttl_days * 86400
        conn.execute(
            "INSERT INTO memories (id, code, data, created_at, expires_at, tags) VALUES (?, ?, ?, ?, ?, ?)",
            (mem_id, code, data, now, expires_at, tags)
        )
        conn.commit()
        return {
            "id": mem_id,
            "code": code,
            "ttl_days": ttl_days,
            "expires_at": datetime.fromtimestamp(expires_at).strftime("%Y-%m-%d %H:%M:%S"),
            "status": "saved"
        }
    finally:
        conn.close()

def memory_load(code: str, limit: int = 20) -> dict:
    """加载指定 code 的记忆"""
    conn = _get_memory_db()
    try:
        _clean_expired_memory(conn)
        rows = conn.execute(
            "SELECT id, code, data, created_at, tags FROM memories WHERE code = ? ORDER BY created_at DESC LIMIT ?",
            (code, limit)
        ).fetchall()
        items = []
        for row in rows:
            items.append({
                "id": row["id"],
                "data": row["data"],
                "tags": row["tags"],
                "created_at": datetime.fromtimestamp(row["created_at"]).strftime("%Y-%m-%d %H:%M:%S")
            })
        return {"code": code, "count": len(items), "items": items}
    finally:
        conn.close()

def memory_list(limit: int = 20) -> dict:
    """列出所有非过期记忆"""
    conn = _get_memory_db()
    try:
        _clean_expired_memory(conn)
        rows = conn.execute(
            "SELECT id, code, substr(data, 1, 100) as data_preview, created_at, tags, expires_at "
            "FROM memories ORDER BY created_at DESC LIMIT ?",
            (limit,)
        ).fetchall()
        items = []
        for row in rows:
            items.append({
                "id": row["id"],
                "code": row["code"],
                "preview": row["data_preview"],
                "tags": row["tags"],
                "created_at": datetime.fromtimestamp(row["created_at"]).strftime("%Y-%m-%d %H:%M:%S"),
                "expires_at": datetime.fromtimestamp(row["expires_at"]).strftime("%Y-%m-%d %H:%M:%S")
            })
        return {"count": len(items), "items": items}
    finally:
        conn.close()

def memory_delete(mem_id: str) -> dict:
    """删除指定记忆"""
    conn = _get_memory_db()
    try:
        conn.execute("DELETE FROM memories WHERE id = ?", (mem_id,))
        conn.commit()
        deleted = conn.execute("SELECT changes()").fetchone()[0]
        return {"deleted": deleted > 0, "id": mem_id}
    finally:
        conn.close()

# ══════════════════════════════════════════════
# 节省统计（SQLite，取代 headroom_savings）
# ══════════════════════════════════════════════

def _get_savings_db():
    conn = sqlite3.connect(SAVINGS_DB_PATH)
    conn.execute("PRAGMA encoding='UTF-8'")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS savings_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL NOT NULL,
            tool TEXT NOT NULL,
            original_tokens INTEGER NOT NULL,
            compressed_tokens INTEGER NOT NULL,
            saved_tokens INTEGER NOT NULL,
            ratio REAL NOT NULL,
            mode TEXT DEFAULT ''
        )
    """)
    conn.commit()
    return conn

def _log_saving(tool: str, orig: int, comp: int, ratio: float, mode: str = ""):
    """记录一次节省事件"""
    try:
        conn = _get_savings_db()
        conn.execute(
            "INSERT INTO savings_log (timestamp, tool, original_tokens, compressed_tokens, saved_tokens, ratio, mode) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), tool, orig, comp, orig - comp, ratio, mode)
        )
        conn.commit()
    finally:
        conn.close()

def savings_report(days: int = 30) -> dict:
    """生成节省报告"""
    conn = _get_savings_db()
    try:
        cutoff = time.time() - days * 86400
        rows = conn.execute(
            "SELECT * FROM savings_log WHERE timestamp > ? ORDER BY timestamp DESC LIMIT 500",
            (cutoff,)
        ).fetchall()
        
        total_orig = sum(r[3] for r in rows)
        total_comp = sum(r[4] for r in rows)
        total_saved = total_orig - total_comp
        avg_ratio = round(sum(r[6] for r in rows) / len(rows), 1) if rows else 0
        
        # 按工具分组
        by_tool = defaultdict(lambda: {"count": 0, "saved": 0})
        for r in rows:
            by_tool[r[2]]["count"] += 1
            by_tool[r[2]]["saved"] += r[5]
        
        # 最近10条
        recent = []
        for r in rows[:10]:
            recent.append({
                "time": datetime.fromtimestamp(r[1]).strftime("%m-%d %H:%M"),
                "tool": r[2],
                "saved": r[5],
                "ratio": f"{r[6]}%",
                "mode": r[7]
            })
        
        return {
            "period_days": days,
            "total_operations": len(rows),
            "total_original_tokens": total_orig,
            "total_compressed_tokens": total_comp,
            "total_saved_tokens": total_saved,
            "average_compression_ratio": f"{avg_ratio}%",
            "by_tool": dict(by_tool),
            "recent": recent,
            "format_hint": f"共节省 {format_tokens(total_saved)} Token"
        }
    finally:
        conn.close()

# ══════════════════════════════════════════════
# MCP 工具实现
# ══════════════════════════════════════════════

def tool_status(args: dict) -> dict:
    """服务器状态概览 v5.0 — 含环境健康检查"""
    # 统计记忆数量
    mem_count = 0
    mem_integrity = "ok"
    try:
        conn = _get_memory_db()
        _clean_expired_memory(conn)
        mem_count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        # v5.0: 检测编码损坏 — 含 U+FFFD 替换字符的记录
        corrupted = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE data LIKE '%\ufffd%' OR tags LIKE '%\ufffd%'"
        ).fetchone()[0]
        if corrupted > 0:
            mem_integrity = f"warning: {corrupted} records may have encoding issues"
        conn.close()
    except Exception as e:
        mem_integrity = f"error: {e}"
    
    # 统计节省
    sav_count = 0
    try:
        conn = _get_savings_db()
        sav_count = conn.execute("SELECT COUNT(*) FROM savings_log").fetchone()[0]
        conn.close()
    except Exception:
        pass
    
    # v5.0: 环境依赖检查
    import shutil
    env_checks = {}
    for tool in ["rg", "jq", "python3", "python", "npx"]:
        path = shutil.which(tool)
        env_checks[tool] = {"available": path is not None, "path": path}
    
    # v5.0: 系统健康评分
    missing_tools = [t for t, c in env_checks.items() if not c["available"]]
    health = "good" if len(missing_tools) <= 1 else ("degraded" if len(missing_tools) <= 3 else "poor")
    
    return {
        "status": "running",
        "version": "5.1",
        "server": "token_saver (standalone, no external dependencies)",
        "memory_db": MEMORY_DB_PATH,
        "memory_entries": mem_count,
        "memory_integrity": mem_integrity,
        "savings_log_entries": sav_count,
        "compression_engine": "textrank (pure python)",
        "max_context": MAX_TOKENS_PER_ROUND,
        "threshold_mode": "percentage-based (70/90/98%)" if MAX_TOKENS_PER_ROUND >= 8000 else "absolute (legacy)",
        "environment": {
            "health": health,
            "missing_tools": missing_tools,
            "checks": env_checks
        },
        "note": "v5.0: 统一百分比阈值 + UTF-8强制 + 环境感知"
    }

def tool_token_report(args: dict) -> dict:
    """v5.0: Token 使用统计报告 — 百分比阈值 + 代码类型感知"""
    text = args.get("text", "")
    tokens = estimate_tokens(text)
    usage_pct = round(tokens / MAX_TOKENS_PER_ROUND * 100, 1) if MAX_TOKENS_PER_ROUND > 0 else 0
    
    # 中英文统计
    chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    english_words = len(re.findall(r'[a-zA-Z]+', text))
    sentences = len(split_sentences(text))
    
    # v5.0: 百分比阈值建议
    suggestions = []
    if usage_pct >= PCT_CRITICAL:
        suggestions.append(f"上下文已用 {usage_pct}% ≥ {PCT_CRITICAL}% 紧急线 — 建议 extreme 模式 (可省 60-80%)")
    elif usage_pct >= PCT_COMPRESS:
        suggestions.append(f"上下文已用 {usage_pct}% ≥ {PCT_COMPRESS}% 压缩线 — 建议 deep 模式 (可省 50-70%)")
    elif usage_pct >= PCT_WARN:
        suggestions.append(f"上下文已用 {usage_pct}% ≥ {PCT_WARN}% 预警线 — 可考虑 light 压缩 (可省 20-40%)")
    else:
        suggestions.append(f"上下文已用 {usage_pct}% — Token 使用正常，无需压缩")
    
    if usage_pct < 25:
        level = "充裕"
    elif usage_pct < PCT_WARN:
        level = "正常"
    elif usage_pct < PCT_COMPRESS:
        level = "较高"
    else:
        level = "紧张"
    
    # v5.0: 代码类型检测
    code_type = _detect_code_type(text)
    
    return {
        "estimated_tokens": tokens,
        "context_usage": f"{usage_pct}%",
        "level": level,
        "thresholds": {
            "warn": f"{PCT_WARN}% ({THRESHOLD_WARN}t)",
            "compress": f"{PCT_COMPRESS}% ({THRESHOLD_COMPRESS}t)",
            "critical": f"{PCT_CRITICAL}% ({THRESHOLD_CRITICAL}t)",
        },
        "composition": {
            "chinese_chars": chinese_chars,
            "english_words": english_words,
            "sentences": sentences,
            "total_chars": len(text),
            "detected_type": code_type,
        },
        "suggestions": suggestions,
        "max_context": MAX_TOKENS_PER_ROUND,
        "format_hint": f"约 {format_tokens(tokens)} Token"
    }

def tool_compress_context(args: dict) -> dict:
    """
    TextRank 语义压缩 v5.2 — 会话感知
    
    v5.2 改进: 支持 source=\"session\" — 从会话 JSONL 读取工具返回结果压缩，
    而不是依赖 LLM 手动传文本。新增 summary_only 模式仅返回摘要。
    
    mode: auto / light / deep / extreme
    source: 空(用text参数) / \"session\"(从会话JSONL读)
    summary_only: true → 只返回摘要不返回完整压缩文本
    """
    import time as _time
    text = args.get("text", "")
    mode = args.get("mode", "auto")
    source = args.get("source", "")
    summary_only = args.get("summary_only", False)
    
    # ── v5.2: session 源 ──
    if source == "session" and not text:
        text = _read_session_tool_results()
        if not text:
            return {"compressed": "", "original_tokens": 0, "compressed_tokens": 0,
                    "saved_tokens": 0, "ratio": 0, "mode": "none", "engine": "session",
                    "note": "无法读取会话 JSONL — DEEPCODE_SESSION_FILE 未设置或文件不存在"}
    
    if not text.strip():
        return {"compressed": "", "original_tokens": 0, "compressed_tokens": 0,
                "saved_tokens": 0, "ratio": 0, "mode": "none", "engine": "passthrough",
                "note": "无文本可压缩 — 请提供 text 参数或 source='session'"}
    
    orig_tokens = estimate_tokens(text)
    usage_pct = round(orig_tokens / MAX_TOKENS_PER_ROUND * 100, 1) if MAX_TOKENS_PER_ROUND > 0 else 0
    
    # 确定压缩比
    if mode == "extreme":
        ratio = 0.20
    elif mode == "deep":
        ratio = 0.40
    elif mode == "light":
        ratio = 0.70
    else:  # auto — v5.2: 先看 watchdog，再看文本估算
        wd_total, _, _ = _read_watchdog_tokens()
        if wd_total > 0:
            wd_pct = round(wd_total / MAX_TOKENS_PER_ROUND * 100, 1) if MAX_TOKENS_PER_ROUND > 0 else 0
            effective_pct = max(usage_pct, wd_pct)
        else:
            effective_pct = usage_pct
        
        if effective_pct >= PCT_CRITICAL:
            ratio = 0.20
            mode = "extreme"
        elif effective_pct >= PCT_COMPRESS:
            ratio = 0.35
            mode = "deep"
        elif effective_pct >= PCT_WARN:
            ratio = 0.50
            mode = "light"
        else:
            return {
                "compressed": text if not summary_only else "",
                "original_tokens": orig_tokens,
                "compressed_tokens": orig_tokens,
                "saved_tokens": 0,
                "ratio": 0,
                "mode": "none_needed",
                "engine": "passthrough",
                "context_usage": f"{usage_pct}%",
                "watchdog_usage": f"{wd_total / MAX_TOKENS_PER_ROUND * 100:.1f}%" if wd_total > 0 else "N/A",
                "note": f"上下文使用率 {usage_pct}% < {PCT_WARN}%，无需压缩"
            }
    
    # v5.0: 超时保护 (5秒)
    start_time = _time.time()
    TIME_LIMIT = 5.0
    
    # TextRank 压缩
    result = textrank_compress(text, ratio)
    
    elapsed = _time.time() - start_time
    if elapsed > TIME_LIMIT:
        result["stats"]["warning"] = f"Compression took {elapsed:.1f}s, exceeded {TIME_LIMIT}s limit — consider lighter mode"
    
    compressed = result["compressed"]
    compressed_tokens = estimate_tokens(compressed)
    saved = orig_tokens - compressed_tokens
    compress_ratio = round((1 - compressed_tokens / orig_tokens) * 100, 1) if orig_tokens > 0 else 0
    
    # 记录节省
    _log_saving("compress_context", orig_tokens, compressed_tokens, compress_ratio, mode)
    
    return {
        "compressed": "" if summary_only else compressed,
        "summary": (compressed[:500] + "..." if len(compressed) > 500 else compressed) if summary_only else "",
        "original_tokens": orig_tokens,
        "compressed_tokens": compressed_tokens,
        "saved_tokens": saved,
        "ratio": compress_ratio,
        "mode": mode,
        "source": source or "text",
        "engine": "textrank",
        "context_usage": f"{usage_pct}%",
        "time_elapsed_ms": int(elapsed * 1000),
        "stats": result["stats"]
    }

def tool_set_budget(args: dict) -> dict:
    """v5.0: 设置 Token 预算 — 支持 context_window"""
    max_tokens = args.get("max_tokens", 4000)
    context_window = args.get("context_window", MAX_TOKENS_PER_ROUND)
    if max_tokens < 1000:
        return {"error": "预算太低，最少 1000 token", "set": False}
    if max_tokens > context_window:
        return {"error": f"预算不能超过上下文窗口 {context_window}", "set": False}
    
    # v5.0: 基于预算百分比推荐策略
    budget_pct = round(max_tokens / context_window * 100, 1) if context_window > 0 else 0
    
    if budget_pct <= 25:
        strategy = "extreme — 仅保留核心摘要"
    elif budget_pct <= 50:
        strategy = "deep — 保留关键信息 (推荐)"
    elif budget_pct <= 70:
        strategy = "light — 适度压缩"
    else:
        strategy = "auto — 按需压缩"
    
    return {
        "budget_set": max_tokens,
        "budget_pct": f"{budget_pct}%",
        "context_window": context_window,
        "recommended_strategy": strategy,
        "note": f"预算 {max_tokens}/{context_window} ({budget_pct}%) — 超过预算时建议手动调用 compress_context"
    }

def _get_context_usage_pct(text: str) -> float:
    """计算上下文使用百分比"""
    tokens = estimate_tokens(text)
    return round(tokens / MAX_TOKENS_PER_ROUND * 100, 1) if MAX_TOKENS_PER_ROUND > 0 else 0


# ══════════════════════════════════════════════
# Layer 1: Micro-Compact — 零成本截断旧工具结果
# ══════════════════════════════════════════════

def tool_micro_compact(args: dict) -> dict:
    """
    Layer 1 微压缩 v5.2 — 会话感知。
    
    v5.2: 支持 source="session" 直接从会话 JSONL 读取并截断。
    
    策略：将 >150 字符的"数据大行"(JSON/CSV/日志)识别为工具输出，
    保留最近 N 轮的完整内容，更早的替换为简短摘要。
    零 LLM 成本，可每轮运行。
    
    参数:
      text: 完整的对话/上下文文本 (传统模式)
      source: "session" → 从会话 JSONL 读取 (v5.2)
      turns_to_keep: 保留最近 N 轮完整内容（默认 3）
    """
    text = args.get("text", "")
    source = args.get("source", "")
    turns_to_keep = args.get("turns_to_keep", 3)
    
    # ── v5.2: session 源 ──
    if source == "session" and not text:
        text = _read_session_tool_results(max_chars=100000)
        if not text:
            return {"compressed": "", "original_tokens": 0, "compressed_tokens": 0,
                    "saved_tokens": 0, "truncated_blocks": 0, "engine": "micro_compact",
                    "note": "无法读取会话 JSONL"}
    
    if not text.strip():
        return {"compressed": text, "original_tokens": 0, "compressed_tokens": 0,
                "saved_tokens": 0, "truncated_blocks": 0, "engine": "micro_compact",
                "note": "empty input"}
    
    orig_tokens = estimate_tokens(text)
    lines = text.split('\n')
    n = len(lines)
    
    # L1 策略：找出长度>150字符的"数据行"(JSON/CSV/数字密集)
    DATA_LINE_THRESHOLD = 150
    is_data = [len(line) > DATA_LINE_THRESHOLD for line in lines]
    
    # 按段落(空行分隔)分块
    paragraphs = []
    p_start = -1
    p_has_data = False
    
    for i in range(n):
        if lines[i].strip() == '':
            if p_start >= 0:
                paragraphs.append((p_start, i - 1, p_has_data))
                p_start = -1
                p_has_data = False
        else:
            if p_start < 0:
                p_start = i
            if is_data[i]:
                p_has_data = True
    
    if p_start >= 0:
        paragraphs.append((p_start, n - 1, p_has_data))
    
    # 只保留最近 N 个含数据的段落
    data_paragraphs = [(s, e, h) for (s, e, h) in paragraphs if h]
    
    if len(data_paragraphs) <= turns_to_keep:
        return {
            "compressed": text,
            "original_tokens": orig_tokens,
            "compressed_tokens": orig_tokens,
            "saved_tokens": 0,
            "truncated_blocks": 0,
            "engine": "micro_compact",
            "source": source or "text",
            "note": f"只有 {len(data_paragraphs)} 个数据块，不超过 {turns_to_keep}，无需截断"
        }
    
    # 截断旧数据段
    old_data_paras = data_paragraphs[:-turns_to_keep]
    truncated = 0
    
    for start, end, _ in old_data_paras:
        snippet = lines[start][:60].strip()
        para_tokens = sum(estimate_tokens(lines[i]) for i in range(start, end + 1))
        placeholder = f"[... {snippet}...] ({end - start + 1} lines, ~{para_tokens}t)"
        
        lines[start] = placeholder
        for j in range(start + 1, end + 1):
            lines[j] = ''
        truncated += 1
    
    compressed_lines = [l for l in lines]
    compressed = '\n'.join(compressed_lines)
    compressed = re.sub(r'\n{3,}', '\n\n', compressed)
    compressed_tokens = estimate_tokens(compressed)
    saved = max(0, orig_tokens - compressed_tokens)
    
    return {
        "compressed": compressed,
        "original_tokens": orig_tokens,
        "compressed_tokens": compressed_tokens,
        "saved_tokens": saved,
        "truncated_blocks": truncated,
        "engine": "micro_compact",
        "source": source or "text",
        "note": f"截断 {truncated} 个旧数据段，保留最近 {turns_to_keep} 个"
    }


def _read_watchdog_tokens() -> tuple:
    """从 watchdog_state.json 读取校准 Token 计数。返回 (total, response_count, action)"""
    import os
    state_file = os.path.join(MEMORY_DB_DIR, "watchdog_state.json")
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            state = json.load(f)
        total = state.get("calibrated_total_tokens", state.get("session_total_tokens", 0))
        count = state.get("response_count", 0)
        action = state.get("last_action", "none")
        return total, count, action
    except Exception:
        return 0, 0, "none"


def _read_session_tool_results(session_file: str = "", max_chars: int = 50000) -> str:
    """从会话 JSONL 读取最近的 tool 角色消息内容，用于压缩。"""
    import os
    if not session_file:
        # 尝试从环境变量获取
        session_file = os.environ.get("DEEPCODE_SESSION_FILE", "")
    if not session_file or not os.path.exists(session_file):
        return ""
    try:
        tool_texts = []
        total_chars = 0
        with open(session_file, "r", encoding="utf-8") as f:
            lines = f.readlines()
        # 从后往前读，收集最近的 tool 消息
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("role") == "tool" and msg.get("content"):
                content = msg["content"]
                if isinstance(content, list):
                    text = " ".join(
                        str(t.get("text", "")) for t in content if isinstance(t, dict)
                    )
                else:
                    text = str(content)
                tool_texts.insert(0, text)
                total_chars += len(text)
                if total_chars > max_chars:
                    break
        return "\n\n---\n\n".join(tool_texts)
    except Exception:
        return ""


def tool_auto_compress(args: dict) -> dict:
    """
    自动压缩管理 v5.2 — 自主感知 Token 水位。
    
    v5.2 改进: mode=check 且无 text 时，从 watchdog_state.json 读取
    校准 Token 数（由 notify 钩子 token_hook.py 写入），
    而不是依赖 LLM 传文本估算。彻底解决"永远0%"问题。
    
    mode 参数:
      - check: 检查当前状态（默认）。无 text → 读 watchdog 状态
      - force: 强制执行压缩 (需 text 或 source=session)
      - enable/disable: 开关
    """
    text = args.get("text", "")
    mode = args.get("mode", "check")
    source = args.get("source", "")  # v5.2: "session" → 从会话文件读
    
    # 使用率阈值 (基于 Claude Compact)
    PCT_WARN = 70    # 70% → 提醒
    PCT_COMPRESS = 90  # 90% → 压缩
    PCT_CRITICAL = 98  # 98% → 紧急压缩 + 存档
    
    # 设置状态
    if mode in ("enable", "disable"):
        return {
            "auto_compress": "enabled" if mode == "enable" else "disabled",
            "pct_thresholds": {"warn": PCT_WARN, "compress": PCT_COMPRESS, "critical": PCT_CRITICAL},
            "note": f"自动压缩{mode}d — 基于上下文窗口百分比阈值"
        }
    
    # ── v5.2: force 模式支持 session 源 ──
    if mode == "force":
        if not text and source == "session":
            text = _read_session_tool_results()
        if not text:
            return {"auto_compress": "error", "note": "force 模式需要提供 text 或 source='session'"}
        result = tool_compress_context({"text": text, "mode": "auto"})
        result["auto_compress"] = "forced"
        return result
    
    # ── v5.2: check 模式 — 自主感知水位 ──
    # 优先从 watchdog 读取校准 Token 数（由 notify 钩子写入）
    wd_total, wd_count, wd_action = _read_watchdog_tokens()
    
    if wd_total > 0:
        # 使用 watchdog 校准值（来自真实 JSONL token 计数）
        tokens = wd_total
        pct = round(tokens / MAX_TOKENS_PER_ROUND * 100, 1) if MAX_TOKENS_PER_ROUND > 0 else 0
        data_source = "watchdog (calibrated from session JSONL)"
    elif text:
        # 回退到文本估算
        tokens = estimate_tokens(text)
        pct = _get_context_usage_pct(text)
        data_source = "text estimate (watchdog not available)"
    else:
        # 无数据源 — 显示 watchdog 未就绪
        return {
            "auto_compress": "active",
            "status": "unknown",
            "context_pct": 0,
            "estimated_tokens": 0,
            "max_tokens": MAX_TOKENS_PER_ROUND,
            "suggested_mode": "none",
            "suggested_action": "none",
            "detail": f"无法感知 Token 水位 — watchdog 尚未触发。完成一轮对话后 notify 钩子会初始化状态。",
            "urgent": False,
            "data_source": "none",
            "thresholds": {"warn_pct": PCT_WARN, "compress_pct": PCT_COMPRESS, "critical_pct": PCT_CRITICAL},
            "hint": "请先正常对话1-2轮，让 notify 钩子触发写入 watchdog_state.json"
        }
    
    # Claude Compact 风格的三层判断
    if pct >= PCT_CRITICAL:
        status = "critical"
        compress_mode = "extreme"
        detail = f"🚨 已用 {pct}% ({format_tokens(tokens)}/{format_tokens(MAX_TOKENS_PER_ROUND)}) — 达到 {PCT_CRITICAL}% 紧急线！必须立刻压缩"
        urgent = True
    elif pct >= PCT_COMPRESS:
        status = "compress"
        compress_mode = "deep"
        detail = f"🔴 已用 {pct}% ({format_tokens(tokens)}/{format_tokens(MAX_TOKENS_PER_ROUND)}) — 达到 {PCT_COMPRESS}% 压缩线，建议立即压缩"
        urgent = True
    elif pct >= PCT_WARN:
        status = "warn"
        compress_mode = "light"
        detail = f"⚠️ 已用 {pct}% ({format_tokens(tokens)}/{format_tokens(MAX_TOKENS_PER_ROUND)}) — 达到 {PCT_WARN}% 预警线，可考虑压缩"
        urgent = False
    else:
        status = "ok"
        compress_mode = "none"
        detail = f"✅ 已用 {pct}% ({format_tokens(tokens)}/{format_tokens(MAX_TOKENS_PER_ROUND)}) — 上下文充裕"
        urgent = False
    
    return {
        "auto_compress": "active",
        "status": status,
        "context_pct": pct,
        "estimated_tokens": tokens,
        "max_tokens": MAX_TOKENS_PER_ROUND,
        "suggested_mode": compress_mode,
        "suggested_action": f"compress_context with mode={compress_mode}" if compress_mode != "none" else "none",
        "detail": detail,
        "urgent": urgent,
        "data_source": data_source,
        "watchdog_available": wd_total > 0,
        "response_count": wd_count,
        "thresholds": {"warn_pct": PCT_WARN, "compress_pct": PCT_COMPRESS, "critical_pct": PCT_CRITICAL}
    }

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


# ── v6.0: HEADROOM 一站式压缩工具 ──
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


# ── MCP 工具注册 (v6.0) ──
TOOLS = {
    "headroom": {
        "description": "🧠 HEADROOM 透明压缩 — 一次调用返回会话的压缩上下文。模仿 Claude Code Context Compact。mode: auto/light/deep/extreme",
        "handler": tool_headroom,
        "input_schema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "description": "压缩模式: auto(自动)/light(轻)/deep(深)/extreme(极致)", "default": "auto"},
                "keep_turns": {"type": "integer", "description": "保留最近 N 轮完整内容"},
                "session_file": {"type": "string", "description": "会话 JSONL 路径（留空=自动发现）"},
                "context_window": {"type": "integer", "description": "上下文窗口大小", "default": 16000},
            }
        }
    },
    "watchdog": {
        "description": "Token 看门狗 — 读取 notify 钩子的会话 Token 累积状态",
        "handler": tool_watchdog,
        "input_schema": {"type": "object", "properties": {}}
    },
    "status": {
        "description": "Token Saver v6.0 服务器状态概览",
        "handler": tool_status,
        "input_schema": {"type": "object", "properties": {}}
    },
    "token_report": {
        "description": "Token 使用统计报告 — 分析文本的 Token 用量、组成",
        "handler": tool_token_report,
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "待分析的文本"}
            },
            "required": ["text"]
        }
    },
    "memory": {
        "description": "跨会话记忆管理。action: save/load/list/delete/clear_expired",
        "handler": tool_memory,
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "操作: save/load/list/delete/clear_expired", "default": "list"},
                "code": {"type": "string", "description": "记忆键值（股票代码等）"},
                "data": {"type": "string", "description": "要保存的数据（save 时必填）"},
                "ttl_days": {"type": "integer", "description": "有效期天数", "default": 7},
                "tags": {"type": "string", "description": "标签，逗号分隔"},
                "limit": {"type": "integer", "description": "返回条数上限", "default": 20},
                "id": {"type": "string", "description": "记忆 ID（delete 时必填）"}
            }
        }
    },
    "savings_report": {
        "description": "Token 节省历史报告 — 显示累计节省统计",
        "handler": tool_savings_report,
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "统计天数", "default": 30}
            }
        }
    },
    # ── v6.0 废弃工具（保留兼容，指向 headroom）──
    "compress_context": {
        "description": "⚠️ [已废弃 v6.0] 请使用 headroom 工具代替。此工具仍可用但不再推荐。",
        "handler": tool_compress_context,
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "待压缩的文本"},
                "mode": {"type": "string", "description": "压缩模式", "default": "auto"}
            },
            "required": ["text"]
        }
    },
}

# ── MCP 协议处理 ──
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

if __name__ == "__main__":
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            response = handle_request(request)
            if response is not None:
                print(json.dumps(response), flush=True)
        except json.JSONDecodeError:
            continue
