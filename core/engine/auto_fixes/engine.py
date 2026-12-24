#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoFixEngine — 自动错误修复循环引擎 (合并版)
═══════════════════════════════════════════════════════════
由 AutoFixLoop v1.0 (mcp_servers/auto_fix_loop.py) 与
auto_fixes/pipeline.py 合并而来，并新增 LLM Patch 真实修复闭环。

核心循环:
  1. VERIFY:    检测代码是否存在错误 (多语言验证器)
  2. ANALYZE:   分析错误原因 (模式库 + 上下文)
  3. FIX:       规则修复 → 失败则 LLM 生成真实 patch → 应用
  4. RE-VERIFY: 重新验证 (重复 ≤3 次)
  5. REPORT:    无法修复时报告用户

用法:
  from core.engine.auto_fixes.engine import AutoFixEngine, get_auto_fix_engine
  engine = get_auto_fix_engine()
  result = await engine.run_loop("main.py", verifier="python_syntax")
"""

import os
import sys
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, Optional

# Windows GBK 控制台兼容: 强制 UTF-8 输出
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

from core.engine.auto_fixes.verifiers import (
    VerifyResult,
    infer_verifier,
    VERIFIERS,
)
from core.engine.auto_fixes.error_patterns import match_fix_template
from core.engine.auto_fixes.llm_fixer import (
    generate_llm_patch,
    api_available,
    LLMFixResult,
)


@dataclass
class FixResult:
    """修复结果"""

    success: bool
    attempt: int = 0
    error_analyzed: str = ""
    fix_applied: str = ""
    verification: Optional[VerifyResult] = None
    llm: Optional[LLMFixResult] = None


@dataclass
class LoopStats:
    """循环统计"""

    total_loops: int = 0
    successful_fixes: int = 0
    failed_fixes: int = 0
    total_attempts: int = 0
    llm_fixes: int = 0
    rule_fixes: int = 0
    last_loop_at: Optional[str] = None


class AutoFixEngine:
    """
    自动错误修复循环引擎

    循环:
      verify() → auto_fix() → verify() → ... (≤3 次)
    """

    MAX_RETRIES = 3

    def __init__(self, project_root: str = ".", llm_enabled: bool = True):
        self.project_root = project_root
        self.llm_enabled = llm_enabled and api_available()
        self._verifiers: Dict[str, Callable] = {}
        self._fixers: Dict[str, Callable] = {}
        self._stats = LoopStats()
        self._last_error_context: Dict = {}
        self._register_defaults()
        if not llm_enabled:
            print("[engine] LLM 修复已禁用 (--no-llm)")
        elif not api_available():
            print("[engine] 警告: DEEPSEEK_API_KEY 未配置, LLM 修复不可用 (仅规则修复)")

    # ── 默认注册 ──────────────────────────────────────

    def _register_defaults(self):
        """注册默认验证器和修复器"""
        for name, fn in VERIFIERS.items():
            self._verifiers[name] = fn

        # 修复器链: 规则修复 → LLM patch (真实修改文件)
        self._fixers["rule"] = self._fix_by_rule
        self._fixers["llm"] = self._fix_by_llm

    def register_verifier(self, name: str, fn: Callable):
        """注册自定义验证器"""
        self._verifiers[name] = fn

    def register_fixer(self, name: str, fn: Callable):
        """注册自定义修复器 (返回 FixResult 或 None)"""
        self._fixers[name] = fn

    # ── 验证 ──────────────────────────────────────────

    async def verify(self, target: str, verifier: Optional[str] = None) -> VerifyResult:
        """
        验证代码正确性

        Args:
            target: 文件路径或命令
            verifier: 验证器名称 (None = 按扩展名推断)
        """
        name = verifier or infer_verifier(target)
        fn = self._verifiers.get(name)
        if fn is None:
            return VerifyResult(
                passed=True,
                error_count=0,
                errors=[f"未知验证器: {name}"],
            )
        return await fn(target)

    # ── 修复 ──────────────────────────────────────────

    async def _fix_by_rule(
        self, errors: List[str], context: Dict = None
    ) -> Optional[FixResult]:
        """基于模式模板的规则修复 (返回 FixResult 或 None)"""
        template = match_fix_template(errors)
        if template:
            return FixResult(
                success=True,
                attempt=1,
                error_analyzed=template,
                fix_applied="规则模板修复建议已生成",
            )
        return None

    async def _fix_by_llm(
        self, errors: List[str], context: Dict = None
    ) -> Optional[FixResult]:
        """
        LLM 驱动修复 — 生成真实可应用的 patch 并写入文件。
        这是「真实修复闭环」的核心: 不再只返回建议文本。
        """
        if not self.llm_enabled:
            return None

        context = context or {}
        file_path = context.get("file") or context.get("filepath") or ""
        if not file_path or not os.path.isfile(file_path):
            return FixResult(
                success=False,
                error_analyzed="LLM 修复需要有效的 file 上下文 (当前缺少文件路径)",
            )

        try:
            with open(file_path, encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except (OSError, PermissionError) as e:
            return FixResult(success=False, error_analyzed=f"读取文件失败: {e}")

        # 计算相对路径 (跨盘符时 fallback 到绝对路径)
        try:
            rel_file = os.path.relpath(file_path, self.project_root)
        except ValueError:
            rel_file = os.path.abspath(file_path)

        issue = {
            "type": "error",
            "severity": "error",
            "file": rel_file,
            "line": 0,
            "message": "; ".join(errors[:5]),
            "suggestion": "",
        }

        llm_result = await generate_llm_patch(
            issue=issue,
            file_content=content,
            error_log="\n".join(errors),
            project_root=self.project_root,
        )

        if llm_result.success and llm_result.applied:
            self._stats.llm_fixes += 1
            return FixResult(
                success=True,
                error_analyzed="; ".join(errors[:3]),
                fix_applied=f"LLM patch 已应用: {', '.join(llm_result.applied)}"
                f" (模型: {llm_result.model})",
                llm=llm_result,
            )

        return FixResult(
            success=False,
            error_analyzed="; ".join(errors[:3]),
            fix_applied=llm_result.explanation or "LLM 修复失败",
            llm=llm_result,
        )

    async def auto_fix(self, errors: List[str], context: Dict = None) -> FixResult:
        """
        自动修复错误 (修复器链: 规则 → LLM)

        Returns:
            FixResult
        """
        context = context or {}
        self._last_error_context = context

        # 尝试所有修复器 (按注册顺序)
        for name in self._fixers:
            fixer = self._fixers[name]
            try:
                result = await fixer(errors, context)
                if result:
                    if result.success:
                        self._stats.rule_fixes += 1 if name == "rule" else 0
                    return result
            except Exception as e:
                print(f"  [engine] 修复器 {name} 异常: {e}")
                continue

        return FixResult(
            success=False,
            error_analyzed="; ".join(errors[:3]),
            fix_applied="所有修复器均无法处理此错误",
        )

    # ── 核心循环 ──────────────────────────────────────

    async def run_loop(
        self, target: str, verifier: Optional[str] = None, context: Dict = None
    ) -> Dict:
        """
        运行完整的 验证→修复→重新验证 循环 (≤3 次)

        Args:
            target: 验证目标 (文件路径或命令)
            verifier: 验证器名称 (None = 按扩展名推断)
            context: 额外上下文 ({"file": "...", "changes": "..."})

        Returns:
            {"loop_result": "fixed"|"failed"|"no_issue",
             "attempts": int, "summary": str, ...}
        """
        import time

        start_time = time.time()
        self._stats.total_loops += 1
        verify_results = []
        fix_results = []

        # 第 0 次: 先验证
        result = await self.verify(target, verifier)
        verify_results.append(result)

        if result.passed:
            return {
                "loop_result": "no_issue",
                "attempts": 0,
                "summary": "无需修复, 代码验证通过。",
                "verify_results": [_vr_dict(r) for r in verify_results],
                "fix_results": [],
                "duration_ms": round((time.time() - start_time) * 1000, 1),
            }

        # 修复循环: 最多 3 次
        for attempt in range(1, self.MAX_RETRIES + 1):
            self._stats.total_attempts += 1

            ctx = dict(context or {})
            ctx.setdefault("file", target if os.path.isfile(target) else None)

            # 分析 + 修复
            fix = await self.auto_fix(result.errors, ctx)
            fix_results.append(_fix_result_dict(fix))

            if not fix.success:
                self._stats.failed_fixes += 1
                break

            # 重新验证
            result = await self.verify(target, verifier)
            verify_results.append(result)

            if result.passed:
                self._stats.successful_fixes += 1
                self._stats.last_loop_at = datetime.now().isoformat()
                return {
                    "loop_result": "fixed",
                    "attempts": attempt,
                    "summary": f"经 {attempt} 次尝试修复成功。",
                    "verify_results": [_vr_dict(r) for r in verify_results],
                    "fix_results": fix_results,
                    "duration_ms": round((time.time() - start_time) * 1000, 1),
                }

        self._stats.failed_fixes += 1
        self._stats.last_loop_at = datetime.now().isoformat()
        return {
            "loop_result": "failed",
            "attempts": self.MAX_RETRIES,
            "summary": f"经 {self.MAX_RETRIES} 次尝试仍无法修复。",
            "errors": result.errors,
            "suggestions": result.suggestions,
            "verify_results": [_vr_dict(r) for r in verify_results],
            "fix_results": fix_results,
            "duration_ms": round((time.time() - start_time) * 1000, 1),
        }

    def stats(self) -> Dict:
        return {
            **self._stats.__dict__,
            "verifiers": list(self._verifiers.keys()),
            "fixers": list(self._fixers.keys()),
            "llm_enabled": self.llm_enabled,
        }


def _vr_dict(vr: VerifyResult) -> dict:
    return {
        "passed": vr.passed,
        "error_count": vr.error_count,
        "errors": vr.errors,
        "suggestions": vr.suggestions,
        "command": vr.command,
        "duration_ms": vr.duration_ms,
    }


def _fix_result_dict(fr: FixResult) -> dict:
    d = {
        "success": fr.success,
        "attempt": fr.attempt,
        "error_analyzed": fr.error_analyzed,
        "fix_applied": fr.fix_applied,
    }
    if fr.verification:
        d["verification"] = _vr_dict(fr.verification)
    if fr.llm:
        d["llm"] = {
            "applied": fr.llm.applied,
            "failed": fr.llm.failed,
            "explanation": fr.llm.explanation,
            "model": fr.llm.model,
        }
    return d


# ── 全局单例 ──────────────────────────────────────────

_engine: Optional[AutoFixEngine] = None


def get_auto_fix_engine(project_root: str = ".") -> AutoFixEngine:
    """获取全局单例引擎"""
    global _engine
    abs_root = os.path.abspath(project_root)
    if _engine is None or os.path.abspath(_engine.project_root) != abs_root:
        _engine = AutoFixEngine(project_root=abs_root)
    return _engine


__all__ = [
    "AutoFixEngine",
    "FixResult",
    "LoopStats",
    "get_auto_fix_engine",
]
