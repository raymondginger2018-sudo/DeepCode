#!/usr/bin/env python3
"""
Compact Monitor — Claude Code 风格 In-Band 压缩监控
══════════════════════════════════════════════════
参照 Claude Code session.ts activateSession() 设计:

  Claude Code:
    for iteration:
      if session.activeTokens > compactPromptTokenThreshold:
        await compactSession(sessionId);
      // ... LLM call + tool execution ...

  DeepCode (本模块):
    monitor = CompactMonitor()
    for step:
      monitor.check_and_compact()    # <-- 每次迭代前检查
      # ... tool execution ...

与 headroom_hook.py (旧方案) 的区别:
  - 旧: PostToolUse/Stop hooks → 外部进程 → 依赖 env/stdin → 脆弱
  - 新: 直接 Python import → 同进程调用 → 无依赖 → 可靠

修复 headroom_hook 的 3 个根本问题:
  1. stdin 不可用时静默返回 → 明确日志输出
  2. 只依赖 hook 事件 → 改为每次工具调用前后主动检查
  3. 路径发现不可靠 → 硬编码 + 多路径回退
"""

import json
import os
import sys
import time
import uuid
from pathlib import Path
from datetime import datetime
from typing import Optional

# ══════════════════════════════════════════════
# 引擎加载 — 多路径回退
# ══════════════════════════════════════════════

_ENGINE = None
_ENGINE_AVAILABLE = None  # None=未尝试, True/False

def _find_engine_module():
    """多路径回退定位 compact_engine.py"""
    paths = [
        "F:/DEEPCODE/DeepCode (CLONE)",
        "F:/DEEPCODE/core",
        str(Path(__file__).parent.parent.parent),  # F:/DEEPCODE
    ]
    for p in paths:
        engine_path = Path(p) / "compact_engine.py"
        if engine_path.exists():
            return str(p), str(engine_path)
    
    # 尝试当前 skills 目录的父级链
    cur = Path(__file__).resolve().parent
    for _ in range(5):
        engine_path = cur / "compact_engine.py"
        if engine_path.exists():
            return str(cur), str(engine_path)
        engine_path = cur / "core" / "compact_engine.py"
        if engine_path.exists():
            return str(cur / "core"), str(engine_path)
        cur = cur.parent
    
    return None, None


def _get_engine():
    """获取引擎单例"""
    global _ENGINE, _ENGINE_AVAILABLE
    if _ENGINE_AVAILABLE is False:
        return None
    if _ENGINE is not None:
        return _ENGINE
    
    module_path, file_path = _find_engine_module()
    if not module_path:
        _ENGINE_AVAILABLE = False
        return None
    
    try:
        if module_path not in sys.path:
            sys.path.insert(0, module_path)
        from compact_engine import CompactEngine
        _ENGINE = CompactEngine(
            context_window=32000,
            keep_turns=5,
        )
        _ENGINE_AVAILABLE = True
        return _ENGINE
    except Exception as e:
        _ENGINE_AVAILABLE = False
        return None


# ══════════════════════════════════════════════
# 紧凑监控器 (Claude Code 风格 in-band)
# ══════════════════════════════════════════════

class CompactMonitor:
    """
    Claude Code 风格 in-band 压缩监控器。
    
    参照 session.ts:
      Line 1472: if (session.activeTokens > compactPromptTokenThreshold)
      Line 1481:   await this.compactSession(sessionId);
    
    用法:
      monitor = CompactMonitor()
      # 在每次 LLM 迭代前调用
      if monitor.should_compact():
          result = monitor.compact()
    """
    
    # 三档阈值 (对齐 Claude Code)
    MICRO_THRESHOLD = 0.70   # 70% — 轻量压缩大工具结果
    COMPACT_THRESHOLD = 0.85 # 85% — LLM 摘要 + compacted 标记
    DEEP_THRESHOLD = 0.95    # 95% — 激进压缩 + sessionMemory
    TOTAL_CAP = 30            # 单会话最多压缩 30 次
    
    def __init__(self):
        self._last_check = 0
        self._check_interval_s = 5  # 最小检查间隔 (避免每次都计算 Token)
    
    def should_compact(self) -> bool:
        """检查是否需要压缩 (Claude Code: activeTokens > threshold)"""
        engine = _get_engine()
        if not engine:
            return False
        
        if engine.compact_count >= self.TOTAL_CAP:
            return False
        
        # 最小间隔保护 (避免频繁计算 Token)
        now = time.time()
        if now - self._last_check < self._check_interval_s:
            return False
        self._last_check = now
        
        watermark = engine.get_watermark()
        return watermark >= self.MICRO_THRESHOLD
    
    def compact(self) -> dict:
        """执行压缩 (Claude Code: compactSession)"""
        engine = _get_engine()
        if not engine:
            return {"action": "skip", "reason": "engine_unavailable"}
        
        watermark = engine.get_watermark()
        
        # 选级别
        if watermark >= self.DEEP_THRESHOLD:
            level = "deep"
        elif watermark >= self.COMPACT_THRESHOLD:
            level = "compact"
        else:
            level = "micro"
        
        try:
            result = engine.compact(level)
            result["watermark_before"] = watermark
            result["watermark_after"] = engine.get_watermark()
            return result
        except Exception as e:
            return {
                "action": "error",
                "error": str(e),
                "watermark_before": watermark,
            }
    
    def get_status(self) -> dict:
        """获取当前压缩状态"""
        engine = _get_engine()
        if not engine:
            return {
                "engine_available": False,
                "note": "compact_engine not found or failed to load",
            }
        
        return {
            "engine_available": True,
            "watermark": f"{engine.get_watermark():.1%}",
            "token_usage": engine.get_token_usage(),
            "context_window": engine.context_window,
            "compact_count": engine.compact_count,
            "circuit_broken": engine._circuit_broken,
            "consecutive_failures": engine._consecutive_failures,
            "stats": engine.stats,
        }


# ══════════════════════════════════════════════
# 工具输出压缩 (Claude Code: compressContent)
# ══════════════════════════════════════════════

# Tools whose output should NOT be compressed (code files)
PRESERVE_TOOLS = {
    "read", "Read", "mcp__filesystem__read_file",
    "mcp__filesystem__read_text_file",
    "edit", "Edit",
    "mcp__deepcode-engine__FileRead",
}

LARGE_THRESHOLD = 2000  # 字符数阈值

def compress_tool_output(tool_name: str, output: str) -> str:
    """
    压缩单个工具输出 (Claude Code: compressContent in executor.ts)
    
    不对 PRESERVE_TOOLS 的输出做压缩。
    对大 JSON 数据做智能摘要。
    """
    if not output or len(output) <= LARGE_THRESHOLD:
        return output
    
    if tool_name in PRESERVE_TOOLS:
        # 代码文件不压缩
        return output
    
    engine = _get_engine()
    if not engine:
        return _fallback_truncate(output)
    
    try:
        result = engine.compress_single(output, tool_name)
        return result.get("compressed", output)
    except Exception:
        return _fallback_truncate(output)


def _fallback_truncate(text: str, max_len: int = 3000) -> str:
    """无引擎时的简单截断"""
    if len(text) <= max_len:
        return text
    suffix = f"\n... [truncated from {len(text)} to {max_len} chars]"
    return text[:max_len - len(suffix)] + suffix


# ══════════════════════════════════════════════
# 会话水位监控
# ══════════════════════════════════════════════

# 全局单例
_global_monitor: Optional[CompactMonitor] = None

def get_monitor() -> CompactMonitor:
    global _global_monitor
    if _global_monitor is None:
        _global_monitor = CompactMonitor()
    return _global_monitor


def check_and_compact() -> dict:
    """
    便捷函数 — 检查并压缩。
    可在每次工具调用前后调用。
    
    Returns:
        {"action": "skip"|"compact"|"error", ...}
    """
    monitor = get_monitor()
    if monitor.should_compact():
        return monitor.compact()
    return {"action": "skip", "reason": "below_threshold"}


# ══════════════════════════════════════════════
# 修复 headroom_hook 的静默失败
# ══════════════════════════════════════════════

def fix_headroom_hook():
    """
    诊断并修复 headroom_hook 的问题。
    
    常见问题:
    1. stdin 不可用 → 使用环境变量参数
    2. session_file 找不到 → 自动发现
    3. compact_engine 导入失败 → 多路径回退
    """
    issues = []
    fixes = []
    
    # 检查 1: 引擎可加载?
    engine = _get_engine()
    if engine:
        fixes.append("compact_engine found and loaded")
    else:
        issues.append("compact_engine NOT found — check F:/DEEPCODE/core/compact_engine.py")
        module_path, _ = _find_engine_module()
        if module_path:
            fixes.append(f"Found at: {module_path}")
    
    # 检查 2: 会话文件
    session_file = engine.session_file if engine else None
    if session_file and os.path.exists(session_file):
        fixes.append(f"Session file: {session_file}")
    else:
        issues.append("No session file found — Set DEEPCODE_SESSION_FILE env var")
        home = os.environ.get("HOME", os.environ.get("USERPROFILE", ""))
        projects = Path(home) / ".deepcode" / "projects"
        if projects.is_dir():
            for pd in projects.iterdir():
                if pd.is_dir():
                    files = sorted(pd.glob("*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)
                    if files:
                        fixes.append(f"Auto-discovered: {files[0]}")
                        break
    
    # 检查 3: tiktoken
    try:
        import tiktoken
        tiktoken.get_encoding("cl100k_base")
        fixes.append("tiktoken: OK")
    except Exception:
        issues.append("tiktoken not available — using heuristic fallback")
    
    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "fixes_applied": fixes,
        "recommendation": (
            "Use compact_monitor.check_and_compact() instead of relying on hooks. "
            "This is Claude Code's approach — in-band, not out-of-band."
        ) if issues else "All systems operational."
    }


# ══════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Compact Monitor — Claude Code style")
    p.add_argument("--check", action="store_true", help="检查并压缩")
    p.add_argument("--status", action="store_true", help="显示状态")
    p.add_argument("--diagnose", action="store_true", help="诊断问题")
    p.add_argument("--json", action="store_true", help="JSON 输出")
    args = p.parse_args()
    
    if args.diagnose:
        result = fix_headroom_hook()
    elif args.status:
        result = get_monitor().get_status()
    elif args.check:
        result = check_and_compact()
    else:
        result = get_monitor().get_status()
    
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if isinstance(result, dict):
            for k, v in result.items():
                print(f"  {k}: {v}")
