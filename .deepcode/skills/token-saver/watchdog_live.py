#!/usr/bin/env python3
"""
Live Watchdog v2.0 — 实时监控会话 JSONL，滑动窗口估算上下文 Token。

核心改进 (v1.0 → v2.0)：
  JSONL 存储全量历史（可达数百KB），但 LLM 上下文窗口仅 ~16K。
  因此不再累加全部历史，改为每次扫描时只取文件尾部消息，
  模拟 Deep Code 的上下文管理：保留最近 N 条 tool 消息 +
  所有 assistant/user 消息，直到总 Token 接近 16K 上限。

用法：
  python watchdog_live.py
  （在 Deep Code 会话期间后台运行）
"""

import os, sys, json, re, time
from pathlib import Path
from datetime import datetime

PROJECTS_DIR = Path.home() / ".deepcode" / "projects" / "F-DEEPCODE"
SKILL_DIR = Path(__file__).resolve().parent
DATA_DIR = SKILL_DIR / "data"
STATE_FILE = DATA_DIR / "watchdog_state.json"
DATA_DIR.mkdir(exist_ok=True)

# ── Token 估算 ──
SYSTEM_BASELINE = 2500
USER_OVERHEAD = 100
TOOL_SCHEMA_OVERHEAD = 150
CODE_BONUS = 1.5

def estimate_tokens(text: str, cap: int = None) -> int:
    if not text:
        return 0
    cn = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    sym = sum(1 for c in text if c in '{}[]()<>:=+-*/|&!@#$%^.,;`')
    indent = len(re.findall(r'^[ \t]{4,}', text, re.MULTILINE))
    other = len(text) - cn
    bonus = CODE_BONUS if (indent > 3 or sym > len(text) * 0.05) else 1.0
    raw = int(cn * 2.0 + other * 0.4 * bonus)
    return min(raw, cap) if cap else raw

# ── 设置 ──
CONTEXT_WINDOW = 16000
PCT_WARN = 70
PCT_COMPRESS = 90
PCT_CRITICAL = 98

# ── 文件查找 ──
def find_active_session():
    if not PROJECTS_DIR.exists():
        return None
    best, best_time = None, 0
    for f in PROJECTS_DIR.glob("*.jsonl"):
        mtime = f.stat().st_mtime
        if mtime > best_time:
            best_time = mtime
            best = f
    return best

# ── 核心：从尾部滑动窗口估算 ──
TOOL_MSG_CAP = 3000   # 单条 tool 消息 Token 上限（模拟 Deep Code 截断）
BODY_MSG_CAP = 2000   # 单条 assistant 消息 Token 上限

def estimate_from_tail(filepath: str, max_tool_messages: int = 5, max_body_messages: int = 8):
    """
    从 JSONL 尾部读取消息，模拟上下文窗口。
    - 保留最近 max_tool_messages 条 tool 消息（每条 cap TOOL_MSG_CAP）
    - 保留最近 max_body_messages 条 assistant/user 消息（每条 cap BODY_MSG_CAP）
    - system 消息始终保留
    """
    all_msgs = []
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    all_msgs.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception:
        return {"calibrated": 0, "pct": 0, "tool_count": 0, "assistant_count": 0, "error": True}

    # 从尾部收集
    kept = []
    tool_kept = 0
    body_kept = 0
    for msg in reversed(all_msgs):
        role = msg.get('role', '')
        if role == 'tool':
            if tool_kept >= max_tool_messages:
                continue
            tool_kept += 1
            kept.append(msg)
        elif role in ('assistant', 'user'):
            if role == 'assistant':
                if body_kept >= max_body_messages:
                    continue
                body_kept += 1
            kept.append(msg)
        else:
            # system / skill 消息始终保留
            kept.append(msg)

    kept.reverse()

    # 统计
    tool_tokens = 0
    body_tokens = 0
    responses = 0
    tool_count = 0

    for msg in kept:
        role = msg.get('role', '')
        content = msg.get('content', '')

        if role == 'tool' and content:
            tool_count += 1
            text = content
            if isinstance(content, list):
                text = ' '.join(str(t.get('text', '')) for t in content if isinstance(t, dict))
            tool_tokens += estimate_tokens(str(text), cap=TOOL_MSG_CAP)

        if role == 'assistant' and msg.get('messageParams'):
            try:
                tcs = msg['messageParams'].get('tool_calls', [])
                tool_tokens += len(tcs) * TOOL_SCHEMA_OVERHEAD
            except Exception:
                pass

        if role == 'assistant' and content:
            body_tokens += estimate_tokens(str(content), cap=BODY_MSG_CAP)
            responses += 1

        if role == 'user' and content:
            body_tokens += USER_OVERHEAD

    calibrated = SYSTEM_BASELINE + body_tokens + tool_tokens + responses * USER_OVERHEAD
    pct = round(calibrated / CONTEXT_WINDOW * 100, 1)

    return {
        "calibrated": calibrated,
        "pct": pct,
        "tool_count": tool_count,
        "assistant_count": responses,
        "tool_tokens": tool_tokens,
        "body_tokens": body_tokens,
        "file_size_kb": round(Path(filepath).stat().st_size / 1024, 1) if Path(filepath).exists() else 0,
        "error": False,
    }

# ── 主循环 ──
def run():
    print("[WatchdogLive v2.0] 滑动窗口模式 — 每 5 秒扫描", flush=True)
    prev_hash = ""

    try:
        while True:
            session_file = find_active_session()
            if not session_file:
                time.sleep(5)
                continue

            sf_path = str(session_file)
            # 文件内容摘要（大小+行数），用于检测变化
            try:
                curr_size = session_file.stat().st_size
                with open(sf_path, 'r', encoding='utf-8') as f:
                    lines = sum(1 for _ in f)
                curr_hash = f"{curr_size}:{lines}"
            except Exception:
                time.sleep(5)
                continue

            if curr_hash != prev_hash:
                prev_hash = curr_hash
                est = estimate_from_tail(sf_path, max_tool_messages=5, max_body_messages=8)

                if est.get("error"):
                    time.sleep(5)
                    continue

                # 判定
                action = "none"
                if est["pct"] >= PCT_CRITICAL:
                    action = "critical"
                elif est["pct"] >= PCT_COMPRESS:
                    action = "compress"
                elif est["pct"] >= PCT_WARN:
                    action = "warn"

                icon = {"none": "·", "warn": "⚠", "compress": "🔴", "critical": "🚨"}.get(action, "?")
                now = datetime.now().strftime("%H:%M:%S")
                print(f"[WatchdogLive] {icon} {est['pct']:.0f}% | "
                      f"校准={est['calibrated']}t/{CONTEXT_WINDOW}t | "
                      f"tool({est['tool_count']}条/{est['tool_tokens']}t) "
                      f"body({est['assistant_count']}轮/{est['body_tokens']}t) | "
                      f"文件{est['file_size_kb']:.0f}KB {lines}行", flush=True)

                # 写入 state 文件
                state = {
                    "session_total_tokens": est["body_tokens"],
                    "session_tool_tokens": est["tool_tokens"],
                    "calibrated_total_tokens": est["calibrated"],
                    "response_count": est["assistant_count"],
                    "last_action": action,
                    "last_update": now,
                    "last_session_file": sf_path,
                    "history": [{
                        "time": now,
                        "total_calibrated": est["calibrated"],
                        "usage_pct": est["pct"],
                        "action": action,
                        "tool_count": est["tool_count"],
                    }],
                }
                try:
                    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))
                except Exception:
                    pass

            time.sleep(5)

    except KeyboardInterrupt:
        print("[WatchdogLive] 已停止", flush=True)


if __name__ == "__main__":
    run()
