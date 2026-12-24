"""
auto_fixes — DeepCode 自修复管线 (合并版 v2.0)
═══════════════════════════════════════════════════════════
由 auto_fixes/pipeline.py (v1.0) 与 AutoFixLoop (mcp_servers/auto_fix_loop.py)
合并而来，新增 LLM Patch 真实修复闭环。

管线流程:
  Trigger → Scanner → Matcher → Fixer (规则+LLM) → Verifier → Reporter

模块:
  - pipeline        : 主管线 (5 阶段闭环)
  - engine          : AutoFixEngine 循环引擎 (verify→fix→verify ≤3次)
  - verifiers       : 多语言验证器 (py_compile/mypy/tsc/command)
  - error_patterns  : 错误模式库 (正则 → 建议/模板)
  - llm_fixer       : LLM Patch 生成器 (规则失败时真实修改文件)
  - cascade_planner : Plan→Execute→Verify 规划器
  - mcp_tools       : MCP 工具适配器

集成:
  - permission_gate: 安全边界
  - effort_router: 修复深度选择
  - Git: 自动 commit 修复
"""

from core.engine.auto_fixes.pipeline import AutoFixPipeline, run_pipeline
from core.engine.auto_fixes.engine import AutoFixEngine, get_auto_fix_engine

__version__ = "2.0.0"
__all__ = [
    "AutoFixPipeline",
    "run_pipeline",
    "AutoFixEngine",
    "get_auto_fix_engine",
]
