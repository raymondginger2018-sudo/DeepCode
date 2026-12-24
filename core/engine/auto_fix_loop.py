#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoFixLoop v1.0 → v2.0 兼容层 (已合并)
═══════════════════════════════════════════════════════════
本文件已合并至 `C:/DEEPCODE/auto_fixes/` 包，此处保留为向后兼容的
薄转发层，保持旧接口不变:

  - AutoFixLoop        → auto_fixes.engine.AutoFixEngine
  - get_auto_fix_loop  → auto_fixes.engine.get_auto_fix_engine
  - mcp_verify         → auto_fixes.mcp_tools.mcp_verify
  - mcp_auto_fix       → auto_fixes.mcp_tools.mcp_auto_fix
  - mcp_run_loop       → auto_fixes.mcp_tools.mcp_run_loop
  - mcp_cascade_execute→ auto_fixes.mcp_tools.mcp_cascade_execute

新实现能力 (相对 v1.0):
  - 多语言验证器 (python_syntax/python_type/command/typescript)
  - 修复器链: 规则修复 → LLM Patch 真实修复闭环 (生成 patch 并写入文件)
  - permission_gate 安全门控集成
  - 修复循环 ≤3 次 (verify→fix→verify)

推荐新入口:
  from core.engine.auto_fixes.engine import AutoFixEngine, get_auto_fix_engine
"""

import sys

from core.engine.auto_fixes.engine import AutoFixEngine as AutoFixLoop  # noqa: E402
from core.engine.auto_fixes.engine import get_auto_fix_engine as get_auto_fix_loop  # noqa: E402
from core.engine.auto_fixes.engine import FixResult, LoopStats  # noqa: E402
from core.engine.auto_fixes.mcp_tools import (  # noqa: E402
    mcp_verify,
    mcp_auto_fix,
    mcp_run_loop,
    mcp_cascade_execute,
)

__version__ = "2.0.0"
__all__ = [
    "AutoFixLoop",
    "get_auto_fix_loop",
    "FixResult",
    "LoopStats",
    "mcp_verify",
    "mcp_auto_fix",
    "mcp_run_loop",
    "mcp_cascade_execute",
]


# ── CLI (兼容旧用法) ────────────────────────────────────

if __name__ == "__main__":
    import asyncio
    import json

    async def main():
        loop = get_auto_fix_loop()

        if len(sys.argv) < 2:
            print("用法: python auto_fix_loop.py <command> [args]")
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
            print(json.dumps(loop.stats(), indent=2, ensure_ascii=False))

    asyncio.run(main())
