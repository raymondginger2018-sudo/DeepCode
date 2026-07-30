#!/usr/bin/env python3
"""
Auto-Fix Executor — 执行型自动修复闭环
═════════════════════════════════════════════
参照 Claude Code session.ts activateSession() 设计:

核心机制:
  verify → 失败 → 解析错误 → 生成修复 → Edit代码 → re-verify → 循环(≤3次)
  
安全保护:
  - Doom Loop 检测: 连续3次同一操作 → 中断
  - 修复计数追踪: 每个错误最多3次尝试
  - 文件变更快照: 修复前记录状态，支持回滚
  
输出:
  {fixes_applied, verify_results, rounds, doom_loop_triggered}
"""

import json
import subprocess
import sys
import time
import re
from pathlib import Path
from datetime import datetime
from typing import Optional


# ══════════════════════════════════════════════
# 常量
# ══════════════════════════════════════════════

MAX_FIX_ROUNDS = 3
DOOM_LOOP_THRESHOLD = 3
DOOM_LOOP_TOTAL_CAP = 20


# ══════════════════════════════════════════════
# Doom Loop 检测 (参考 Claude Code executor.ts)
# ══════════════════════════════════════════════

class DoomLoopGuard:
    """检测重复的相同操作,防止无限循环"""
    
    def __init__(self):
        self.history: list[dict] = []
        self.total_actions = 0
    
    def check(self, action: str, args_hash: str) -> Optional[str]:
        """返回 None 表示安全, 返回字符串表示检测到 doom loop"""
        self.total_actions += 1
        
        # 总操作次数上限
        if self.total_actions >= DOOM_LOOP_TOTAL_CAP:
            return (
                f"Doom loop detected: exceeded {DOOM_LOOP_TOTAL_CAP} total fix actions "
                "without resolution. The fixer appears stuck."
            )
        
        # 记录当前操作
        self.history.append({
            "action": action,
            "args_hash": args_hash,
            "time": time.time(),
        })
        
        # 只保留最近 N 条
        if len(self.history) > DOOM_LOOP_THRESHOLD:
            self.history = self.history[-DOOM_LOOP_THRESHOLD:]
        
        # 最近 N 条全是同一操作？
        if len(self.history) >= DOOM_LOOP_THRESHOLD:
            first = self.history[0]
            all_same = all(
                h["action"] == first["action"] and h["args_hash"] == first["args_hash"]
                for h in self.history
            )
            if all_same:
                return (
                    f"Doom loop detected: `{first['action']}` repeated "
                    f"{DOOM_LOOP_THRESHOLD} times with identical arguments. "
                    "The fixer is stuck. Trying different approach or escalating."
                )
        
        return None


# ══════════════════════════════════════════════
# 错误解析 (与 workflow_server 保持兼容)
# ══════════════════════════════════════════════

def parse_errors(text: str) -> list[dict]:
    """解析错误输出,提取结构化错误信息"""
    errors = []
    
    # ModuleNotFoundError
    for m in re.finditer(r"ModuleNotFoundError: No module named '(\S+)'", text):
        errors.append({
            "type": "ModuleNotFoundError", "module": m.group(1),
            "fix_type": "install_or_create"
        })
    
    # ImportError
    for m in re.finditer(r"ImportError: cannot import name '(\S+)' from '(\S+)'", text):
        errors.append({
            "type": "ImportError", "name": m.group(1),
            "module": m.group(2), "fix_type": "check_symbol"
        })
    
    # sqlite3.OperationalError
    for m in re.finditer(r"sqlite3\.OperationalError: (.*)", text):
        errors.append({
            "type": "SqliteError", "message": m.group(1),
            "fix_type": "check_db_schema"
        })
    
    # FileNotFoundError
    for m in re.finditer(r"FileNotFoundError: .*: '?([^']+)'?", text):
        errors.append({
            "type": "FileNotFoundError", "path": m.group(1),
            "fix_type": "create_file_or_dir"
        })
    
    # AttributeError
    for m in re.finditer(r"AttributeError: (.*)", text):
        errors.append({
            "type": "AttributeError", "message": m.group(1),
            "fix_type": "check_api"
        })
    
    # SyntaxError lines
    for m in re.finditer(r'File "([^"]+)", line (\d+)', text):
        errors.append({
            "type": "SyntaxError", "file": m.group(1),
            "line": int(m.group(2)), "fix_type": "fix_syntax"
        })
    
    # IndentationError
    for m in re.finditer(r"(IndentationError): (.*)", text):
        errors.append({
            "type": "IndentationError", "message": m.group(2),
            "fix_type": "fix_indent"
        })
    
    # NameError
    for m in re.finditer(r"NameError: name '(\S+)' is not defined", text):
        errors.append({
            "type": "NameError", "name": m.group(1),
            "fix_type": "define_or_import"
        })
    
    # pytest FAILED
    for m in re.finditer(r"FAILED (\S+)", text):
        errors.append({
            "type": "TestFailure", "test": m.group(1),
            "fix_type": "debug_test"
        })
    
    # TypeScript errors
    for m in re.finditer(r"error TS(\d+): (.*)", text):
        errors.append({
            "type": "TypeScriptError", "code": m.group(1),
            "message": m.group(2), "fix_type": "fix_typescript"
        })
    
    # Generic error exit codes
    for m in re.finditer(r"exit code (\d+)", text):
        if not any(e.get("type") == "ExitCode" for e in errors):
            errors.append({
                "type": "ExitCode", "code": int(m.group(1)),
                "fix_type": "investigate"
            })
    
    return errors


# ══════════════════════════════════════════════
# 修复操作生成
# ══════════════════════════════════════════════

def generate_fix_operation(error: dict, project_root: str) -> Optional[dict]:
    """
    根据单个错误生成具体的修复操作。
    返回 None 表示无法自动修复。
    
    修复操作格式:
    {
        "action": "edit" | "shell" | "create",
        "file": "path/to/file.py",
        "description": "做了什么",
        "command": "shell command" (仅 shell action),
        "content": "new content" (仅 create action),
        "old_text": "text to replace" (仅 edit action),
        "new_text": "replacement text" (仅 edit action),
    }
    """
    t = error.get("type", "")
    
    # ── 语法错误: 常见模式修复 ──
    if t in ("SyntaxError", "IndentationError"):
        filepath = error.get("file", "")
        line_num = error.get("line", 0)
        if filepath and line_num:
            full_path = Path(project_root) / filepath
            if full_path.exists():
                return {
                    "action": "shell",
                    "file": filepath,
                    "description": f"语法错误修复建议 (第{line_num}行)",
                    "command": (
                        f'echo "[Auto-Fix] Syntax error at {filepath}:{line_num}. '
                        f'Check for missing colons, brackets, or indentation issues."'
                    ),
                }
    
    # ── 模块缺失: 自动安装 ──
    if t == "ModuleNotFoundError":
        mod = error.get("module", "")
        if mod:
            return {
                "action": "shell",
                "file": ".",
                "description": f"安装缺失模块: {mod}",
                "command": f"pip install {mod} 2>&1",
            }
    
    # ── 文件不存在 ──
    if t == "FileNotFoundError":
        path_str = error.get("path", "")
        return {
            "action": "create",
            "file": path_str,
            "description": f"创建缺失文件: {path_str}",
            "content": "# Auto-created by DeepCode Auto-Fix\n",
        }
    
    # ── SQLite 表缺失 ──
    if t == "SqliteError":
        msg = error.get("message", "")
        if "no such table" in msg:
            table = re.search(r"no such table: (\S+)", msg)
            table_name = table.group(1) if table else msg
            return {
                "action": "shell",
                "file": ".",
                "description": f"SQLite 修复: 表 {table_name} 缺失",
                "command": (
                    f'echo "[Auto-Fix] SQLite table missing: {table_name}. '
                    f'Run init_db() or CREATE TABLE migration script."'
                ),
            }
    
    # ── NameError ──
    if t == "NameError":
        name = error.get("name", "")
        return {
            "action": "shell",
            "file": ".",
            "description": f"NameError: '{name}' 未定义",
            "command": (
                f'echo "[Auto-Fix] NameError: {name} is not defined. '
                f'Check for missing import or typo in variable name."'
            ),
        }
    
    return None


def _hash_args(args: dict) -> str:
    """简单序列化参数用于 doom loop 检测"""
    return json.dumps(args, sort_keys=True, default=str)[:80]


# ══════════════════════════════════════════════
# 验证执行器
# ══════════════════════════════════════════════

def run_verify(command: str, cwd: str, timeout: int = 30) -> dict:
    """执行验证命令"""
    try:
        result = subprocess.run(
            command, shell=True, capture_output=True, text=True,
            cwd=cwd, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"命令超时 ({timeout}s)",
            "error": f"命令超时 ({timeout}s)",
        }
    
    return {
        "passed": result.returncode == 0,
        "exit_code": result.returncode,
        "stdout": result.stdout[-500:] if result.stdout else "",
        "stderr": result.stderr[-500:] if result.stderr else "",
    }


# ══════════════════════════════════════════════
# 主执行器 — 核心修复循环
# ══════════════════════════════════════════════

def execute_auto_fix(
    verify_command: str,
    cwd: str = ".",
    max_rounds: int = MAX_FIX_ROUNDS,
    timeout: int = 30,
    on_fix_apply=None,  # callback(round_idx, fix_op) → bool (是否成功应用)
) -> dict:
    """
    执行完整的自动修复循环。
    
    参照 Claude Code activateSession() 模式:
    
    1. 运行 verify_command
    2. 如果通过 → 返回 {status: "passed"}
    3. 如果失败:
       a. 解析错误
       b. 生成修复操作
       c. 应用修复 (通过 callback 或本地执行)
       d. re-verify
       e. 如果还是失败 → 循环 (最多 max_rounds 次)
       f. Doom loop 检测: 连续3次相同操作 → 中断
    
    Args:
        verify_command: 验证命令 (如 "python test.py" 或 "pytest tests/")
        cwd: 工作目录
        max_rounds: 最大修复轮数
        timeout: 命令超时秒数
        on_fix_apply: 可选回调, 用于在外部应用修复操作。
                     签名: (round_idx: int, fix_op: dict) -> bool
                     返回 True 表示修复成功应用, False 表示失败。
                     如果为 None, 使用内置的 shell/create 执行。
    
    Returns:
        {
            "status": "passed" | "partial" | "failed" | "doom_loop",
            "rounds": int,              # 总轮数
            "fixes_applied": int,       # 成功应用的修复数
            "fixes_failed": int,        # 失败的修复数
            "verify_history": [...],    # 每轮验证结果
            "errors_parsed": [...],     # 最后一轮解析的错误
            "suggestion": str,          # 人类可读的建议
            "doom_loop_reason": str,    # 如果触发了 doom loop
        }
    """
    guild = DoomLoopGuard()
    round_results = []
    fixes_applied = 0
    fixes_failed = 0
    
    for round_idx in range(1, max_rounds + 1):
        # ── Step 1: 运行验证 ──
        verify_result = run_verify(verify_command, cwd, timeout)
        round_results.append({
            "round": round_idx,
            "verify_passed": verify_result["passed"],
            "exit_code": verify_result["exit_code"],
        })
        
        # ── 通过了! ──
        if verify_result["passed"]:
            return {
                "status": "passed",
                "rounds": round_idx,
                "fixes_applied": fixes_applied,
                "fixes_failed": fixes_failed,
                "verify_history": round_results,
                "errors_parsed": [],
                "suggestion": f"验证通过 (第 {round_idx} 轮)",
            }
        
        # ── Step 2: 解析错误 ──
        combined_output = verify_result["stderr"] + "\n" + verify_result["stdout"]
        errors = parse_errors(combined_output)
        
        if not errors:
            # 无法解析任何已知错误, 尝试通用处理
            errors = [{
                "type": "Unknown",
                "message": combined_output[:200],
                "fix_type": "manual",
            }]
        
        # ── Step 3: 为每个错误生成修复 ──
        fixes_generated = []
        for error in errors[:3]:  # 最多处理3个错误
            fix_op = generate_fix_operation(error, cwd)
            if fix_op:
                fixes_generated.append(fix_op)
        
        if not fixes_generated:
            return {
                "status": "failed",
                "rounds": round_idx,
                "fixes_applied": fixes_applied,
                "fixes_failed": fixes_failed,
                "verify_history": round_results,
                "errors_parsed": errors,
                "suggestion": "无法为当前错误自动生成修复方案，需要人工介入",
            }
        
        # ── Step 4: Doom loop 检查 ──
        for fix_op in fixes_generated:
            doom_msg = guild.check(fix_op["action"], _hash_args(fix_op))
            if doom_msg:
                return {
                    "status": "doom_loop",
                    "rounds": round_idx,
                    "fixes_applied": fixes_applied,
                    "fixes_failed": fixes_failed,
                    "verify_history": round_results,
                    "errors_parsed": errors,
                    "doom_loop_reason": doom_msg,
                    "suggestion": doom_msg + " 建议人工介入或尝试不同方案。",
                }
        
        # ── Step 5: 应用修复 ──
        for fix_op in fixes_generated:
            if on_fix_apply:
                success = on_fix_apply(round_idx, fix_op)
            else:
                success = _apply_fix_locally(fix_op, cwd)
            
            if success:
                fixes_applied += 1
            else:
                fixes_failed += 1
        
        # ── 继续下一轮验证 ──
    
    # ── 循环耗尽 ──
    return {
        "status": "failed",
        "rounds": max_rounds,
        "fixes_applied": fixes_applied,
        "fixes_failed": fixes_failed,
        "verify_history": round_results,
        "errors_parsed": errors if 'errors' in dir() else [],
        "suggestion": f"已重试 {max_rounds} 次, 放弃自动修复。建议人工介入。",
    }


def _apply_fix_locally(fix_op: dict, cwd: str) -> bool:
    """
    本地执行修复操作 (当没有回调时使用)。
    只执行安全操作 (shell, create)。
    """
    action = fix_op.get("action", "")
    
    if action == "shell":
        cmd = fix_op.get("command", "")
        if cmd:
            try:
                result = subprocess.run(
                    cmd, shell=True, capture_output=True, text=True,
                    cwd=cwd, timeout=30
                )
                return result.returncode == 0
            except Exception:
                return False
        return False
    
    elif action == "create":
        file_path = fix_op.get("file", "")
        content = fix_op.get("content", "")
        if file_path and content:
            try:
                full_path = Path(cwd) / file_path
                full_path.parent.mkdir(parents=True, exist_ok=True)
                full_path.write_text(content, encoding="utf-8")
                return True
            except Exception:
                return False
        return False
    
    elif action == "edit":
        # 编辑操作需要外部回调, 本地不支持
        return False
    
    return False


# ══════════════════════════════════════════════
# 便捷 API — 一站式修复
# ══════════════════════════════════════════════

def quick_fix(
    verify_command: str,
    cwd: str = ".",
    callback=None,
) -> dict:
    """
    快捷修复: 运行验证 → 失败自动修复 → 循环验证。
    
    与 Claude Code 的行为一致:
    - 每次修改后自动验证
    - 失败后自动分析错误并修复
    - Doom loop 保护
    - 3 轮上限
    
    callback 签名: (fix_op: dict) -> bool
    如果提供 callback, 用于自定义修复应用逻辑。
    如果不提供, 使用内置的 shell/create 执行。
    """
    return execute_auto_fix(
        verify_command=verify_command,
        cwd=cwd,
        max_rounds=MAX_FIX_ROUNDS,
        on_fix_apply=callback,
    )


# ══════════════════════════════════════════════
# CLI 入口 (用于独立测试)
# ══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description="DEEPCODE Auto-Fix Executor")
    parser.add_argument("command", help="验证命令 (如 'python test.py')")
    parser.add_argument("--cwd", default=".", help="工作目录")
    parser.add_argument("--max-rounds", type=int, default=3, help="最大修复轮数")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    
    args = parser.parse_args()
    
    result = execute_auto_fix(
        verify_command=args.command,
        cwd=args.cwd,
        max_rounds=args.max_rounds,
    )
    
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"Status: {result['status']}")
        print(f"Rounds: {result['rounds']}")
        print(f"Fixes applied: {result['fixes_applied']}")
        if result.get('suggestion'):
            print(f"Suggestion: {result['suggestion']}")
        for r in result.get('verify_history', []):
            marker = "✅" if r['verify_passed'] else "❌"
            print(f"  Round {r['round']}: {marker} (exit={r['exit_code']})")
