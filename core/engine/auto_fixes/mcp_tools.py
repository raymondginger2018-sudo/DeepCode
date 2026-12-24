#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MCP 工具适配器 — AutoFixEngine 的 MCP 工具暴露层
═══════════════════════════════════════════════════════════
从 AutoFixLoop v1.0 (mcp_servers/auto_fix_loop.py) 迁移合并。

暴露工具:
  - verify        : 验证目标 (文件/命令)
  - auto_fix      : 分析错误日志并尝试修复 (规则 → LLM 真实 patch)
  - run_loop      : verify→fix→verify 完整循环 (≤3 次)
  - cascade_start : Plan→Execute→Verify 循环 (集成 CascadePlanner)
  - stats         : 引擎统计信息

用法:
  from core.engine.auto_fixes.mcp_tools import mcp_verify, mcp_auto_fix, mcp_run_loop
  result = await mcp_run_loop("main.py", "python_syntax")
"""

import asyncio
import json
import os
from typing import Callable, Dict, Optional

from core.engine.auto_fixes.engine import get_auto_fix_engine


async def mcp_verify(
    target: str, verifier: Optional[str] = None, project_root: str = "."
) -> Dict:
    """MCP 工具: verify — 验证目标"""
    engine = get_auto_fix_engine(project_root)
    result = await engine.verify(target, verifier)
    return {
        "passed": result.passed,
        "errors": result.errors,
        "suggestions": result.suggestions,
        "command": result.command,
        "duration_ms": result.duration_ms,
        "verifier": verifier or "auto",
    }


async def mcp_auto_fix(
    error_log: str, file_path: str = "", project_root: str = "."
) -> Dict:
    """MCP 工具: auto_fix — 分析错误日志并尝试修复"""
    engine = get_auto_fix_engine(project_root)
    errors = [line.strip() for line in error_log.split("\n") if line.strip()]
    context = {"file": file_path} if file_path else {}
    result = await engine.auto_fix(errors, context)
    return {
        "success": result.success,
        "fix_applied": result.fix_applied,
        "error_analyzed": result.error_analyzed,
        "llm": {
            "applied": result.llm.applied if result.llm else [],
            "failed": result.llm.failed if result.llm else [],
            "model": result.llm.model if result.llm else "",
        }
        if result.llm
        else None,
    }


async def mcp_run_loop(
    target: str, verifier: Optional[str] = None, project_root: str = "."
) -> Dict:
    """MCP 工具: run_loop — verify→fix→verify 完整循环"""
    engine = get_auto_fix_engine(project_root)
    return await engine.run_loop(
        target=target,
        verifier=verifier,
        context={"file": target} if os.path.isfile(target) else {},
    )


async def mcp_cascade_execute(
    goal: str,
    steps_json: str = "",
    tool_executor: Optional[Callable] = None,
    project_root: str = ".",
) -> Dict:
    """
    MCP 工具: cascade_start — Plan→Execute→Verify 完整循环

    集成 CascadePlanner + AutoFixEngine:
      1. 创建计划
      2. 逐步执行
      3. 每步验证
      4. 失败步骤触发修复循环 (规则 + LLM 真实 patch)
    """
    from core.engine.auto_fixes.cascade_planner import CascadePlanner

    planner = CascadePlanner()
    engine = get_auto_fix_engine(project_root)

    # 解析预定义步骤
    predefined = None
    if steps_json:
        try:
            predefined = json.loads(steps_json)
        except json.JSONDecodeError:
            pass

    plan = planner.create_plan(goal, predefined)

    if not plan.steps:
        return {"error": "无法生成执行计划", "goal": goal}

    # 增强执行器: 每个步骤失败时触发修复循环
    steps_log = []

    async def enhanced_executor(tool_name, params):
        result = None
        if tool_executor:
            result = await tool_executor(tool_name, params)

        # 步骤完成后验证
        file_path = (
            params.get("filepath") or params.get("path") or params.get("file") or ""
        )
        if file_path and os.path.isfile(file_path):
            vr = await engine.verify(file_path)
            if not vr.passed:
                # 触发修复循环 (规则 → LLM 真实 patch)
                fix_result = await engine.run_loop(
                    file_path, context={"file": file_path}
                )
                steps_log.append(
                    {
                        "tool": tool_name,
                        "params": params,
                        "verify": {
                            "passed": vr.passed,
                            "errors": vr.errors,
                            "suggestions": vr.suggestions,
                        },
                        "fix": fix_result,
                    }
                )
                return result

        steps_log.append(
            {
                "tool": tool_name,
                "params": params,
                "result": str(result)[:500] if result else "",
            }
        )
        return result

    completed_plan = await planner.execute(plan, enhanced_executor)

    return {
        "plan_id": plan.id,
        "goal": goal,
        "status": completed_plan.status,
        "progress": completed_plan.progress,
        "steps_log": steps_log,
        "stats": planner.get_stats(),
        "fix_loop_stats": engine.stats(),
    }


def mcp_stats(project_root: str = ".") -> Dict:
    """MCP 工具: stats — 引擎统计信息"""
    engine = get_auto_fix_engine(project_root)
    return engine.stats()


# ── CLI ────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    async def main():
        engine = get_auto_fix_engine(".")

        if len(sys.argv) < 2:
            print("用法: python mcp_tools.py <command> [args]")
            print("  verify <file> [verifier]   — 验证文件")
            print("  fix <error_log> [file]     — 分析错误 (规则+LLM)")
            print("  loop <file> [verifier]     — 完整修复循环")
            print("  cascade <goal> [steps]     — Plan→Execute→Verify")
            print("  stats                      — 统计信息")
            return

        cmd = sys.argv[1]

        if cmd == "verify":
            target = sys.argv[2] if len(sys.argv) > 2 else "."
            verifier = sys.argv[3] if len(sys.argv) > 3 else None
            result = await mcp_verify(target, verifier)
            print(json.dumps(result, indent=2, ensure_ascii=False))

        elif cmd == "fix":
            error_log = sys.argv[2] if len(sys.argv) > 2 else ""
            file_path = sys.argv[3] if len(sys.argv) > 3 else ""
            result = await mcp_auto_fix(error_log, file_path)
            print(json.dumps(result, indent=2, ensure_ascii=False))

        elif cmd == "loop":
            target = sys.argv[2] if len(sys.argv) > 2 else "."
            verifier = sys.argv[3] if len(sys.argv) > 3 else None
            result = await mcp_run_loop(target, verifier)
            print(json.dumps(result, indent=2, ensure_ascii=False))

        elif cmd == "cascade":
            goal = sys.argv[2] if len(sys.argv) > 2 else "analyze"
            steps = sys.argv[3] if len(sys.argv) > 3 else ""
            result = await mcp_cascade_execute(goal, steps)
            print(json.dumps(result, indent=2, ensure_ascii=False))

        elif cmd == "stats":
            print(json.dumps(mcp_stats(), indent=2, ensure_ascii=False))

    asyncio.run(main())
