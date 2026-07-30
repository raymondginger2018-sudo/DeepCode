#!/usr/bin/env python3
"""
Cascade Executor — Plan → Execute → Verify → Adapt 状态机
═══════════════════════════════════════════════════════
参照 Claude Code activateSession() 的迭代循环模式设计:

流程:
  1. Plan:     拆解任务为步骤 (decompose_task)
  2. Execute:  执行当前步骤 (LLM 生成代码/命令)
  3. Verify:   auto_fix_executor.quick_fix(验证命令)
  4. Adapt:    验证失败 → auto_fix 修复 → 重试
               验证通过 → 下一步
               3次失败 → 标记失败, 继续下一步

安全保护:
  - Doom Loop 检测
  - 步骤级超时
  - 整体超时
  - Checkpoint 保存/回滚

输出:
  {
    status: "success" | "partial" | "failed",
    steps: [{id, description, status, verify_result, fix_rounds, ...}],
    total_time_ms: int,
    plan_adaptations: int,
  }
"""

import json
import subprocess
import time
import textwrap
from datetime import datetime
from pathlib import Path
from typing import Optional

from auto_fix_executor import (
    execute_auto_fix,
    DoomLoopGuard,
    MAX_FIX_ROUNDS,
)

# ══════════════════════════════════════════════
# 常量
# ══════════════════════════════════════════════

MAX_CASCADE_STEPS = 10
MAX_TOTAL_TIME_S = 600  # 10 分钟总超时
STEP_TIMEOUT_S = 120    # 单步 2 分钟超时
MAX_ADAPTATIONS = 5     # 最多 5 次计划调整


# ══════════════════════════════════════════════
# 任务拆解 (对齐 workflow_server 的 decompose_task)
# ══════════════════════════════════════════════

def decompose_task(goal: str) -> list[dict]:
    """将复杂任务拆解为可验证步骤"""
    goal_lower = goal.lower()
    
    # 分析类任务
    if any(kw in goal_lower for kw in ["分析", "analyze", "评估", "assess"]):
        steps = [
            {"id": 1, "description": "采集基本信息 + 实时行情", "verify": "exit_code == 0"},
            {"id": 2, "description": "技术面分析 (缠论/K线/均线/指标)", "verify": "输出包含有效数据"},
            {"id": 3, "description": "基本面分析 (财务/杜邦/估值)", "verify": "输出包含有效数据"},
            {"id": 4, "description": "消息面分析 (新闻/公告/行业)", "verify": "输出包含有效数据"},
            {"id": 5, "description": "综合评分 + 结论 + 风险提示", "verify": "输出包含完整结论"},
        ]
    
    # 修复类任务
    elif any(kw in goal_lower for kw in ["修复", "fix", "修", "debug"]):
        steps = [
            {"id": 1, "description": "复现错误，收集完整错误日志", "verify": "错误可稳定复现"},
            {"id": 2, "description": "诊断根因 (grep/rg 定位源头)", "verify": "定位到具体代码位置"},
            {"id": 3, "description": "最小修复 (只改必需的部分)", "verify": "exit_code == 0"},
            {"id": 4, "description": "验证修复 (重新运行，确认通过)", "verify": "exit_code == 0 且原错误消失"},
        ]
    
    # 开发类任务
    elif any(kw in goal_lower for kw in ["开发", "写", "创建", "create", "build", "实现"]):
        steps = [
            {"id": 1, "description": "理解需求 + 设计接口", "verify": "设计文档清晰"},
            {"id": 2, "description": "实现核心逻辑", "verify": "exit_code == 0"},
            {"id": 3, "description": "验证 (编译/语法/单元测试)", "verify": "exit_code == 0"},
            {"id": 4, "description": "集成 + 端到端验证", "verify": "exit_code == 0"},
        ]
    
    # 数据类任务
    elif any(kw in goal_lower for kw in ["数据", "data", "更新", "update", "刷新", "prewarm"]):
        steps = [
            {"id": 1, "description": "检查数据源可用性", "verify": "API 连接正常"},
            {"id": 2, "description": "执行数据拉取/更新", "verify": "exit_code == 0"},
            {"id": 3, "description": "校验数据完整性 (日期/条数/抽查)", "verify": "数据校验通过"},
            {"id": 4, "description": "生成更新报告", "verify": "报告文件生成"},
        ]
    
    # 重构类任务
    elif any(kw in goal_lower for kw in ["重构", "refactor", "重写", "优化"]):
        steps = [
            {"id": 1, "description": "理解现有代码结构", "verify": "结构分析完成"},
            {"id": 2, "description": "设计新结构/接口", "verify": "接口设计通过"},
            {"id": 3, "description": "逐步迁移 (保持测试通过)", "verify": "exit_code == 0"},
            {"id": 4, "description": "清理死代码 + 最终验证", "verify": "exit_code == 0"},
        ]
    
    else:
        steps = [
            {"id": 1, "description": "理解需求，确认输入输出", "verify": "exit_code == 0"},
            {"id": 2, "description": "设计方案，列出改动点", "verify": "方案明确"},
            {"id": 3, "description": "逐步实施 (每步验证)", "verify": "exit_code == 0"},
            {"id": 4, "description": "端到端验证 + 清理", "verify": "exit_code == 0"},
        ]
    
    return steps


# ══════════════════════════════════════════════
# 计划执行代理
# ══════════════════════════════════════════════

class PlanExecutionAgent:
    """
    管理计划的状态和执行。
    每个步骤的状态: pending → in_progress → passed | failed | skipped
    """
    
    def __init__(self, steps: list[dict]):
        self.steps = steps
        self.current_idx = 0
        self.adaptation_count = 0
        self.doom_guard = DoomLoopGuard()
        self.start_time = time.monotonic()
        self.step_results: list[dict] = []
    
    @property
    def current_step(self) -> Optional[dict]:
        """当前正在执行的步骤"""
        if 0 <= self.current_idx < len(self.steps):
            return self.steps[self.current_idx]
        return None
    
    @property
    def is_done(self) -> bool:
        return self.current_idx >= len(self.steps)
    
    @property
    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.start_time) * 1000)
    
    def advance(self):
        self.current_idx += 1
    
    def adapt_plan(self, reason: str) -> bool:
        """调整计划: 重新排序或添加步骤"""
        if self.adaptation_count >= MAX_ADAPTATIONS:
            return False
        self.adaptation_count += 1
        
        # 简单策略: 如果当前步骤失败, 在前面插入诊断步骤
        if self.current_step:
            self.steps.insert(self.current_idx, {
                "id": f"fix-{self.adaptation_count}",
                "description": f"诊断并修复: {reason[:80]}",
                "verify": "exit_code == 0",
            })
        return True
    
    def record_step_result(self, result: dict):
        """记录步骤执行结果"""
        self.step_results.append(result)
    
    def check_doom(self, action_name: str, args_hash: str = "") -> Optional[str]:
        """检查 doom loop"""
        return self.doom_guard.check(action_name, args_hash)
    
    def is_time_exceeded(self) -> bool:
        return self.elapsed_ms > MAX_TOTAL_TIME_S * 1000


# ══════════════════════════════════════════════
# 步骤执行器
# ══════════════════════════════════════════════

def execute_step(
    step: dict,
    cwd: str,
    on_execute,  # callback(step: dict) -> dict {verify_command, files_modified}
) -> dict:
    """
    执行单个步骤并验证。
    
    Args:
        step: 步骤描述 {"id", "description", "verify"}
        cwd: 工作目录
        on_execute: 执行回调，LLM 在里面做实际的代码生成/命令执行。
                    返回 {"verify_command": "pytest ...", "files_modified": [...]}
    
    Returns:
        {
            "step_id": int,
            "status": "passed" | "failed" | "skipped",
            "verify_result": dict | None,
            "fix_rounds": int,
            "description": str,
        }
    """
    result = {
        "step_id": step["id"],
        "status": "pending",
        "verify_result": None,
        "fix_rounds": 0,
        "description": step["description"],
    }
    
    try:
        # ── 执行步骤 (LLM 生成代码/命令) ──
        exec_result = on_execute(step)
        verify_cmd = exec_result.get("verify_command", "")
        
        if not verify_cmd:
            # 没有验证命令, 标记为通过
            result["status"] = "passed"
            result["verify_result"] = {"passed": True, "note": "no verify command"}
            return result
        
        # ── 自动修复循环验证 ──
        fix_result = execute_auto_fix(
            verify_command=verify_cmd,
            cwd=cwd,
            max_rounds=MAX_FIX_ROUNDS,
        )
        
        result["fix_rounds"] = fix_result["rounds"]
        result["verify_result"] = {
            "passed": fix_result["status"] == "passed",
            "exit_code": -1 if fix_result["status"] != "passed" else 0,
            "auto_fix_status": fix_result["status"],
            "fixes_applied": fix_result["fixes_applied"],
        }
        
        if fix_result["status"] == "passed":
            result["status"] = "passed"
        elif fix_result["status"] == "doom_loop":
            result["status"] = "failed"
            result["error"] = fix_result.get("doom_loop_reason", "Doom loop detected")
        else:
            result["status"] = "failed"
            result["error"] = fix_result.get("suggestion", "Auto-fix exhausted")
    
    except Exception as e:
        result["status"] = "failed"
        result["error"] = str(e)
    
    return result


# ══════════════════════════════════════════════
# Cascade 主执行器
# ══════════════════════════════════════════════

def run_cascade(
    goal: str,
    cwd: str = ".",
    on_execute_step=None,  # callback(step: dict) -> dict
    steps: Optional[list[dict]] = None,
) -> dict:
    """
    执行 Plan → Execute → Verify → Adapt 闭环。
    
    参照 Claude Code activateSession() 的迭代模式:
    
    for step in plan:
        execute(step)
        auto_fix(verify_command)
        if failed:
            adapt_plan()
            retry
    
    Args:
        goal: 任务目标
        cwd: 工作目录
        on_execute_step: 步骤执行回调 (必须由 LLM 提供)
        steps: 可选，预定义步骤 (不提供则自动拆解)
    
    Returns:
        {
            "status": "success" | "partial" | "failed" | "timeout",
            "plan": {...},
            "steps": [...],
            "adaptations": int,
            "total_time_ms": int,
            "summary": str,
        }
    """
    # ── Phase 1: Plan ──
    if steps is None:
        steps = decompose_task(goal)
    
    agent = PlanExecutionAgent(steps)
    
    # ── Phase 2-4: Execute → Verify → Adapt 循环 ──
    while not agent.is_done:
        step = agent.current_step
        if step is None:
            break
        
        # 时间检查
        if agent.is_time_exceeded():
            return {
                "status": "timeout",
                "plan": {"goal": goal, "total_steps": len(steps)},
                "steps": agent.step_results,
                "adaptations": agent.adaptation_count,
                "total_time_ms": agent.elapsed_ms,
                "summary": f"执行超时 ({MAX_TOTAL_TIME_S}s), 已完成 {len(agent.step_results)}/{len(steps)} 步",
            }
        
        # Doom loop 检查
        doom_msg = agent.check_doom(
            f"execute_step_{step['id']}",
            step.get("description", "")[:80]
        )
        if doom_msg:
            # 标记当前步骤失败
            agent.record_step_result({
                "step_id": step["id"],
                "status": "failed",
                "error": doom_msg,
                "description": step["description"],
            })
            agent.advance()
            continue
        
        # ── 执行步骤 ──
        if on_execute_step:
            step_result = execute_step(step, cwd, on_execute_step)
        else:
            # 无回调时标记为跳过
            step_result = {
                "step_id": step["id"],
                "status": "skipped",
                "description": step["description"],
                "note": "no on_execute_step callback provided",
            }
        
        agent.record_step_result(step_result)
        
        # ── Adapt: 失败时调整计划 ──
        if step_result["status"] == "failed":
            reason = step_result.get("error", "步骤失败")
            adapted = agent.adapt_plan(reason)
            if adapted:
                continue  # 重试新插入的诊断步骤
        
        agent.advance()
    
    # ── Phase 5: 汇总 ──
    all_passed = all(
        r.get("status") == "passed" or r.get("status") == "skipped"
        for r in agent.step_results
    )
    any_failed = any(r.get("status") == "failed" for r in agent.step_results)
    
    if all_passed:
        status = "success"
    elif any_failed:
        status = "partial"
    else:
        status = "success"
    
    return {
        "status": status,
        "plan": {
            "goal": goal,
            "total_steps": len(steps),
            "completed": len(agent.step_results),
        },
        "steps": agent.step_results,
        "adaptations": agent.adaptation_count,
        "total_time_ms": agent.elapsed_ms,
        "summary": (
            f"完成 {len(agent.step_results)}/{len(steps)} 步, "
            f"{sum(1 for r in agent.step_results if r['status'] == 'passed')} 通过, "
            f"{sum(1 for r in agent.step_results if r['status'] == 'failed')} 失败, "
            f"计划调整 {agent.adaptation_count} 次"
        ),
    }


# ══════════════════════════════════════════════
# 便捷 API
# ══════════════════════════════════════════════

def quick_cascade(goal: str, cwd: str = ".") -> dict:
    """
    快速运行 Cascade (只拆解计划，不执行)。
    返回拆解后的步骤，供 LLM 在对话中逐步执行。
    """
    return {
        "goal": goal,
        "steps": decompose_task(goal),
        "instruction": (
            "用 UpdatePlan 呈现以上步骤。"
            "每次修改后运行 verify，失败时使用 auto_fix，"
            "最多 3 轮修复后仍未通过则标记失败并继续下一步。"
        ),
    }


# ══════════════════════════════════════════════
# CLI 入口 (用于独立测试)
# ══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description="DEEPCODE Cascade Executor")
    parser.add_argument("goal", help="任务目标")
    parser.add_argument("--cwd", default=".", help="工作目录")
    parser.add_argument("--plan-only", action="store_true", help="只输出计划不执行")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    
    args = parser.parse_args()
    
    if args.plan_only:
        result = quick_cascade(args.goal, args.cwd)
    else:
        result = run_cascade(goal=args.goal, cwd=args.cwd, on_execute_step=None)
    
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if "steps" in result:
            for step in result["steps"]:
                marker = "✅" if step.get("status") == "passed" else "❌"
                print(f"  {marker} {step['description']}")
        print(f"\nStatus: {result.get('status', 'plan_only')}")
