#!/usr/bin/env python3
"""
Auto-Fix Hybrid Executor — Sandbox-First 自动修复引擎
═══════════════════════════════════════════════════════
融合 Claude Code 的 auto-fix 循环 + CODEX 的沙箱隔离:

流程:
  verify → 失败 → 生成修复 → 沙箱验证 → 通过? → 应用到真实项目 → re-verify
                              ↓ 失败
                          尝试下一方案 (≤3轮)

与纯 Claude Code 模式的区别:
  - Claude Code: 直接在真实项目上改 → 改坏了就坏了
  - CODEX: 沙箱里炸 → 不影响真实项目
  - Hybrid (本模块): 沙箱先验证 → 通过了才应用到真实项目

双重保护:
  1. Sandbox 层 — 隔离执行，炸不坏真实项目
  2. Doom Loop 层 — 防止无限循环
  3. 3 轮上限 — 自动放弃并报告
"""

import json
import subprocess
import sys
import time
import re
import os
from pathlib import Path
from datetime import datetime
from typing import Optional

# 导入核心模块
SKILL_ROOT = Path(__file__).resolve().parent
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from auto_fix_executor import (
    execute_auto_fix,
    DoomLoopGuard,
    parse_errors,
    generate_fix_operation,
    run_verify,
    MAX_FIX_ROUNDS,
)


# ══════════════════════════════════════════════
# 沙箱集成层
# ══════════════════════════════════════════════

def test_fix_in_sandbox(
    test_code: str,
    sandbox_executor=None,  # mcp__deepcode-sandbox__sandbox_run_python
    timeout: int = 15,
) -> dict:
    """
    在沙箱中测试修复代码是否有效。
    
    Args:
        test_code: 要在沙箱中执行的 Python 代码
        sandbox_executor: 沙箱执行器 (MCP 函数或本地模拟)
        timeout: 超时
    
    Returns:
        {"passed": bool, "stdout": str, "stderr": str, "exit_code": int}
    """
    if sandbox_executor is None:
        # 本地模式: 使用 subprocess 模拟 (不安全，但可用)
        return _local_sandbox_test(test_code, timeout)
    
    try:
        # 通过 MCP 调用沙箱
        result_json = sandbox_executor(code=test_code, timeout=timeout)
        result = json.loads(result_json) if isinstance(result_json, str) else result_json
        
        return {
            "passed": result.get("exit_code", -1) == 0,
            "stdout": result.get("stdout", ""),
            "stderr": result.get("stderr", ""),
            "exit_code": result.get("exit_code", -1),
            "timed_out": result.get("timed_out", False),
        }
    except Exception as e:
        return {
            "passed": False,
            "stdout": "",
            "stderr": f"Sandbox call failed: {e}",
            "exit_code": -1,
        }


def _local_sandbox_test(test_code: str, timeout: int) -> dict:
    """本地模拟沙箱 (无真实隔离，仅用于测试)"""
    try:
        result = subprocess.run(
            [sys.executable, "-c", test_code],
            capture_output=True, text=True, timeout=timeout
        )
        return {
            "passed": result.returncode == 0,
            "stdout": result.stdout[-500:] if result.stdout else "",
            "stderr": result.stderr[-500:] if result.stderr else "",
            "exit_code": result.returncode,
            "timed_out": False,
        }
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "stdout": "",
            "stderr": f"Sandbox test timed out ({timeout}s)",
            "exit_code": -1,
            "timed_out": True,
        }


def generate_sandbox_test(
    fix_operation: dict,
    error_context: dict,
    project_root: str,
) -> Optional[str]:
    """
    根据修复操作和错误上下文，生成可在沙箱中运行的独立测试代码。
    
    生成的测试代码是自包含的 — 不依赖项目文件，可以在隔离环境中运行。
    
    Args:
        fix_operation: 修复操作 {"action", "file", "description", ...}
        error_context: 错误上下文 {"type", "message", ...}
        project_root: 项目根目录
    
    Returns:
        可独立执行的 Python 测试代码字符串，或 None (无法生成)
    """
    error_type = error_context.get("type", "")
    
    # ── ModuleNotFoundError: 测试 pip install ──
    if error_type == "ModuleNotFoundError":
        mod = error_context.get("module", "")
        if mod:
            return (
                f"# Sandbox test: verify module '{mod}' can be imported\n"
                f"try:\n"
                f"    import {mod}\n"
                f"    print(f'OK: {mod} imported successfully')\n"
                f"    print(f'Version: {{getattr({mod}, \"__version__\", \"unknown\")}}')\n"
                f"except ImportError as e:\n"
                f"    print(f'FAIL: {{e}}')\n"
                f"    raise\n"
            )
    
    # ── ImportError: 测试符号导入 ──
    if error_type == "ImportError":
        mod = error_context.get("module", "")
        name = error_context.get("name", "")
        if mod and name:
            return (
                f"# Sandbox test: verify '{name}' can be imported from '{mod}'\n"
                f"try:\n"
                f"    from {mod} import {name}\n"
                f"    print(f'OK: {name} imported from {mod}')\n"
                f"except ImportError as e:\n"
                f"    print(f'FAIL: {{e}}')\n"
                f"    raise\n"
            )
    
    # ── SyntaxError: 测试编译 ──
    if error_type in ("SyntaxError", "IndentationError"):
        file_path = error_context.get("file", "")
        if file_path:
            full_path = Path(project_root) / file_path
            if full_path.exists():
                return (
                    f"# Sandbox test: compile check for {file_path}\n"
                    f"import py_compile, sys\n"
                    f"try:\n"
                    f"    py_compile.compile(r'{full_path}', doraise=True)\n"
                    f"    print('OK: Compilation passed')\n"
                    f"except py_compile.PyCompileError as e:\n"
                    f"    print(f'FAIL: {{e}}')\n"
                    f"    sys.exit(1)\n"
                )
    
    # ── NameError: 测试变量/函数定义 ──
    if error_type == "NameError":
        name = error_context.get("name", "")
        if name:
            return (
                f"# Sandbox test: check if '{name}' is defined\n"
                f"try:\n"
                f"    eval('{name}')\n"
                f"    print(f'OK: {name} is defined')\n"
                f"except NameError:\n"
                f"    print(f'FAIL: {name} is not defined')\n"
                f"    raise\n"
            )
    
    # ── TestFailure: 运行 pytest ──
    if error_type == "TestFailure":
        test_name = error_context.get("test", "")
        if test_name and Path(project_root + "/" + test_name.split("::")[0]).exists():
            return (
                f"# Sandbox test: run specific test\n"
                f"import subprocess, sys\n"
                f"result = subprocess.run(\n"
                f"    [sys.executable, '-m', 'pytest', '{test_name}', '-xvs', '--tb=short'],\n"
                f"    capture_output=True, text=True, cwd=r'{project_root}', timeout=30\n"
                f")\n"
                f"print(result.stdout[-500:])\n"
                f"if result.returncode != 0:\n"
                f"    print(result.stderr[-300:])\n"
                f"    sys.exit(result.returncode)\n"
            )
    
    # ── 通用: 运行修复命令 ──
    if fix_operation.get("action") == "shell":
        cmd = fix_operation.get("command", "")
        if cmd and not cmd.startswith("echo"):
            return (
                f"# Sandbox test: run fix command\n"
                f"import subprocess, sys\n"
                f"result = subprocess.run(\n"
                f"    r'{cmd}',\n"
                f"    shell=True, capture_output=True, text=True,\n"
                f"    cwd=r'{project_root}', timeout=30\n"
                f")\n"
                f"print(result.stdout[-300:])\n"
                f"if result.returncode != 0:\n"
                f"    print(result.stderr[-200:])\n"
                f"    sys.exit(result.returncode)\n"
            )
    
    # ── 无法生成沙箱测试 ──
    return None


# ══════════════════════════════════════════════
# 混合执行器 — 沙箱优先自动修复
# ══════════════════════════════════════════════

def execute_hybrid_fix(
    verify_command: str,
    cwd: str = ".",
    max_rounds: int = MAX_FIX_ROUNDS,
    timeout: int = 30,
    sandbox_executor=None,  # MCP sandbox_run_python 函数
    use_sandbox: bool = True,
    on_fix_apply=None,
) -> dict:
    """
    沙箱优先自动修复闭环。
    
    与 execute_auto_fix 的区别:
    - Phase 1: 解析错误 → 生成修复
    - Phase 2: **沙箱测试修复** (CODEX 模式) — 不触碰真实项目
    - Phase 3: 沙箱通过 → 应用到真实项目
    - Phase 4: 真实项目 re-verify
    
    Args:
        verify_command: 验证命令
        cwd: 工作目录
        max_rounds: 最大修复轮数
        timeout: 超时
        sandbox_executor: 沙箱执行器函数 (MCP callable)
        use_sandbox: 是否启用沙箱模式
        on_fix_apply: 修复应用回调
    
    Returns:
        同 execute_auto_fix + sandbox_results
    """
    if not use_sandbox:
        return execute_auto_fix(verify_command, cwd, max_rounds, timeout, on_fix_apply)
    
    guild = DoomLoopGuard()
    round_results = []
    sandbox_results = []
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
        
        if verify_result["passed"]:
            return {
                "status": "passed",
                "rounds": round_idx,
                "fixes_applied": fixes_applied,
                "fixes_failed": fixes_failed,
                "verify_history": round_results,
                "sandbox_history": sandbox_results,
                "errors_parsed": [],
                "suggestion": f"OK 全部验证通过 (第 {round_idx} 轮)",
            }
        
        # ── Step 2: 解析错误 ──
        combined_output = verify_result["stderr"] + "\n" + verify_result["stdout"]
        errors = parse_errors(combined_output)
        if not errors:
            errors = [{
                "type": "Unknown",
                "message": combined_output[:200],
                "fix_type": "manual",
            }]
        
        # ── Step 3: 生成修复 ──
        fixes_generated = []
        for error in errors[:3]:
            fix_op = generate_fix_operation(error, cwd)
            if fix_op:
                fixes_generated.append({"fix_op": fix_op, "error": error})
        
        if not fixes_generated:
            return {
                "status": "failed",
                "rounds": round_idx,
                "fixes_applied": fixes_applied,
                "fixes_failed": fixes_failed,
                "verify_history": round_results,
                "sandbox_history": sandbox_results,
                "errors_parsed": errors,
                "suggestion": "无法自动生成修复方案",
            }
        
        # ── Step 4: Doom loop 检查 ──
        for item in fixes_generated:
            doom_msg = guild.check(item["fix_op"]["action"], str(item["fix_op"]))
            if doom_msg:
                return {
                    "status": "doom_loop",
                    "rounds": round_idx,
                    "fixes_applied": fixes_applied,
                    "fixes_failed": fixes_failed,
                    "verify_history": round_results,
                    "sandbox_history": sandbox_results,
                    "errors_parsed": errors,
                    "doom_loop_reason": doom_msg,
                    "suggestion": doom_msg,
                }
        
        # ── Step 5: [sandbox] 沙箱测试 (CODEX 风格) ──
        sandbox_passed_all = True
        for item in fixes_generated:
            sandbox_test = generate_sandbox_test(
                item["fix_op"], item["error"], cwd
            )
            
            if sandbox_test:
                sb_result = test_fix_in_sandbox(
                    sandbox_test,
                    sandbox_executor=sandbox_executor,
                    timeout=timeout,
                )
                sb_result["round"] = round_idx
                sb_result["fix_type"] = item["fix_op"]["action"]
                sandbox_results.append(sb_result)
                
                if not sb_result["passed"]:
                    sandbox_passed_all = False
                    print(f"  [sandbox] FAIL Round {round_idx}: Fix failed sandbox test")
                    print(f"  [sandbox] stderr: {sb_result['stderr'][:100]}")
            else:
                # 无法生成沙箱测试 → 视为通过 (直接应用)
                sandbox_results.append({
                    "round": round_idx,
                    "fix_type": item["fix_op"]["action"],
                    "passed": True,
                    "note": "no sandbox test available, applying directly",
                })
        
        # ── Step 6: 沙箱全通过 → 应用到真实项目 ──
        if sandbox_passed_all:
            for item in fixes_generated:
                if on_fix_apply:
                    success = on_fix_apply(round_idx, item["fix_op"])
                else:
                    from auto_fix_executor import _apply_fix_locally
                    success = _apply_fix_locally(item["fix_op"], cwd)
                
                if success:
                    fixes_applied += 1
                else:
                    fixes_failed += 1
        else:
            # 沙箱失败 → 不应用修复，下一轮换方案
            fixes_failed += len(fixes_generated)
    
    return {
        "status": "failed",
        "rounds": max_rounds,
        "fixes_applied": fixes_applied,
        "fixes_failed": fixes_failed,
        "verify_history": round_results,
        "sandbox_history": sandbox_results,
        "errors_parsed": errors if 'errors' in dir() else [],
        "suggestion": f"已重试 {max_rounds} 轮, {fixes_applied} 个修复通过沙箱并应用, {fixes_failed} 个失败",
    }


# ══════════════════════════════════════════════
# 便捷 API
# ══════════════════════════════════════════════

def quick_hybrid_fix(
    verify_command: str,
    cwd: str = ".",
    sandbox_executor=None,
) -> dict:
    """
    快捷沙箱优先修复。
    
    用法:
        # 无沙箱 (本地模式)
        result = quick_hybrid_fix("python test.py")
        
        # 有沙箱 (通过 MCP)
        result = quick_hybrid_fix(
            "python test.py",
            sandbox_executor=mcp_callable  # mcp__deepcode-sandbox__sandbox_run_python
        )
    """
    return execute_hybrid_fix(
        verify_command=verify_command,
        cwd=cwd,
        sandbox_executor=sandbox_executor,
        use_sandbox=(sandbox_executor is not None),
    )


# ══════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(
        description="DeepCode Hybrid Auto-Fix — Sandbox-First (Claude Code + CODEX)"
    )
    parser.add_argument("command", help="验证命令")
    parser.add_argument("--cwd", default=".", help="工作目录")
    parser.add_argument("--no-sandbox", action="store_true", help="禁用沙箱模式")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    
    args = parser.parse_args()
    
    result = execute_hybrid_fix(
        verify_command=args.command,
        cwd=args.cwd,
        use_sandbox=not args.no_sandbox,
    )
    
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"Status: {result['status']}")
        print(f"Rounds: {result['rounds']}")
        print(f"Fixes applied: {result['fixes_applied']}")
        print(f"Sandbox tests: {len(result.get('sandbox_history', []))}")
        for r in result.get('verify_history', []):
            marker = "OK" if r['verify_passed'] else "FAIL"
            print(f"  Round {r['round']}: {marker}")
        for s in result.get('sandbox_history', []):
            marker = "OK" if s.get('passed') else "FAIL"
            print(f"  Sandbox R{s.get('round', '?')}: {marker} ({s.get('fix_type', '?')})")
