#!/usr/bin/env python3
"""
DeepCode v5.0 Hook Scripts — 自动点火引擎
════════════════════════════════════════════
参照 Claude Code hook 事件模型设计:

事件流:
  PostToolUse(Edit/Write) → auto_verify → 失败 → auto_fix_execute → 循环

用法 (注册到 deepcode-hooks):
  hook_register(
    name="auto-verify-on-edit",
    event="PostToolUse",
    handler=".deepcode/skills/deepcode-workflow/hooks/auto_verify.py",
    type="python"
  )
"""

import json
import sys
import os
from pathlib import Path

# 路径设置
SKILL_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL_ROOT))


def on_post_tool_use(ctx: dict) -> dict:
    """
    PostToolUse Hook — Edit/Write 后自动触发验证。
    
    当 LLM 执行 Edit 或 Write 工具后,
    自动运行适当的验证命令检查修改是否正确。
    
    返回:
        {
            "should_continue": True,
            "system_message": "...",  # 注入给 LLM 的消息
        }
    """
    tool_name = ctx.get("tool_name", "")
    tool_result = ctx.get("result", {})
    
    # 只对 Edit/Write 操作触发
    if tool_name not in ("Edit", "Write", "edit", "write"):
        return {"should_continue": True}
    
    # 检查工具执行是否成功
    if not tool_result.get("ok", True):
        return {
            "should_continue": True,
            "system_message": f"[自动验证] 工具 {tool_name} 执行失败, 跳过自动验证。"
        }
    
    # 获取修改的文件
    file_path = _extract_file_path(ctx)
    if not file_path:
        return {"should_continue": True}
    
    # 根据文件类型推荐验证命令
    verify_cmd = _suggest_verify_for_file(file_path)
    
    if verify_cmd:
        return {
            "should_continue": True,
            "system_message": (
                f"[自动验证] 文件 {file_path} 已修改。"
                f"请运行: auto_fix_execute(verify_command=\"{verify_cmd}\")"
            ),
        }
    
    return {"should_continue": True}


def on_post_tool_use_failure(ctx: dict) -> dict:
    """
    PostToolUseFailure Hook — 工具执行失败时自动触发修复。
    
    当任何工具执行失败时:
    1. 解析错误
    2. 建议运行 auto_fix_execute
    
    Returns:
        {
            "should_continue": True,
            "system_message": "...",
            "escalate_after_3_failures": True,
        }
    """
    tool_name = ctx.get("tool_name", "unknown")
    error_msg = ctx.get("error", ctx.get("result", {}).get("error", ""))
    
    if not error_msg:
        return {"should_continue": True}
    
    # 生成修复建议
    from auto_fix_executor import parse_errors
    errors = parse_errors(str(error_msg))
    
    suggestions = []
    for e in errors[:3]:
        t = e.get("type", "")
        if t == "ModuleNotFoundError":
            suggestions.append(f"pip install {e['module']}")
        elif t == "SyntaxError":
            suggestions.append(f"修复 {e.get('file', '')}:{e.get('line', 0)} 语法错误")
        elif t == "FileNotFoundError":
            suggestions.append(f"创建文件: {e.get('path', '')}")
        elif t == "TestFailure":
            suggestions.append(f"运行 pytest -xvs {e.get('test', '')}")
    
    fix_hint = "; ".join(suggestions) if suggestions else "检查错误详情"
    
    return {
        "should_continue": True,
        "system_message": (
            f"[自动修复] 工具 {tool_name} 执行失败。\n"
            f"错误: {error_msg[:200]}\n"
            f"建议修复: {fix_hint}\n"
            f"请运行 auto_fix_execute 自动修复循环, 或人工修复后重新验证。"
        ),
        "escalate_after_3_failures": True,
    }


def _extract_file_path(ctx: dict) -> str:
    """从上下文提取修改的文件路径"""
    args = ctx.get("arguments", ctx.get("args", {}))
    
    # Edit tool: 有 file_path
    file_path = args.get("file_path", "")
    if file_path:
        return file_path
    
    # Write tool: 有 file_path
    file_path = args.get("path", args.get("file_path", ""))
    if file_path:
        return file_path
    
    return ""


def _suggest_verify_for_file(file_path: str) -> str:
    """根据文件类型推荐验证命令"""
    p = Path(file_path)
    ext = p.suffix.lower()
    
    if ext == ".py":
        # Python 文件: 语法检查
        return f"python -m py_compile {file_path}"
    
    elif ext in (".ts", ".js"):
        # TypeScript/JS: 编译检查
        return f"npx tsc --noEmit {file_path}" if ext == ".ts" else f"node --check {file_path}"
    
    elif ext in (".ets",):
        # ArkTS (HarmonyOS)
        return f"hvigorw assembleHap"
    
    elif ext in (".cpp", ".c", ".h"):
        return f"g++ -fsyntax-only {file_path}"
    
    elif ext == ".test.py":
        return f"pytest {file_path}"
    
    return ""


# ══════════════════════════════════════════════
# CLI (用于 hook 系统调用)
# ══════════════════════════════════════════════

if __name__ == "__main__":
    input_data = sys.stdin.read()
    try:
        ctx = json.loads(input_data)
        event = ctx.get("event", ctx.get("hook_event", ""))
        
        if event in ("PostToolUse", "post_tool_use"):
            result = on_post_tool_use(ctx)
        elif event in ("PostToolUseFailure", "post_tool_use_failure"):
            result = on_post_tool_use_failure(ctx)
        else:
            result = {"should_continue": True}
        
        print(json.dumps(result, ensure_ascii=False))
    except json.JSONDecodeError:
        print(json.dumps({"should_continue": True}))
