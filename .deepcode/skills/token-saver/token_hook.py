#!/usr/bin/env python3
"""
Token Saver Notify Hook v4.0
=============================
Deep Code 的 notify 钩子 — 每次任务完成后校准 Token 累积量。

v4.0 改进 (真实工具调用感知):
  - 通过 DEEPCODE_SESSION_FILE 读取会话 JSONL，解析 tool 消息的真实 Token
  - 替代旧的固定 TOOL_TURN_OVERHEAD 估算（600/轮 → 真实Token）
  - 增量读取：只处理上次未读的行，避免重复计算
  - 保留向后兼容：无 DEEPCODE_SESSION_FILE 时回退到 v3.0 公式

v3.0 改进 (学习 Claude Compact):
  - 百分比阈值：70%/90%/98% 替代绝对 Token 数
  - 改进 Token 估算：区分代码、中文、英文，代码权重更高

环境变量 (Deep Code 注入):
  BODY                  — 最后一条 LLM 回复文本
  DURATION              — 会话耗时(秒)
  STATUS                — completed / failed
  DEEPCODE_SESSION_FILE — 会话 JSONL 文件路径 (v4.0 新增)

用法:
  在 settings.json 中配置:
  "notify": "F:/DEEPCODE/.deepcode/skills/token-saver/token_hook.py"

信号文件:
  F:/DEEPCODE/.deepcode/skills/token-saver/data/watchdog_state.json
"""
import os, sys, json, re
from pathlib import Path
from datetime import datetime

SKILL_DIR = Path(__file__).resolve().parent
DATA_DIR = SKILL_DIR / "data"
STATE_FILE = DATA_DIR / "watchdog_state.json"
SETTINGS_FILE = DATA_DIR / "watchdog_settings.json"
COMPRESS_LOG = DATA_DIR / "watchdog_compress_log.jsonl"

DATA_DIR.mkdir(exist_ok=True)

# ── 校准常量 ──
SYSTEM_PROMPT_BASELINE = 2500    # 系统提示词 + tool schemas 估计
USER_MSG_OVERHEAD = 100          # 每轮用户输入开销（通常简短）
TOOL_CALL_SCHEMA_OVERHEAD = 150  # 每轮工具调用的 JSON schema 往返开销
TOOL_TURN_OVERHEAD = 600         # [向后兼容] 旧版固定开销
CODE_BLOCK_BONUS = 1.5           # 代码块 Token 密度高，乘数修正


# ── Token 估算 v2.1 ──
def estimate_tokens(text: str) -> int:
    """
    改进版 Token 估算 — 区分代码/中文/英文。
    代码（缩进/括号/运算符密集）权重更高。
    """
    if not text:
        return 0
    chinese = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    # 代码特征字符: {}[]()<>:=+-*/|&!@#$%^.,;` 和缩进空白
    code_indicators = sum(1 for c in text if c in '{}[]()<>:=+-*/|&!@#$%^.,;`')
    # 大量连续缩进 = 代码块
    indent_lines = len(re.findall(r'^[ \t]{4,}', text, re.MULTILINE))
    other = len(text) - chinese
    
    # 如果检测到显著代码特征，提升系数
    code_bonus = 1.0
    if indent_lines > 3 or code_indicators > len(text) * 0.05:
        code_bonus = CODE_BLOCK_BONUS
    
    return int(chinese * 2.0 + other * 0.4 * code_bonus)


def estimate_tool_tokens_from_session(session_file: str, last_line: int = 0) -> tuple:
    """
    读取会话 JSONL 中上次未处理的工具调用消息，估算 Token 数。
    
    Args:
        session_file: JSONL 文件路径
        last_line: 上次已处理到的行号 (0=从头开始, 新会话首次为0)
    
    Returns:
        (new_tool_tokens, next_last_line): 新增工具Token数, 下一次的起始行号
    """
    if not session_file:
        return 0, last_line
    
    session_path = Path(session_file)
    if not session_path.exists():
        return 0, last_line
    
    new_tokens = 0
    line_num = 0
    try:
        with open(session_path, 'r', encoding='utf-8') as f:
            for raw_line in f:
                line_num += 1
                if line_num <= last_line:
                    continue
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                
                # 统计 tool 角色的消息内容 (工具调用返回结果)
                if msg.get('role') == 'tool' and msg.get('content'):
                    content = msg['content']
                    if isinstance(content, list):
                        text = ' '.join(
                            str(t.get('text', '')) 
                            for t in content if isinstance(t, dict)
                        )
                    else:
                        text = str(content)
                    new_tokens += estimate_tokens(text)
                
                # 统计 assistant 消息中的 tool_calls (JSON 往返开销)
                if msg.get('role') == 'assistant' and msg.get('messageParams'):
                    try:
                        tool_calls = msg['messageParams'].get('tool_calls', [])
                        new_tokens += len(tool_calls) * TOOL_CALL_SCHEMA_OVERHEAD
                    except Exception:
                        pass
                
                # 统计 user 消息 (用户输入)
                if msg.get('role') == 'user' and msg.get('content'):
                    new_tokens += USER_MSG_OVERHEAD
        
        last_line = line_num
    except Exception as e:
        print(f"[TokenSaver] WARN: session read error: {e}", flush=True)
    
    return new_tokens, last_line


def calibrate_total(raw_tokens: int, response_count: int, 
                    duration_sec: int = 0, 
                    tool_tokens: int = None) -> dict:
    """
    校准 Token 总量。v4.0: 支持真实工具Token。
    
    raw_tokens: 仅从 $BODY 文本估算的累计值
    response_count: 累计回复轮数
    tool_tokens: 从会话JSONL读取的真实工具调用Token (v4.0+)
                 None → 使用旧版固定估算
    
    校准公式 (v4.0):
      calibrated = SYSTEM_BASELINE + raw_tokens + tool_tokens + response_count * USER_OVERHEAD
    """
    if tool_tokens is not None:
        overhead = tool_tokens + response_count * USER_MSG_OVERHEAD
        confidence = "high"
        note = "v4.0: 真实工具调用Token (来自会话JSONL)"
    else:
        overhead = response_count * TOOL_TURN_OVERHEAD
        confidence = "medium"
        note = "v3.0 fallback: 固定每轮开销估算"
    
    calibrated = SYSTEM_PROMPT_BASELINE + raw_tokens + overhead
    
    return {
        "raw_bodies_only": raw_tokens,
        "system_baseline": SYSTEM_PROMPT_BASELINE,
        "turn_overhead": overhead,
        "tool_tokens_from_session": tool_tokens,
        "calibrated_total": calibrated,
        "confidence": confidence,
        "note": note
    }


# ── 配置 (v5.0: 统一百分比阈值) ──
CONTEXT_WINDOW = int(os.environ.get("TOKEN_SAVER_CONTEXT_WINDOW", "16000"))

# v5.0: 百分比阈值 — 与 auto_compress 保持一致
PCT_WARN = 70
PCT_COMPRESS = 90
PCT_CRITICAL = 98

def load_settings() -> dict:
    if SETTINGS_FILE.exists():
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    return {
        "enabled": True,
        "pct_warn": PCT_WARN,
        "pct_compress": PCT_COMPRESS,
        "pct_critical": PCT_CRITICAL,
        "context_window": CONTEXT_WINDOW,
        # 向后兼容：从百分比计算绝对值
        "threshold_warn": int(CONTEXT_WINDOW * PCT_WARN / 100),
        "threshold_compress": int(CONTEXT_WINDOW * PCT_COMPRESS / 100),
        "threshold_critical": int(CONTEXT_WINDOW * PCT_CRITICAL / 100),
        "mode_warn": "light",
        "mode_compress": "deep",
        "mode_critical": "extreme",
    }


# ── 状态管理 ──
def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {
        "session_total_tokens": 0,
        "session_tool_tokens": 0,         # v4.0: 累计工具调用Token
        "last_session_line": 0,            # v4.0: JSONL读取位置
        "calibrated_total_tokens": 0,
        "response_count": 0,
        "last_action": "none",
        "last_compress_at": None,
        "history": [],
    }


def save_state(state: dict):
    state["history"] = state.get("history", [])[-20:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))


# ── 主逻辑 ──
def watchdog():
    """Token 看门狗 v4.0 — 真实工具调用感知校准"""
    body = os.environ.get("BODY", "")
    duration = int(os.environ.get("DURATION", "0"))
    status = os.environ.get("STATUS", "completed")
    session_file = os.environ.get("DEEPCODE_SESSION_FILE", "")
    
    settings = load_settings()
    if not settings.get("enabled", True):
        return
    
    state = load_state()
    new_tokens = estimate_tokens(body)
    state["session_total_tokens"] += new_tokens
    state["response_count"] += 1
    
    # ── v4.0: 从会话JSONL读取真实工具调用Token ──
    tool_tokens = None
    if session_file:
        last_line = state.get("last_session_line", 0)
        tool_delta, new_last_line = estimate_tool_tokens_from_session(session_file, last_line)
        state["session_tool_tokens"] = state.get("session_tool_tokens", 0) + tool_delta
        state["last_session_line"] = new_last_line
        tool_tokens = state["session_tool_tokens"]
    
    # ── 校准 ──
    cal = calibrate_total(
        state["session_total_tokens"],
        state["response_count"],
        duration,
        tool_tokens=tool_tokens,
    )
    state["calibrated_total_tokens"] = cal["calibrated_total"]
    
    # ── 用校准值判定 (v5.0: 百分比阈值) ──
    total = cal["calibrated_total"]
    ctx_window = settings.get("context_window", CONTEXT_WINDOW)
    usage_pct = round(total / ctx_window * 100, 1) if ctx_window > 0 else 0
    
    action = "none"
    mode = None
    
    pct_warn = settings.get("pct_warn", PCT_WARN)
    pct_compress = settings.get("pct_compress", PCT_COMPRESS)
    pct_critical = settings.get("pct_critical", PCT_CRITICAL)
    
    if usage_pct >= pct_critical:
        action = "compress"
        mode = settings["mode_critical"]
    elif usage_pct >= pct_compress:
        action = "compress"
        mode = settings["mode_compress"]
    elif usage_pct >= pct_warn:
        action = "warn"
        mode = settings["mode_warn"]
    
    entry = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "response_count": state["response_count"],
        "new_tokens_raw": new_tokens,
        "total_raw": state["session_total_tokens"],
        "tool_tokens": state.get("session_tool_tokens", 0),
        "total_calibrated": total,
        "usage_pct": usage_pct,
        "context_window": ctx_window,
        "action": action,
        "mode": mode,
    }
    state["last_action"] = action
    state["history"].append(entry)
    
    if action == "compress":
        state["last_compress_at"] = entry["time"]
        state["session_total_tokens"] = 0
        state["session_tool_tokens"] = 0
        state["calibrated_total_tokens"] = 0
    
    save_state(state)
    
    # ── 写压缩日志 ──
    with open(COMPRESS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    
    # ── 打印状态 (v5.0: 含使用率百分比) ──
    if action == "compress":
        print(f"[TokenSaver] COMPRESS {usage_pct}% ({total}t/{ctx_window}t) mode={mode}", flush=True)
    elif action == "warn":
        print(f"[TokenSaver] WARN {usage_pct}% ({total}t/{ctx_window}t)", flush=True)


if __name__ == "__main__":
    watchdog()
