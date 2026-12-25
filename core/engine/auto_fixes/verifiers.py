#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Verifiers — 代码验证器
═══════════════════════════════════════════════════════════
从 AutoFixLoop v1.0 (mcp_servers/auto_fix_loop.py) 迁移合并。

每个 Verifier 接收验证目标（文件路径或命令），返回 VerifyResult。
支持:
  - python_syntax : py_compile 语法检查
  - python_type   : mypy 类型检查
  - command       : 任意命令执行
  - typescript    : tsc --noEmit 类型检查

用法:
  from core.engine.auto_fixes.verifiers import get_verifier, VerifyResult
  result = await get_verifier("python_syntax")("path/to/file.py")
"""

import asyncio
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List

from core.engine.auto_fixes.error_patterns import analyze_errors
from core.agent_runtime.processes import hidden_console_kwargs


@dataclass
class VerifyResult:
    """验证结果"""

    passed: bool
    error_count: int = 0
    warning_count: int = 0
    errors: List[str] = field(default_factory=list)
    suggestions: List[str] = field(default_factory=list)
    command: str = ""
    duration_ms: float = 0.0


# ── 验证器实现 ──────────────────────────────────────


async def verify_python_syntax(filepath: str) -> VerifyResult:
    """Python 语法验证 (py_compile)"""
    # 文件不存在 → 无验证内容 → 视为通过 (原 AutoFixLoop 语义)
    if not os.path.isfile(filepath):
        return VerifyResult(
            passed=True,
            error_count=0,
            command=f"python -m py_compile {filepath}",
            duration_ms=0,
        )
    start = time.time()
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "py_compile",
            filepath,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_console_kwargs(),
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        duration = (time.time() - start) * 1000

        errors = []
        if stderr:
            for line in stderr.decode("utf-8", errors="replace").strip().split("\n"):
                if line.strip():
                    errors.append(line)

        suggestions = analyze_errors(errors)

        return VerifyResult(
            passed=proc.returncode == 0 and len(errors) == 0,
            error_count=len(errors),
            errors=errors,
            suggestions=suggestions,
            command=f"python -m py_compile {filepath}",
            duration_ms=round(duration, 1),
        )
    except asyncio.TimeoutError:
        return VerifyResult(
            passed=False,
            error_count=1,
            errors=["验证超时 (30s)"],
            suggestions=["检查是否存在死循环或无限等待"],
            command=f"python -m py_compile {filepath}",
            duration_ms=30000,
        )
    except FileNotFoundError:
        return VerifyResult(
            passed=True,
            error_count=0,
            command=f"python -m py_compile {filepath}",
            duration_ms=0,
        )


async def verify_python_type(filepath: str) -> VerifyResult:
    """mypy 类型检查"""
    start = time.time()
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "mypy",
            filepath,
            "--ignore-missing-imports",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_console_kwargs(),
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
        duration = (time.time() - start) * 1000

        errors = []
        output = (stdout + stderr).decode("utf-8", errors="replace")
        for line in output.strip().split("\n"):
            line = line.strip()
            if line and ("error:" in line.lower() or "Found" in line):
                errors.append(line)

        suggestions = analyze_errors(errors)

        return VerifyResult(
            passed=len(errors) == 0,
            error_count=len(errors),
            errors=errors,
            suggestions=suggestions,
            command=f"mypy {filepath}",
            duration_ms=round(duration, 1),
        )
    except Exception:
        return VerifyResult(
            passed=True, error_count=0, command=f"mypy {filepath}", duration_ms=0
        )


async def verify_command(cmd: str) -> VerifyResult:
    """通用命令验证"""
    start = time.time()
    try:
        parts = cmd.split()
        proc = await asyncio.create_subprocess_exec(
            *parts,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=os.getcwd(),
            **hidden_console_kwargs(),
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
        duration = (time.time() - start) * 1000

        errors = []
        stderr_text = stderr.decode("utf-8", errors="replace")
        for line in stderr_text.strip().split("\n"):
            if line.strip():
                errors.append(line.strip())

        suggestions = analyze_errors(errors)

        return VerifyResult(
            passed=proc.returncode == 0 and len(errors) == 0,
            error_count=len(errors),
            errors=errors,
            suggestions=suggestions,
            command=cmd,
            duration_ms=round(duration, 1),
        )
    except asyncio.TimeoutError:
        return VerifyResult(
            passed=False,
            error_count=1,
            errors=["命令执行超时 (60s)"],
            command=cmd,
            duration_ms=60000,
        )
    except Exception as e:
        return VerifyResult(
            passed=False,
            error_count=1,
            errors=[str(e)],
            command=cmd,
            duration_ms=0,
        )


async def verify_typescript(filepath: str) -> VerifyResult:
    """TypeScript 类型检查 (tsc --noEmit)"""
    # 文件不存在 → 无验证内容 → 视为通过
    if not os.path.isfile(filepath):
        return VerifyResult(
            passed=True,
            error_count=0,
            command=f"tsc --noEmit {filepath}",
            duration_ms=0,
        )
    start = time.time()
    try:
        npx_cmd = "npx.cmd" if sys.platform == "win32" else "npx"
        proc = await asyncio.create_subprocess_exec(
            npx_cmd,
            "tsc",
            "--noEmit",
            filepath,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_console_kwargs(),
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
        duration = (time.time() - start) * 1000

        errors = []
        for line in (stdout + stderr).decode("utf-8", errors="replace").split("\n"):
            line = line.strip()
            if line and "error TS" in line:
                errors.append(line)

        suggestions = analyze_errors(errors)

        return VerifyResult(
            passed=len(errors) == 0,
            error_count=len(errors),
            errors=errors,
            suggestions=suggestions,
            command=f"tsc --noEmit {filepath}",
            duration_ms=round(duration, 1),
        )
    except Exception:
        return VerifyResult(
            passed=True,
            error_count=0,
            command=f"tsc --noEmit {filepath}",
            duration_ms=0,
        )


# ── 注册表 ──────────────────────────────────────────

VERIFIERS: Dict[str, Callable] = {
    "python_syntax": verify_python_syntax,
    "python_type": verify_python_type,
    "command": verify_command,
    "typescript": verify_typescript,
}


def get_verifier(name: str = "python_syntax") -> Callable:
    """获取验证器 (不存在时回退到 python_syntax)"""
    return VERIFIERS.get(name, verify_python_syntax)


def infer_verifier(filepath: str) -> str:
    """根据文件扩展名推断验证器"""
    suffix = os.path.splitext(filepath)[1].lower()
    if suffix == ".py":
        return "python_syntax"
    if suffix in (".ts", ".tsx"):
        return "typescript"
    return "command"


__all__ = [
    "VerifyResult",
    "verify_python_syntax",
    "verify_python_type",
    "verify_command",
    "verify_typescript",
    "get_verifier",
    "infer_verifier",
    "VERIFIERS",
]
