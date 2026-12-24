try:
    from .workflow_server_part import tool_analyze_context, _count_files, _classify_entry, _parse_deps, _generate_context_suggestions, tool_implement_code, _parse_spec, _generate_impl_plan, _generate_code_skeleton, _python_skeletons, _typescript_skeletons, _arkts_skeletons, _cpp_skeletons, _generate_test_plan, _suggest_impl_verify, tool_auto_fix_execute_v5, _instruction_for_error, _format_fix_summary, tool_cascade_execute_v5, _suggest_step_verify, tool_auto_fix_hybrid_v51, make_result, make_error, _get_schema, handle_request, _auto_compact_check, _compress_output
except ImportError:
    from workflow_server_part import tool_analyze_context, _count_files, _classify_entry, _parse_deps, _generate_context_suggestions, tool_implement_code, _parse_spec, _generate_impl_plan, _generate_code_skeleton, _python_skeletons, _typescript_skeletons, _arkts_skeletons, _cpp_skeletons, _generate_test_plan, _suggest_impl_verify, tool_auto_fix_execute_v5, _instruction_for_error, _format_fix_summary, tool_cascade_execute_v5, _suggest_step_verify, tool_auto_fix_hybrid_v51, make_result, make_error, _get_schema, handle_request, _auto_compact_check, _compress_output  # type: ignore

#!/usr/bin/env python3
"""
deepcode-workflow MCP Server v5.0 — SKILL 驱动 + MCP 原子执行 + 闭环引擎
=========================================================
v5.0：auto_fix_execute 执行型修复闭环 + cascade_execute 状态机
      (参照 Claude Code activateSession() 设计)
v4.1：analyze_context 超时修复(rg替代逐文件读取) + 用量计数器 + deep模式降载
v4：移除 ruflo_pipeline（编排逻辑已移入 SKILL.md），保留 10 个原子工具。

  Verify      → verify + auto_fix + auto_fix_execute  (验证→修复→闭环)
  Memory      → save_memory + recall_memory            (经验沉淀/检索)
  Plan        → decompose_task + cascade_execute       (任务拆解+闭环)
  Gate        → quality_gate                           (质量判定)
  Review      → review_code + simplify_code            (代码审查)
  Context     → analyze_context + implement_code       (上下文分析+代码生成)
  Stats       → usage_stats                            (用量追踪)
"""

import json
import sys
import os
import re
import subprocess
import time
from pathlib import Path
from datetime import datetime
from typing import Optional

# 添加当前目录到路径，以便导入 auto_fix_executor 和 cascade_executor
SKILL_ROOT = Path(__file__).resolve().parent
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

# ══════════════════════════════════════════════
# 路径常量
# ══════════════════════════════════════════════

SKILL_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = SKILL_ROOT.parent.parent.parent  # F:\DEEPCODE
# 实际工作目录（量化交易系统）
WORK_DIR = PROJECT_ROOT / "DeepCode (CLONE)"
# CLAUDE.md 位置
CLAUDE_MD = WORK_DIR / "CLAUDE.md"
if not CLAUDE_MD.exists():
    CLAUDE_MD = PROJECT_ROOT / "CLAUDE.md"  # 回退

# ══════════════════════════════════════════════
# v4.1: 用量计数器 — 追踪每个工具调用次数
# ══════════════════════════════════════════════

USAGE_DB = SKILL_ROOT / "data" / "usage.json"

def _load_usage() -> dict:
    if USAGE_DB.exists():
        try:
            return json.loads(USAGE_DB.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"_started": datetime.now().isoformat(), "tools": {}, "total_calls": 0}

def _increment_usage(tool_name: str):
    data = _load_usage()
    data["total_calls"] = data.get("total_calls", 0) + 1
    if tool_name not in data["tools"]:
        data["tools"][tool_name] = 0
    data["tools"][tool_name] += 1
    data["_updated"] = datetime.now().isoformat()
    USAGE_DB.parent.mkdir(exist_ok=True)
    USAGE_DB.write_text(json.dumps(data, ensure_ascii=False, indent=2))

def tool_usage_stats(args: dict) -> dict:
    """返回工具调用统计"""
    data = _load_usage()
    return {
        "server": "deepcode-workflow",
        "version": "4.1.0",
        "started": data.get("_started", "unknown"),
        "total_calls": data.get("total_calls", 0),
        "by_tool": data.get("tools", {}),
        "note": "用量追踪 v4.1 — 每次工具调用自动计数"
    }# ══════════════════════════════════════════════
# 工具 1: verify — RUFLO Verify 步骤
# ══════════════════════════════════════════════

def tool_verify(args: dict) -> dict:
    """
    运行验证命令并返回结构化结果。
    支持: pytest, python -c, python script.py, 任意 shell 命令

    Returns:
        {passed, exit_code, stdout_tail, stderr_tail, errors_parsed, suggestion}
    """
    command = args.get("command", "")
    cwd = args.get("cwd", str(WORK_DIR))
    timeout = args.get("timeout", 30)

    if not command.strip():
        return {"error": "请提供验证命令"}

    try:
        result = subprocess.run(
            command, shell=True, capture_output=True, text=True,
            cwd=cwd, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "exit_code": -1,
            "error": f"命令超时 ({timeout}s)",
            "suggestion": "增加 timeout 参数或优化命令"
        }
    except Exception as e:
        return {
            "passed": False,
            "exit_code": -1,
            "error": str(e),
            "suggestion": "检查命令语法和路径是否正确"
        }

    stderr = result.stderr[-500:] if result.stderr else ""
    stdout = result.stdout[-500:] if result.stdout else ""
    passed = result.returncode == 0

    # 解析错误类型
    errors_parsed = _parse_errors(stderr or stdout)

    # 生成建议
    suggestion = ""
    if not passed:
        suggestion = _suggest_fix(errors_parsed)

    return {
        "passed": passed,
        "exit_code": result.returncode,
        "stdout_tail": stdout[-300:] if stdout else "(empty)",
        "stderr_tail": stderr[-300:] if stderr else "(empty)",
        "errors_parsed": errors_parsed,
        "suggestion": suggestion,
    }


def _parse_errors(text: str) -> list[dict]:
    """解析错误输出，提取结构化错误信息"""
    errors = []

    # ModuleNotFoundError
    for m in re.finditer(r"ModuleNotFoundError: No module named '(\S+)'", text):
        errors.append({"type": "ModuleNotFoundError", "module": m.group(1),
                       "fix_type": "install_or_create"})

    # ImportError
    for m in re.finditer(r"ImportError: cannot import name '(\S+)' from '(\S+)'", text):
        errors.append({"type": "ImportError", "name": m.group(1),
                       "module": m.group(2), "fix_type": "check_symbol"})

    # sqlite3.OperationalError
    for m in re.finditer(r"sqlite3\.OperationalError: (.*)", text):
        errors.append({"type": "SqliteError", "message": m.group(1),
                       "fix_type": "check_db_schema"})

    # FileNotFoundError
    for m in re.finditer(r"FileNotFoundError: .*: '?([^']+)'?", text):
        errors.append({"type": "FileNotFoundError", "path": m.group(1),
                       "fix_type": "create_file_or_dir"})

    # AttributeError
    for m in re.finditer(r"AttributeError: (.*)", text):
        errors.append({"type": "AttributeError", "message": m.group(1),
                       "fix_type": "check_api"})

    # SyntaxError / IndentationError
    for m in re.finditer(r"(SyntaxError|IndentationError): (.*)", text):
        errors.append({"type": m.group(1), "message": m.group(2),
                       "fix_type": "fix_syntax"})

    # 通用 FAILED
    for m in re.finditer(r"FAILED (\S+)", text):
        errors.append({"type": "TestFailure", "test": m.group(1),
                       "fix_type": "debug_test"})

    # exit code
    for m in re.finditer(r"exit code (\d+)", text):
        if not any(e.get("type") == "ExitCode" for e in errors):
            errors.append({"type": "ExitCode", "code": int(m.group(1)),
                           "fix_type": "investigate"})

    return errors


def _suggest_fix(errors: list[dict]) -> str:
    """根据错误类型生成修复建议"""
    if not errors:
        return "未能自动诊断，请检查完整错误输出"

    suggestions = []
    for e in errors[:3]:
        t = e.get("type", "")
        if t == "ModuleNotFoundError":
            mod = e["module"]
            suggestions.append("ModuleNotFoundError: '" + mod + "' → pip install or create stub")
        elif t == "ImportError":
            suggestions.append(f"符号 '{e['name']}' 在 '{e['module']}' 中不存在 → 检查导出函数名是否正确，或函数是否已被删除/重命名")
        elif t == "SqliteError":
            msg = e.get("message", "")
            if "no such table" in msg:
                suggestions.append(f"DB 表缺失: {msg} → 运行对应的 init_db() 或 migration 脚本")
            elif "no such column" in msg:
                suggestions.append(f"DB 列缺失: {msg} → ALTER TABLE 添加列")
            else:
                suggestions.append(f"SQLite 错误: {msg}")
        elif t == "FileNotFoundError":
            suggestions.append(f"文件缺失: {e['path']} → 创建文件或检查路径层级是否正确 (parent vs parent.parent)")
        elif t == "AttributeError":
            suggestions.append(f"属性错误: {e['message']} → 检查对象类型和方法名")
        elif t == "TestFailure":
            suggestions.append(f"测试失败: {e['test']} → 运行 pytest -xvs {e['test']} 查看详情")
        elif t == "ExitCode":
            suggestions.append(f"进程退出码 {e['code']} → 检查 argparse/参数/环境变量")

    return "; ".join(suggestions) if suggestions else "人工审查错误输出"


# ══════════════════════════════════════════════
# 工具 2: auto_fix — RUFLO Auto-Fix 步骤
# ══════════════════════════════════════════════

def tool_auto_fix(args: dict) -> dict:
    """
    根据错误诊断结果，自动生成修复方案。
    用于 Pipeline 模式中的 Auto-Fix 步骤。

    注意: 此工具仅生成建议，不会自动修改代码。
          由 LLM 审核建议后执行实际修改。
    """
    error_log = args.get("error_log", "")
    file_path = args.get("file_path", "")
    attempt = args.get("attempt", 1)  # 第几次尝试 (最多3次)

    if attempt > 3:
        return {
            "can_fix": False,
            "reason": "已重试 3 次，放弃自动修复。建议人工介入。",
            "escalate": True
        }

    errors = _parse_errors(error_log)

    # 读取目标文件（如果提供）
    file_content = ""
    if file_path and os.path.exists(file_path):
        try:
            file_content = Path(file_path).read_text(encoding="utf-8")
        except Exception:
            pass

    fixes = []
    for e in errors:
        t = e.get("type", "")
        fix = _generate_fix(e, file_content, file_path)
        if fix:
            fixes.append(fix)

    return {
        "can_fix": len(fixes) > 0,
        "attempt": attempt,
        "errors_found": len(errors),
        "fixes": fixes,
        "suggestion": "审核以上修复方案后，逐个实施并重新运行 verify",
        "next_action": "apply_fixes" if fixes else "human_review"
    }


def _generate_fix(error: dict, file_content: str, file_path: str) -> Optional[dict]:
    """针对单个错误生成修复方案"""
    t = error.get("type", "")

    if t == "ModuleNotFoundError":
        mod = error["module"]
        return {
            "type": "create_stub",
            "target": mod,
            "action": f"创建 {mod.split('.')[-1]}.py stub 模块",
            "code": f"""# Stub for {mod}
# 最小可用实现
def __getattr__(name):
    raise ImportError(f"{{name}} not available in {mod}")

__all__ = []"""
        }

    if t == "ImportError":
        return {
            "type": "fix_import",
            "target": f"{error['module']}.{error['name']}",
            "action": f"检查 {error['module']} 中是否导出 '{error['name']}'",
            "strategy": "grep_locate" if not file_content else "inline_fix"
        }

    if t == "SqliteError":
        msg = error.get("message", "")
        if "no such table" in msg:
            table_name = re.search(r"no such table: (\S+)", msg)
            table = table_name.group(1) if table_name else msg
            return {
                "type": "create_table",
                "target": table,
                "action": f"创建缺失的 SQLite 表: {table}",
                "strategy": "find_schema_and_create"
            }
        if "no such column" in msg:
            return {
                "type": "add_column",
                "action": f"ALTER TABLE 添加缺失列: {msg}",
                "strategy": "alter_table"
            }

    if t == "FileNotFoundError":
        path = error.get("path", "")
        return {
            "type": "create_file",
            "target": path,
            "action": f"创建缺失文件或修正相对路径引用",
            "strategy": "check_parent_levels" if "parent" in path else "create_or_fix_path"
        }

    if t in ("SyntaxError", "IndentationError"):
        return {
            "type": "fix_syntax",
            "action": f"修复语法错误: {error.get('message', '')}",
            "strategy": "manual_edit"
        }

    return None


# ══════════════════════════════════════════════
# 工具 3: save_memory — RUFLO Memory 写入
# ══════════════════════════════════════════════

MEMORY_SECTIONS = {
    "bug": "## 🐛 Bug 教训",
    "best_practice": "## ✅ 最佳实践",
    "warning": "## ⚠️ 警告事项",
    "optimization": "## 🎯 优化心得",
    "data_discipline": "## 🔴 数据纪律",
    "rules": "## Rules",
}


def tool_save_memory(args: dict) -> dict:
    """
    将经验教训写入 CLAUDE.md 对应区域。
    对应 RUFLO Memory 模式。

    Args:
        category: bug / best_practice / warning / optimization / data_discipline / rules
        lesson:  一句话经验（简洁可执行）
    """
    category = args.get("category", "rules")
    lesson = args.get("lesson", "")

    if not lesson.strip():
        return {"error": "请提供要记录的经验教训"}

    if category not in MEMORY_SECTIONS:
        return {"error": f"未知分类 '{category}'，可选: {list(MEMORY_SECTIONS.keys())}"}

    section_header = MEMORY_SECTIONS[category]

    if not CLAUDE_MD.exists():
        return {"error": f"CLAUDE.md 未找到: {CLAUDE_MD}"}

    content = CLAUDE_MD.read_text(encoding="utf-8", errors="surrogateescape")
    lines = content.split("\n")

    # 找到目标 section
    section_idx = None
    for i, line in enumerate(lines):
        if line.strip() == section_header:
            section_idx = i
            break

    if section_idx is None:
        # Section 不存在 → 在文件末尾创建
        lines.append("")
        lines.append(section_header)
        section_idx = len(lines) - 1

    # 找到该 section 的结束位置（下一个 ## 或文件末尾）
    insert_pos = section_idx + 1
    for i in range(section_idx + 1, len(lines)):
        if lines[i].startswith("## ") or lines[i].startswith("<!-- "):
            insert_pos = i
            break
    else:
        insert_pos = len(lines)

    # 格式化经验条目
    prefix_map = {
        "bug": "- [经验] 遇到类似情况时: ",
        "best_practice": "- [最佳实践] ",
        "warning": "- [警告] ",
        "optimization": "- [优化] ",
        "data_discipline": "- ",
        "rules": "- ",
    }
    prefix = prefix_map.get(category, "- ")

    new_line = f"{prefix}{lesson}"
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")

    # 插入到 section 末尾
    lines.insert(insert_pos, f"{new_line}  <!-- {timestamp} -->")

    # 清理代理字符（防止 UnicodeEncodeError）
    cleaned = []
    for line in lines:
        if any('\ud800' <= c <= '\udfff' for c in line):
            line = line.encode('utf-8', errors='replace').decode('utf-8')
        cleaned.append(line)

    # 写回
    CLAUDE_MD.write_text("\n".join(cleaned), encoding="utf-8")

    return {
        "ok": True,
        "category": category,
        "lesson": lesson,
        "section": section_header,
        "file": str(CLAUDE_MD),
        "timestamp": timestamp,
        "message": f"已记录到 {section_header} 区"
    }


# ══════════════════════════════════════════════
# 工具 4: recall_memory — RUFLO Memory 检索
# ══════════════════════════════════════════════

def tool_recall_memory(args: dict) -> dict:
    """
    从 CLAUDE.md 检索相关经验教训。
    在开始新任务前调用，避免重复犯错。

    Args:
        keywords: 搜索关键词（空格分隔）
        category: 限定分类，不传则全搜索
    """
    keywords = args.get("keywords", "")
    category = args.get("category", "")

    if not CLAUDE_MD.exists():
        return {"error": "CLAUDE.md 未找到", "lessons": []}

    content = CLAUDE_MD.read_text(encoding="utf-8")
    lines = content.split("\n")

    # 找到目标 section
    target_section = None
    if category and category in MEMORY_SECTIONS:
        target_section = MEMORY_SECTIONS[category]

    # 收集经验条目
    lessons = []
    in_target = (target_section is None)  # 如果没指定分类，全部收集
    current_section = ""

    for line in lines:
        stripped = line.strip()

        # 跟踪当前 section
        if stripped.startswith("## "):
            current_section = stripped
            in_target = (target_section is None) or (stripped == target_section)
            continue

        if not in_target:
            continue

        # 匹配经验条目
        if stripped.startswith("- [经验]") or stripped.startswith("- [最佳实践]") \
           or stripped.startswith("- [警告]") or stripped.startswith("- [优化]") \
           or stripped.startswith("- ") and current_section in MEMORY_SECTIONS.values():
            # 关键词过滤
            if keywords:
                kw_list = keywords.lower().split()
                if not any(kw in stripped.lower() for kw in kw_list):
                    continue
            lessons.append({
                "section": current_section,
                "lesson": stripped,
            })

    return {
        "ok": True,
        "keywords": keywords,
        "category": category or "all",
        "lessons_found": len(lessons),
        "lessons": lessons[:15],  # 最多15条
    }


# ══════════════════════════════════════════════
# 工具 5: decompose_task — RUFLO Plan 步骤
# ══════════════════════════════════════════════

def tool_decompose_task(args: dict) -> dict:
    """
    将复杂任务自动拆解为 3-8 个可验证步骤。
    用于 Pipeline 模式的 Plan 步骤。

    Args:
        goal: 任务描述（自然语言）
    """
    goal = args.get("goal", "")

    if not goal.strip():
        return {"error": "请提供任务描述"}

    # 基于关键词的规则拆解
    steps = _decompose_by_rules(goal)

    # 为每个步骤生成验证标准
    for step in steps:
        step["verify"] = _suggest_verify(step["description"])

    return {
        "goal": goal,
        "total_steps": len(steps),
        "steps": steps,
        "instruction": "用 UpdatePlan 呈现以上步骤，标记当前步骤为 [>]，完成后标记 [x]",
    }


def _decompose_by_rules(goal: str) -> list[dict]:
    """基于关键词规则的任务拆解"""
    goal_lower = goal.lower()
    steps = []

    # 分析类任务
    if any(kw in goal_lower for kw in ["分析", "analyze", "评估", "assess"]):
        steps = [
            {"id": 1, "description": "采集基本信息 + 实时行情"},
            {"id": 2, "description": "技术面分析 (缠论/K线/均线/指标)"},
            {"id": 3, "description": "基本面分析 (财务/杜邦/估值)"},
            {"id": 4, "description": "消息面分析 (新闻/公告/行业)"},
            {"id": 5, "description": "综合评分 + 结论 + 风险提示"},
        ]

    # 修复类任务
    elif any(kw in goal_lower for kw in ["修复", "fix", "修", "debug"]):
        steps = [
            {"id": 1, "description": "复现错误，收集完整错误日志"},
            {"id": 2, "description": "诊断根因 (grep/rg 定位源头)"},
            {"id": 3, "description": "最小修复 (只改必需的部分)"},
            {"id": 4, "description": "验证修复 (重新运行，确认通过)"},
        ]

    # 开发类任务
    elif any(kw in goal_lower for kw in ["开发", "写", "创建", "create", "build", "实现"]):
        steps = [
            {"id": 1, "description": "理解需求 + 设计接口"},
            {"id": 2, "description": "实现核心逻辑"},
            {"id": 3, "description": "验证 (编译/语法/单元测试)"},
            {"id": 4, "description": "集成 + 端到端验证"},
        ]

    # 数据类任务
    elif any(kw in goal_lower for kw in ["数据", "data", "更新", "update", "刷新", "prewarm"]):
        steps = [
            {"id": 1, "description": "检查数据源可用性"},
            {"id": 2, "description": "执行数据拉取/更新"},
            {"id": 3, "description": "校验数据完整性 (日期/条数/随机抽查)"},
            {"id": 4, "description": "生成更新报告"},
        ]

    # 重构类任务
    elif any(kw in goal_lower for kw in ["重构", "refactor", "重写", "优化"]):
        steps = [
            {"id": 1, "description": "理解现有代码结构"},
            {"id": 2, "description": "设计新结构/接口"},
            {"id": 3, "description": "逐步迁移 (保持测试通过)"},
            {"id": 4, "description": "清理死代码 + 最终验证"},
        ]

    else:
        # 通用拆解
        steps = [
            {"id": 1, "description": "理解需求，确认输入输出"},
            {"id": 2, "description": "设计方案，列出改动点"},
            {"id": 3, "description": "逐步实施 (每步验证)"},
            {"id": 4, "description": "端到端验证 + 清理"},
        ]

    return steps


def _suggest_verify(step_desc: str) -> str:
    """为步骤建议验证方法"""
    desc_lower = step_desc.lower()
    if "编译" in desc_lower or "语法" in desc_lower:
        return "exit_code == 0"
    if "测试" in desc_lower:
        return "pytest 通过率 100%"
    if "修复" in desc_lower or "fix" in desc_lower:
        return "原错误不再出现，exit_code == 0"
    if "分析" in desc_lower or "数据" in desc_lower or "采集" in desc_lower:
        return "输出包含有效数据，无 ERROR 日志"
    if "集成" in desc_lower or "端到端" in desc_lower:
        return "完整流程跑通，所有步骤 [x]"
    return "exit_code == 0 且输出符合预期"


# ══════════════════════════════════════════════
# 工具 6: quality_gate — RUFLO Supervisor 步骤
# ══════════════════════════════════════════════

def tool_quality_gate(args: dict) -> dict:
    """
    检查当前任务是否达到完成标准。
    用于 Supervisor 模式的退出判定。

    Args:
        plan_state: 计划状态 (来自 UpdatePlan 的 plan 文本)
        verify_results: 各步骤验证结果列表 [{step, passed, detail}]
    """
    plan_state = args.get("plan_state", "")
    verify_results = args.get("verify_results", [])

    # 解析计划完成情况
    total_steps = len(re.findall(r"\[\s*[ x>]\s*\]", plan_state))
    completed = len(re.findall(r"\[x\]", plan_state))
    in_progress = len(re.findall(r"\[>\]", plan_state))
    pending = len(re.findall(r"\[\s*\]", plan_state))

    # 验证结果统计
    verifications_passed = sum(1 for v in verify_results if v.get("passed", False))
    verifications_total = len(verify_results)

    # 判定
    checks = []

    # 检查1: 所有步骤完成
    if pending == 0 and in_progress == 0:
        checks.append({"check": "all_steps_done", "passed": True,
                       "detail": f"所有 {completed}/{total_steps} 步骤已完成"})
    else:
        checks.append({"check": "all_steps_done", "passed": False,
                       "detail": f"{completed} 完成 / {in_progress} 进行中 / {pending} 待办"})

    # 检查2: 无残留错误
    if verifications_total > 0:
        all_verified = verifications_passed == verifications_total
        checks.append({"check": "all_verified", "passed": all_verified,
                       "detail": f"{verifications_passed}/{verifications_total} 验证通过"})

    # 综合判定
    all_passed = all(c["passed"] for c in checks)
    gate = "PASS" if all_passed else "BLOCKED"

    return {
        "gate": gate,
        "total_steps": total_steps,
        "completed": completed,
        "in_progress": in_progress,
        "pending": pending,
        "verifications": f"{verifications_passed}/{verifications_total}" if verifications_total else "N/A",
        "checks": checks,
        "next_action": "任务完成，生成报告" if gate == "PASS" else f"还有 {pending + in_progress} 步未完成，继续执行",
    }


# ══════════════════════════════════════════════
# 工具 7: review_code — 保留 (Addy Osmani)
# ══════════════════════════════════════════════

def tool_review_code(args: dict) -> dict:
    """五维代码审查（保留原版）"""
    code = args.get("code", "")
    language = args.get("language", "")
    context = args.get("context", "")

    if not code.strip():
        return {"error": "请提供待审查的代码"}

    lines = code.count('\n') + 1
    findings = []

    # 行数
    if lines > 300:
        findings.append({"severity": "warning", "axis": "architecture",
            "message": f"代码 {lines} 行，建议拆分为更小的单元（目标 ~100 行/文件）"})
    elif lines > 100:
        findings.append({"severity": "info", "axis": "architecture",
            "message": f"代码 {lines} 行，中等规模，可考虑拆分"})

    # 嵌套深度
    nest_depth = 0
    max_nest = 0
    for ch in code:
        if ch in '{(':
            nest_depth += 1
            max_nest = max(max_nest, nest_depth)
        elif ch in '})':
            nest_depth = max(0, nest_depth - 1)
    if max_nest > 4:
        findings.append({"severity": "warning", "axis": "readability",
            "message": f"最大嵌套深度 {max_nest} 层（建议 <=4 层），考虑提前 return 或提取函数"})

    # TODO/FIXME
    todo_count = len(re.findall(r'\b(TODO|FIXME|HACK)\b', code))
    if todo_count > 0:
        findings.append({"severity": "info", "axis": "quality",
            "message": f"发现 {todo_count} 个 TODO/FIXME/HACK 标记"})

    # 魔法数字
    magic_numbers = re.findall(r'\b(?:[3-9]\d|[1-9]\d{2,})\b', code)
    magic_numbers = [n for n in magic_numbers if n not in ('200', '404', '500', '301', '302')]
    if magic_numbers:
        findings.append({"severity": "info", "axis": "readability",
            "message": f"发现可能的魔法数字: {', '.join(magic_numbers[:5])}，建议定义为命名常量"})

    # 安全
    security_checks = []
    if 'eval(' in code:
        security_checks.append("使用了 eval() - 存在代码注入风险")
    if 'exec(' in code:
        security_checks.append("使用了 exec() - 存在代码注入风险")
    if 'innerHTML' in code:
        security_checks.append("使用了 innerHTML - 存在 XSS 风险")
    if security_checks:
        for s in security_checks:
            findings.append({"severity": "critical", "axis": "security", "message": s})

    # 宽 except
    if re.search(r'except\s*:', code) or re.search(r'except\s+Exception\s*:', code):
        findings.append({"severity": "warning", "axis": "correctness",
            "message": "使用了过于宽泛的 except，可能吞掉 KeyboardInterrupt。建议捕获具体异常类型"})

    # 函数内重复 import
    import_lines = re.findall(r'^\s*(?:from\s+\S+\s+)?import\s+.*', code, re.MULTILINE)
    imports_set = set()
    for il in import_lines:
        if il.strip() in imports_set:
            findings.append({"severity": "info", "axis": "readability",
                "message": f"发现重复 import: {il.strip()}。建议移至文件顶部"})
        imports_set.add(il.strip())

    return {
        "review_summary": {
            "language": language or "auto",
            "lines": lines,
            "findings_count": len(findings),
            "max_nesting": max_nest
        },
        "review_axes": {
            "correctness": "检查输入验证、边界条件、错误处理路径",
            "readability": "嵌套偏深" if max_nest > 4 else "控制流清晰",
            "architecture": "建议拆分" if lines > 100 else "文件规模合理",
            "security": "发现安全风险" if security_checks else "未发现明显安全问题",
            "performance": "检查循环效率、缓存使用、异步/同步选择"
        },
        "findings": findings,
        "context": context,
        "methodology": "Addy Osmani Five-Axis Code Review",
        "original_skill": "https://github.com/addyosmani/agent-skills/tree/main/skills/code-review-and-quality"
    }


# ══════════════════════════════════════════════
# 工具 8: simplify_code — 保留 (Addy Osmani)
# ══════════════════════════════════════════════

def tool_simplify_code(args: dict) -> dict:
    """代码简化（保留原版）"""
    code = args.get("code", "")
    language = args.get("language", "")
    focus = args.get("focus", "readability")

    if not code.strip():
        return {"error": "请提供待简化的代码"}

    lines = code.count('\n') + 1
    patterns_found = []

    # 嵌套深度
    nest_depth = 0
    max_nest = 0
    for ch in code:
        if ch in '{(':
            nest_depth += 1
            max_nest = max(max_nest, nest_depth)
        elif ch in '})':
            nest_depth = max(0, nest_depth - 1)
    if max_nest > 3:
        patterns_found.append({
            "pattern": "deep_nesting",
            "suggestion": f"嵌套深度 {max_nest} 层，提前 return 消除分支 / 提取 helper 函数",
            "examples": ["if not data: return", "提取条件为命名函数"]
        })

    # 冗余布尔
    if re.search(r'return\s+(True|true)\s*$', code, re.MULTILINE):
        patterns_found.append({
            "pattern": "redundant_boolean_return",
            "suggestion": "直接返回条件表达式而非 if/else true/false",
            "example": "return len > 0"
        })

    # 长函数
    if lines > 50:
        patterns_found.append({
            "pattern": "long_function",
            "suggestion": f"函数 {lines} 行，按单一职责拆分为多个小函数",
            "principle": "每个函数只做一件事"
        })

    # 链式调用
    chain_count = len(re.findall(r'\.(?:map|filter|reduce|forEach)\(', code))
    if chain_count > 2:
        patterns_found.append({
            "pattern": "chained_iteration",
            "suggestion": f"{chain_count} 个链式调用，考虑用 for 循环提高可读性",
            "principle": "清晰优于巧妙"
        })

    return {
        "simplification_summary": {
            "language": language or "auto",
            "lines": lines,
            "patterns_found": len(patterns_found),
            "focus": focus
        },
        "patterns_found": patterns_found,
        "recommendations": [
            "每次只做一种简化，改完就跑测试",
            "简化后验证：新代码更容易理解吗？",
            "遵循项目现有风格，不要强加个人偏好",
            "拆分重构和功能修改为不同 PR"
        ] if patterns_found else ["代码已较简洁，无需简化"],
        "methodology": "Addy Osmani Code Simplification (Chesterton's Fence)",
        "reference": "https://github.com/addyosmani/agent-skills/tree/main/skills/code-simplification"
    }


# ══════════════════════════════════════════════
# 工具 9: analyze_context — RUFLO Understand 步骤
# ══════════════════════════════════════════════











# ══════════════════════════════════════════════
# 工具 10: implement_code — RUFLO Fix 步骤 (生成)
# ══════════════════════════════════════════════





















# ══════════════════════════════════════════════
# v5.0: auto_fix_execute — 执行型修复闭环
# ══════════════════════════════════════════════







# ══════════════════════════════════════════════
# v5.0: cascade_execute — Plan→Execute→Verify 闭环
# ══════════════════════════════════════════════





# ══════════════════════════════════════════════
# v5.1: auto_fix_hybrid — 沙箱优先修复 (Claude Code + CODEX)
# ══════════════════════════════════════════════



# ══════════════════════════════════════════════
# MCP 协议注册
# ══════════════════════════════════════════════

TOOLS = {
    # ── RUFLO 核心工具 ──
    "verify": {
        "description": "🔍 运行验证命令并返回结构化结果 — RUFLO Verify 步骤。支持 pytest/python/bash 任意命令，自动解析错误并生成修复建议。",
        "handler": tool_verify,
    },
    "auto_fix": {
        "description": "🔧 根据错误诊断自动生成修复方案 — RUFLO Auto-Fix 步骤。解析 ModuleNotFoundError/ImportError/SqliteError 等常见错误，最多尝试3次。",
        "handler": tool_auto_fix,
    },
    "save_memory": {
        "description": "🧠 将经验教训写入 CLAUDE.md — RUFLO Memory 步骤。支持 6 种分类: bug/best_practice/warning/optimization/data_discipline/rules",
        "handler": tool_save_memory,
    },
    "recall_memory": {
        "description": "🔎 从 CLAUDE.md 检索相关经验教训 — RUFLO Memory 检索。在开始新任务前调用，避免重复犯错。",
        "handler": tool_recall_memory,
    },
    "decompose_task": {
        "description": "📋 将复杂任务自动拆解为可验证步骤 — RUFLO Plan 步骤。输出可直接用于 UpdatePlan。",
        "handler": tool_decompose_task,
    },
    "quality_gate": {
        "description": "🚦 检查任务完成质量 — RUFLO Supervisor 退出判定。验证所有步骤是否完成且通过验证。",
        "handler": tool_quality_gate,
    },
    # ── RUFLO 上下文/规格工具 ──
    "analyze_context": {
        "description": "🔍 深度分析项目上下文 — RUFLO Understand 步骤。扫描目录结构、依赖、入口文件、代码模块，基于关键词定位影响范围，输出结构化建议。",
        "handler": tool_analyze_context,
    },
    "implement_code": {
        "description": "⚡ 结构化实现计划 + 多语言代码骨架 — RUFLO Fix 步骤。根据规格生成分步计划、代码骨架、测试计划、验证命令。",
        "handler": tool_implement_code,
    },
    # ── 代码质量工具 (Addy Osmani) ──
    "review_code": {
        "description": "📝 五维代码审查 — 基于 Addy Osmani 方法论，从 正确性/可读性/架构/安全/性能 五维度审查代码 (增强版: 增加宽except和重复import检测)",
        "handler": tool_review_code,
    },
    "simplify_code": {
        "description": "✂️ 代码简化 — 基于 Addy Osmani 方法论，保持行为不变的前提下简化代码",
        "handler": tool_simplify_code,
    },
    # ── v5.0: 执行型自动修复闭环 (Claude Code 同款) ──
    "auto_fix_execute": {
        "description": "🔄 执行型自动修复闭环 — verify → 失败 → 解析错误 → 自动修复 → re-verify (≤3轮)。与 Claude Code 的 activateSession 内嵌修复逻辑一致。Doom Loop 保护。",
        "handler": tool_auto_fix_execute_v5,
    },
    # ── v5.1: 沙箱优先自动修复 (Claude Code + CODEX 融合) ──
    "auto_fix_hybrid": {
        "description": "🏖️ 沙箱优先自动修复闭环 — CODEX 沙箱隔离 + Claude Code 自动修复。修复方案先在沙箱测试，通过后才应用到真实项目。炸不坏 + 自动修 = 双重保护。",
        "handler": tool_auto_fix_hybrid_v51,
    },
    # ── v5.0: Cascade Plan→Execute→Verify 内置循环 ──
    "cascade_execute": {
        "description": "🎯 Plan→Execute→Verify→Adapt 闭环状态机 — 拆解计划→逐步执行→自动验证→失败自适应→重试。内置 auto_fix + doom loop 检测。",
        "handler": tool_cascade_execute_v5,
    },
    # ── v4.1: 用量追踪 ──
    "usage_stats": {
        "description": "📊 工具调用统计 — 查看各工具使用次数，追踪 ROI。v4.1 新增。",
        "handler": tool_usage_stats,
    },
}


# ══════════════════════════════════════════════
# JSON-RPC 协议
# ══════════════════════════════════════════════







# ══════════════════════════════════════════════
# v5.2: In-band 压缩 (Claude Code style)
# ══════════════════════════════════════════════

_COMPACT_LAST_CHECK = 0





if __name__ == "__main__":
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            response = handle_request(request)
            if response is not None:
                print(json.dumps(response), flush=True)
        except json.JSONDecodeError:
            continue

import sys as _sys
for _mname, _mod in list(_sys.modules.items()):
    if _mname == __name__ or _mname.startswith(__name__ + "_part"):
        for _k, _v in list(globals().items()):
            if _k not in _mod.__dict__:
                _mod.__dict__[_k] = _v
