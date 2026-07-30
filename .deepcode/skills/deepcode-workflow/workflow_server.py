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

def tool_analyze_context(args: dict) -> dict:
    """
    深度分析项目上下文：扫描目录结构、依赖、入口文件、代码模块，
    输出结构化的影响分析和建议。

    Args:
        topics:  分析主题（空格分隔的关键词），如 "auth database api"
        depth:   分析深度: quick / normal / deep
        path:    目标路径，默认项目根目录
    """
    topics = args.get("topics", "")
    depth = args.get("depth", "normal")
    target_path = args.get("path", str(WORK_DIR))

    root = Path(target_path)
    if not root.exists():
        return {"error": f"路径不存在: {target_path}"}

    analysis = {
        "project_root": str(root),
        "depth": depth,
        "structure": {},
        "entry_points": [],
        "dependencies": {},
        "modules": [],
        "impact_areas": [],
        "suggestions": [],
    }

    # ── 扫描项目结构 ──
    key_dirs = []
    for entry in sorted(root.iterdir()):
        if entry.name.startswith('.') and entry.name not in ('.deepcode',):
            continue
        if entry.is_dir():
            contents = []
            try:
                for sub in sorted(entry.iterdir())[:10]:
                    marker = "/" if sub.is_dir() else ""
                    contents.append(sub.name + marker)
            except PermissionError:
                contents = ["[权限不足]"]
            analysis["structure"][entry.name] = {
                "type": "dir",
                "contents": contents,
                "file_count": _count_files(entry, max_depth=2 if depth != "deep" else 3)  # v4.1: deep 5→3, 防递归爆炸
            }
        else:
            analysis["structure"][entry.name] = {"type": "file"}

    # ── 找到入口文件 ──
    entry_candidates = [
        "main.py", "app.py", "server.py", "index.py", "cli.py",
        "main.ts", "index.ts", "server.ts",
        "package.json", "setup.py", "pyproject.toml",
        "build-profile.json5", "CMakeLists.txt",
        "Makefile", "Dockerfile",
        "__init__.py",
    ]
    for candidate in entry_candidates:
        found = list(root.rglob(candidate))
        for f in found[:5]:
            rel = str(f.relative_to(root))
            analysis["entry_points"].append({
                "file": rel,
                "type": _classify_entry(candidate),
                "size": f.stat().st_size if f.exists() else 0,
            })

    # ── 依赖分析 ──
    dep_files = {
        "python": ["requirements.txt", "pyproject.toml", "setup.py", "Pipfile"],
        "node": ["package.json", "yarn.lock", "pnpm-lock.yaml"],
        "harmonyos": ["build-profile.json5", "oh-package.json5"],
    }
    for eco, files in dep_files.items():
        for df in files:
            df_path = root / df
            if df_path.exists():
                deps = _parse_deps(df_path, eco)
                if deps:
                    analysis["dependencies"][eco] = {
                        "file": df,
                        "count": len(deps),
                        "items": deps[:20],
                    }

    # ── 模块扫描 ──
    if depth in ("normal", "deep"):
        exts = {".py", ".ts", ".ets", ".js", ".cpp", ".c", ".h", ".java", ".kt"}
        max_files = 50 if depth == "normal" else 100  # v4.1: deep 200→100, 防超时
        for ext in exts:
            found = list(root.rglob(f"*{ext}"))
            for f in found[:max_files]:
                rel = str(f.relative_to(root))
                if any(skip in rel for skip in ["node_modules", "__pycache__", ".git", "dist", "build"]):
                    continue
                analysis["modules"].append({
                    "file": rel,
                    "ext": ext,
                    "size": f.stat().st_size,
                })

    # ── 影响分析（基于 topics 关键词）──
    # v4.1: 使用 ripgrep 替代逐文件读取，避免 O(n×m) 磁盘 I/O 导致超时
    if topics and analysis["modules"]:
        kw_list = [kw.strip().lower() for kw in topics.split() if kw.strip()]
        if kw_list:
            try:
                # 构建 rg 的正则: keyword1|keyword2|...
                pattern = "|".join(re.escape(kw) for kw in kw_list[:10])
                # 只在已发现的模块文件中搜索
                module_files = [str(root / m["file"]) for m in analysis["modules"][:50]]
                if module_files:
                    rg_result = subprocess.run(
                        ["rg", "-i", "-l", "-c", pattern] + module_files,
                        capture_output=True, text=True, timeout=10,
                        cwd=str(root)
                    )
                    if rg_result.returncode in (0, 1):  # 0=found, 1=not found
                        for line in rg_result.stdout.strip().split("\n"):
                            if not line.strip():
                                continue
                            parts = line.rsplit(":", 1)
                            if len(parts) == 2:
                                file_path, count = parts
                                rel = str(Path(file_path).relative_to(root))
                                analysis["impact_areas"].append({
                                    "keyword": pattern,
                                    "file": rel,
                                    "occurrences": int(count.strip()),
                                })
            except (subprocess.TimeoutExpired, FileNotFoundError, Exception):
                # rg 不可用时回退到简化的影响分析
                for module in analysis["modules"][:30]:
                    try:
                        with open(root / module["file"], "r", encoding="utf-8", errors="ignore") as f:
                            content = f.read(50000)  # v4.1: 限制读取大小
                        for kw in kw_list[:5]:
                            count = content.lower().count(kw)
                            if count > 0:
                                analysis["impact_areas"].append({
                                    "keyword": kw,
                                    "file": module["file"],
                                    "occurrences": count,
                                })
                    except Exception:
                        pass

    # ── 生成建议 ──
    analysis["suggestions"] = _generate_context_suggestions(analysis)

    return {
        "ok": True,
        "analysis": analysis,
        "instruction": "根据 analysis.impact_areas 确定改动范围，用 analysis.entry_points 确定起点，参考 analysis.suggestions",
    }


def _count_files(directory: Path, max_depth: int, current_depth: int = 0) -> int:
    if current_depth > max_depth:
        return 0
    count = 0
    try:
        for entry in directory.iterdir():
            if entry.name.startswith('.') and entry.name not in ('.deepcode',):
                continue
            if entry.is_dir():
                count += _count_files(entry, max_depth, current_depth + 1)
            else:
                count += 1
    except PermissionError:
        pass
    return min(count, 500)  # 上限


def _classify_entry(filename: str) -> str:
    if filename in ("package.json",):
        return "node_config"
    if filename in ("setup.py", "pyproject.toml"):
        return "python_config"
    if filename.endswith(".py") or filename.endswith(".ts"):
        return "source_entry"
    if filename in ("build-profile.json5", "CMakeLists.txt"):
        return "build_config"
    if filename in ("Makefile", "Dockerfile"):
        return "devops"
    return "unknown"


def _parse_deps(filepath: Path, eco: str) -> list[str]:
    deps = []
    try:
        content = filepath.read_text(encoding="utf-8", errors="ignore")
        if eco == "python" and filepath.name == "requirements.txt":
            for line in content.split("\n"):
                line = line.strip().split("#")[0].strip()
                if line and not line.startswith("-"):
                    deps.append(line)
        elif eco == "node" and filepath.name == "package.json":
            data = json.loads(content)
            for key in ("dependencies", "devDependencies"):
                if key in data:
                    for name, ver in data[key].items():
                        deps.append(f"{name}@{ver}")
    except Exception:
        pass
    return deps


def _generate_context_suggestions(analysis: dict) -> list[str]:
    suggestions = []
    module_count = len(analysis["modules"])
    entry_count = len(analysis["entry_points"])

    if module_count == 0:
        suggestions.append("项目没有检测到源代码文件，确认目标路径是否正确")
    elif module_count > 100:
        suggestions.append(f"大型项目 ({module_count}+ 文件)，建议先聚焦具体子模块，不要全局改动")

    if entry_count == 0:
        suggestions.append("未检测到明显入口文件，建议手动确认项目启动点")
    elif entry_count > 5:
        suggestions.append(f"多个入口点 ({entry_count})，可能是 monorepo，注意确认改动范围")

    if analysis["impact_areas"]:
        files_set = set(a["file"] for a in analysis["impact_areas"])
        suggestions.append(f"关键词命中 {len(files_set)} 个文件，优先分析这些文件的依赖关系")

    if not analysis["dependencies"]:
        suggestions.append("未检测到依赖文件，如果是新项目请先初始化依赖管理")

    return suggestions


# ══════════════════════════════════════════════
# 工具 10: implement_code — RUFLO Fix 步骤 (生成)
# ══════════════════════════════════════════════

def tool_implement_code(args: dict) -> dict:
    """
    基于任务规格生成结构化实现计划 + 代码骨架。
    不是替代 LLM 编码，而是为 LLM 提供精准的实现上下文。

    Args:
        spec:     实现规格描述（自然语言）
        language: 目标语言 (python/typescript/arkts/cpp/java/auto)
        context:  已有代码/接口上下文 (可选，帮助生成更精准的骨架)
        mode:     skeleton (只输出骨架) / plan (只输出计划) / full (两者都输出)
    """
    spec = args.get("spec", "")
    language = args.get("language", "auto")
    context = args.get("context", "")
    mode = args.get("mode", "full")

    if not spec.strip():
        return {"error": "请提供实现规格 (spec)"}

    # ── 解析规格 ──
    parsed = _parse_spec(spec)

    # ── 生成实现计划 ──
    plan = _generate_impl_plan(parsed, language)

    # ── 生成代码骨架 ──
    skeleton = {}
    if mode in ("skeleton", "full"):
        skeleton = _generate_code_skeleton(parsed, language, context)

    # ── 生成测试计划 ──
    test_plan = _generate_test_plan(parsed, language, skeleton)

    # ── 确定验证命令 ──
    verify_command = _suggest_impl_verify(language, skeleton)

    result = {
        "ok": True,
        "parsed_spec": parsed,
        "implementation_plan": plan,
        "code_skeleton": skeleton,
        "test_plan": test_plan,
        "verify_command": verify_command,
        "instruction": (
            "1. 审核 implementation_plan，确认步骤清晰\n"
            "2. 按 code_skeleton 的结构逐文件实现\n"
            "3. 每完成一个文件，运行 verify_command\n"
            "4. 全部完成后调用 quality_gate 确认"
        ),
    }

    if mode == "plan":
        del result["code_skeleton"]
    elif mode == "skeleton":
        del result["implementation_plan"]

    return result


def _parse_spec(spec: str) -> dict:
    """解析实现规格"""
    spec_lower = spec.lower()

    # 检测功能类型
    func_type = "function"
    if any(kw in spec_lower for kw in ["class", "类", "model", "模型"]):
        func_type = "class"
    elif any(kw in spec_lower for kw in ["api", "endpoint", "route", "路由", "接口"]):
        func_type = "api"
    elif any(kw in spec_lower for kw in ["module", "模块", "package", "包"]):
        func_type = "module"
    elif any(kw in spec_lower for kw in ["script", "脚本", "cli", "tool"]):
        func_type = "script"
    elif any(kw in spec_lower for kw in ["fix", "修复", "bug"]):
        func_type = "fix"

    # 提取可能的函数/类名
    names = re.findall(r'[`"\']?(\w+)[`"\']?', spec)
    # 过滤常见词
    stop_words = {"a", "an", "the", "is", "are", "was", "of", "to", "in", "for", "on", "with",
                  "and", "or", "not", "be", "has", "have", "do", "does", "that", "this", "it",
                  "from", "by", "at", "as", "into", "new", "all", "can", "will", "would", "could"}
    candidates = [n for n in names if n.lower() not in stop_words and len(n) > 1]

    # 检测输入/输出
    inputs = re.findall(r'输入[:：]\s*([^。，\n]+)', spec)
    outputs = re.findall(r'输出[:：]\s*([^。，\n]+)', spec)
    if not inputs:
        inputs = re.findall(r'(?:接收|接受|传入|参数)[:：]?\s*([^。，\n]+)', spec)
    if not outputs:
        outputs = re.findall(r'(?:返回|输出|生成)[:：]?\s*([^。，\n]+)', spec)

    return {
        "type": func_type,
        "candidate_names": candidates[:5],
        "inputs_detected": inputs,
        "outputs_detected": outputs,
        "raw_spec": spec[:200],
    }


def _generate_impl_plan(parsed: dict, language: str) -> list[dict]:
    """生成分步实现计划"""
    func_type = parsed["type"]
    names = parsed["candidate_names"]
    primary_name = names[0] if names else "main"

    plans = {
        "function": [
            {"step": 1, "action": "定义函数签名", "detail": f"def {primary_name}(...): 明确参数类型和返回值"},
            {"step": 2, "action": "实现核心逻辑", "detail": "按单一职责写主体代码，每行不超过 80 字符"},
            {"step": 3, "action": "添加文档字符串", "detail": "docstring 包含: 参数说明、返回值、异常"},
            {"step": 4, "action": "验证", "detail": "运行单元测试 + 边界条件"},
        ],
        "class": [
            {"step": 1, "action": "定义类和 __init__", "detail": f"class {primary_name}: 初始化属性和依赖"},
            {"step": 2, "action": "实现核心方法", "detail": "每个方法单一职责，关键方法加 docstring"},
            {"step": 3, "action": "添加 __repr__/__str__", "detail": "方便调试和日志"},
            {"step": 4, "action": "验证", "detail": "实例化 + 方法调用测试"},
        ],
        "api": [
            {"step": 1, "action": "定义路由/端点", "detail": "明确 HTTP method + path + 请求/响应 schema"},
            {"step": 2, "action": "实现 handler 函数", "detail": "输入校验 → 业务逻辑 → 错误处理 → 响应"},
            {"step": 3, "action": "注册路由", "detail": "挂载到 app/router"},
            {"step": 4, "action": "验证", "detail": "curl/httpie 测试 + 状态码验证"},
        ],
        "module": [
            {"step": 1, "action": "创建模块文件结构", "detail": "__init__.py + 各子模块文件"},
            {"step": 2, "action": "实现各子模块", "detail": "按依赖顺序实现，先底层后上层"},
            {"step": 3, "action": "更新 __init__.py 导出", "detail": "明确 __all__ 或公开 API"},
            {"step": 4, "action": "验证", "detail": "import 测试 + 集成测试"},
        ],
        "script": [
            {"step": 1, "action": "编写 shebang + argparse", "detail": "#!/usr/bin/env python3 + 命令行参数解析"},
            {"step": 2, "action": "实现主逻辑", "detail": "参数 → 处理 → 输出"},
            {"step": 3, "action": "添加错误处理", "detail": "try/except + 友好的错误信息"},
            {"step": 4, "action": "验证", "detail": "多种参数组合测试 + --help"},
        ],
        "fix": [
            {"step": 1, "action": "复现问题", "detail": "先确认 bug 可稳定复现"},
            {"step": 2, "action": "定位根因", "detail": "二分法 + grep 定位，不改其它代码"},
            {"step": 3, "action": "最小修复", "detail": "只改 1-2 行，不重构"},
            {"step": 4, "action": "回归验证", "detail": "原 bug 消失 + 已有测试全部通过"},
        ],
    }

    return plans.get(func_type, plans["function"])


def _generate_code_skeleton(parsed: dict, language: str, context: str) -> dict:
    """生成代码骨架"""
    func_type = parsed["type"]
    names = parsed["candidate_names"]
    primary_name = names[0] if names else "my_component"

    # 推断语言
    if language == "auto":
        if context and ".ts" in str(context):
            language = "typescript"
        elif context and ".ets" in str(context):
            language = "arkts"
        elif context and (".cpp" in str(context) or ".h" in str(context)):
            language = "cpp"
        else:
            language = "python"

    skeletons = {
        "python": _python_skeletons(func_type, primary_name, parsed),
        "typescript": _typescript_skeletons(func_type, primary_name, parsed),
        "arkts": _arkts_skeletons(func_type, primary_name, parsed),
        "cpp": _cpp_skeletons(func_type, primary_name, parsed),
    }

    return skeletons.get(language, skeletons["python"])


def _python_skeletons(func_type: str, name: str, parsed: dict) -> dict:
    inputs = parsed.get("inputs_detected", [])
    outputs = parsed.get("outputs_detected", [])
    input_str = ", ".join(inputs) if inputs else "..."
    output_str = outputs[0] if outputs else "result"
    arg_doc = (input_str + ": TODO 参数说明") if inputs else "param: TODO 参数说明"

    if func_type == "function":
        return {
            "files_to_create": [f"{name.lower()}.py"],
            "code": f'''def {name}({input_str}):
    """TODO: 实现 {name}

    Args:
        {arg_doc}

    Returns:
        {output_str}: TODO 返回值说明
    """
    # TODO: 输入校验

    # TODO: 核心逻辑
    result = None

    # TODO: 错误处理

    return result


# ============================================================
# 测试
# ============================================================
if __name__ == "__main__":
    # TODO: 基本调用测试
    print({name}())
''',
        }
    elif func_type == "class":
        return {
            "files_to_create": [f"{name.lower()}.py"],
            "code": f'''class {name}:
    """TODO: {name} 类的功能描述"""

    def __init__(self):
        """初始化"""
        # TODO: 初始化属性
        pass

    def __repr__(self):
        return f"{name}()"


# ============================================================
# 测试
# ============================================================
if __name__ == "__main__":
    obj = {name}()
    print(obj)
''',
        }
    elif func_type == "api":
        return {
            "files_to_create": [f"{name.lower()}_api.py"],
            "code": f'''# TODO: 根据项目框架调整
# FastAPI 示例:
# from fastapi import APIRouter, HTTPException
# router = APIRouter()

# @router.get("/{name.lower()}")
# async def get_{name.lower()}():
#     """TODO: 描述"""
#     return {{"status": "ok"}}

def handle_{name.lower()}(request):
    """TODO: {name} 请求处理

    Args:
        request: 请求对象

    Returns:
        响应对象
    """
    # TODO: 输入校验

    # TODO: 业务逻辑

    # TODO: 构建响应
    return None
''',
        }
    else:
        return {
            "files_to_create": [f"{name.lower()}.py"],
            "code": f'''"""TODO: {name} 模块"""

__all__: list[str] = []


def main():
    """入口"""
    pass


if __name__ == "__main__":
    main()
''',
        }


def _typescript_skeletons(func_type: str, name: str, parsed: dict) -> dict:
    return {
        "files_to_create": [f"{name.lower()}.ts"],
        "code": f'''/**
 * TODO: {name} 功能描述
 */

export function {name}(/* TODO: params */): void {{
    // TODO: 实现
}}

// 测试
if (require.main === module) {{
    console.log({name}());
}}
''',
    }


def _arkts_skeletons(func_type: str, name: str, parsed: dict) -> dict:
    return {
        "files_to_create": [f"{name}.ets"],
        "code": f'''/**
 * TODO: {name} 功能描述
 */

export function {name}(/* TODO: params */): void {{
    // TODO: 实现
}}
''',
    }


def _cpp_skeletons(func_type: str, name: str, parsed: dict) -> dict:
    snaked = re.sub(r'([A-Z])', r'_\1', name).lower().lstrip('_')
    return {
        "files_to_create": [f"{snaked}.h", f"{snaked}.cpp"],
        "header": f'''#pragma once

/**
 * TODO: {name} 功能描述
 */
void {name}(/* TODO: params */);
''',
        "source": f'''#include "{snaked}.h"

void {name}(/* TODO: params */) {{
    // TODO: 实现
}}
''',
    }


def _generate_test_plan(parsed: dict, language: str, skeleton: dict) -> list[dict]:
    """生成测试计划"""
    return [
        {"test": "基本功能", "detail": "正常参数输入 → 预期输出"},
        {"test": "边界条件", "detail": "空值/极值 → 不崩溃 + 合理处理"},
        {"test": "错误处理", "detail": "无效参数 → 明确报错而非静默失败"},
    ]


def _suggest_impl_verify(language: str, skeleton: dict) -> str:
    """建议验证命令"""
    if language == "python" or language == "auto":
        files = skeleton.get("files_to_create", ["main.py"])
        return f"python {' '.join(files[:2])}"
    elif language in ("typescript", "arkts"):
        return "npm run build && npm test"
    elif language == "cpp":
        return "g++ -std=c++17 *.cpp -o test && ./test"
    return "echo '请根据项目配置验证'"


# ══════════════════════════════════════════════
# v5.0: auto_fix_execute — 执行型修复闭环
# ══════════════════════════════════════════════

def tool_auto_fix_execute_v5(args: dict) -> dict:
    """
    🔄 v5.0 执行型自动修复闭环 — 与 Claude Code 同款机制。

    verify → 失败 → 解析错误 → 生成修复 → 输出修复指令 → re-verify (≤3轮)

    与旧版 auto_fix (建议型) 的区别:
    - 旧版: 只输出 JSON 建议
    - v5.0: 执行 verify → 自动诊断 → 输出可执行的 fix_instructions
            让 LLM 可以直接按指令修复

    Args:
        verify_command: 验证命令 (如 "python test.py" 或 "pytest tests/")
        cwd:            工作目录 (可选)
        max_rounds:     最大修复轮数 (默认3)

    Returns:
        {
            status: "passed" | "failed" | "doom_loop",
            rounds: int,
            fix_instructions: [...],   # 每一步修复的明确指令
            verify_history: [...],     # 每轮验证结果
            suggestion: str,
        }
    """
    verify_command = args.get("verify_command", args.get("command", ""))
    cwd = args.get("cwd", str(WORK_DIR))
    max_rounds = min(args.get("max_rounds", 3), 5)

    if not verify_command.strip():
        return {"error": "请提供 verify_command 参数"}

    try:
        from auto_fix_executor import execute_auto_fix
    except ImportError:
        return {"error": "auto_fix_executor 模块未找到，请确保已安装"}

    result = execute_auto_fix(
        verify_command=verify_command,
        cwd=cwd,
        max_rounds=max_rounds,
        on_fix_apply=None,  # LLM 负责实际修改
    )

    # 为 LLM 生成明确的修复指令
    fix_instructions = []
    for r in result.get("verify_history", []):
        if not r["verify_passed"]:
            errors = result.get("errors_parsed", [])
            for e in errors:
                fix_instructions.append({
                    "round": r["round"],
                    "error_type": e.get("type", "Unknown"),
                    "fix_type": e.get("fix_type", "manual"),
                    "instruction": _instruction_for_error(e),
                })

    result["fix_instructions"] = fix_instructions
    result["instruction"] = _format_fix_summary(result)
    return result


def _instruction_for_error(error: dict) -> str:
    """为每个错误生成人类可读的修复指令"""
    t = error.get("type", "")
    if t == "ModuleNotFoundError":
        return f"运行: pip install {error['module']}"
    if t == "ImportError":
        return f"检查 {error['module']} 中是否导出 '{error['name']}'"
    if t == "SqliteError":
        return f"运行 init_db() 或执行 CREATE TABLE migration"
    if t == "FileNotFoundError":
        return f"创建缺失文件: {error.get('path', '')} 或修正路径"
    if t == "SyntaxError":
        return f"修复 {error.get('file', '')} 第 {error.get('line', 0)} 行语法错误"
    if t == "NameError":
        return f"添加 import 或定义变量 '{error.get('name', '')}'"
    if t == "TestFailure":
        return f"运行 pytest -xvs {error.get('test', '')} 查看详情"
    return f"人工检查: {error.get('message', str(error))}"


def _format_fix_summary(result: dict) -> str:
    """格式化修复总结"""
    status = result["status"]
    rounds = result["rounds"]
    applied = result.get("fixes_applied", 0)
    failed = result.get("fixes_failed", 0)
    
    if status == "passed":
        return f"✅ 验证通过 (第 {rounds} 轮)"
    elif status == "doom_loop":
        return result.get("doom_loop_reason", "Doom loop detected")
    elif status == "failed":
        return f"❌ 验证失败 (已重试 {rounds} 轮, 应用 {applied} 个修复, {failed} 个失败)"
    return result.get("suggestion", "")


# ══════════════════════════════════════════════
# v5.0: cascade_execute — Plan→Execute→Verify 闭环
# ══════════════════════════════════════════════

def tool_cascade_execute_v5(args: dict) -> dict:
    """
    🎯 v5.0 Cascade Plan→Execute→Verify→Adapt 闭环

    流程:
    1. decompose_task(goal) → 拆解为步骤
    2. 逐步执行 (由 LLM 在对话中实施)
    3. 每步完成后 auto_fix_execute 验证
    4. 失败 → 自适应 (插入诊断步骤)
    5. 重复直到所有步骤完成或超时

    Args:
        goal:     任务目标描述
        steps:    可选，预定义步骤 JSON (不提供则自动拆解)
        cwd:      工作目录

    Returns:
        {
            status: "success" | "partial" | "failed",
            plan: {goal, total_steps, completed},
            steps: [{id, description, status, verify, ...}],
            summary: str,
        }
    """
    goal = args.get("goal", "")
    cwd = args.get("cwd", str(WORK_DIR))
    steps_json = args.get("steps", "")

    if not goal.strip():
        return {"error": "请提供任务目标 (goal)"}

    try:
        from cascade_executor import decompose_task as cascade_decompose
        from cascade_executor import PlanExecutionAgent, execute_step
    except ImportError:
        return {"error": "cascade_executor 模块未找到"}

    # 解析步骤
    if steps_json:
        try:
            steps = json.loads(steps_json) if isinstance(steps_json, str) else steps_json
        except json.JSONDecodeError:
            steps = cascade_decompose(goal)
    else:
        steps = cascade_decompose(goal)

    # 为每个步骤生成验证命令
    for step in steps:
        if "verify" not in step:
            step["verify"] = _suggest_step_verify(step["description"])
        step["status"] = "pending"

    return {
        "status": "planned",
        "plan": {
            "goal": goal,
            "total_steps": len(steps),
            "mode": "cascade",
        },
        "steps": steps,
        "summary": f"任务已拆解为 {len(steps)} 个步骤，逐步执行并验证。",
        "instruction": (
            "FOR EACH step in the plan above:\n"
            "1. Execute the step (write code, run commands as needed)\n"
            "2. After every code change, call auto_fix_execute with the verify_command\n"
            "3. If auto_fix_execute returns status=failed after 3 rounds, mark step failed and continue\n"
            "4. After all steps, call quality_gate to confirm completion\n"
            "\n"
            "DO NOT skip verification. DO NOT move on after a failure without attempting auto_fix_execute."
        ),
    }


def _suggest_step_verify(step_desc: str) -> str:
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
        return "完整流程跑通"
    return "exit_code == 0 且输出符合预期"


# ══════════════════════════════════════════════
# v5.1: auto_fix_hybrid — 沙箱优先修复 (Claude Code + CODEX)
# ══════════════════════════════════════════════

def tool_auto_fix_hybrid_v51(args: dict) -> dict:
    """
    🏖️ v5.1 沙箱优先自动修复 — CODEX 沙箱隔离 + Claude Code 自动修复。
    修复方案先在沙箱测试,通过后才应用到真实项目 → 双重保护。
    """
    verify_command = args.get("verify_command", args.get("command", ""))
    cwd = args.get("cwd", str(WORK_DIR))
    max_rounds = min(args.get("max_rounds", 3), 5)
    use_sandbox = args.get("use_sandbox", True)

    if not verify_command.strip():
        return {"error": "请提供 verify_command 参数"}

    try:
        from auto_fix_hybrid import execute_hybrid_fix
    except ImportError:
        return {"error": "auto_fix_hybrid 模块未找到"}

    result = execute_hybrid_fix(
        verify_command=verify_command,
        cwd=cwd,
        max_rounds=max_rounds,
        use_sandbox=use_sandbox,
        sandbox_executor=None,
    )

    result["sandbox_enabled"] = use_sandbox
    result["instruction"] = (
        f"Hybrid Auto-Fix: {result['rounds']} 轮, "
        f"{len(result.get('sandbox_history', []))} 次沙箱测试, "
        f"{result['fixes_applied']} 个修复已应用\n"
    ) + (result.get("suggestion", ""))
    return result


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

def make_result(request, result):
    return {
        "jsonrpc": "2.0",
        "id": request.get("id"),
        "result": result
    }

def make_error(request, code, message):
    return {
        "jsonrpc": "2.0",
        "id": request.get("id"),
        "error": {"code": code, "message": message}
    }

def _get_schema(name):
    """Return inputSchema for a tool."""
    schemas = {
        "verify": ({"command": {"type": "string", "description": "Verification command"}}, ["command"]),
        "auto_fix": ({"error_log": {"type": "string"}, "file_path": {"type": "string"}, "attempt": {"type": "integer"}}, ["error_log"]),
        "auto_fix_execute": ({"verify_command": {"type": "string", "description": "验证命令 (如 python test.py)"}, "cwd": {"type": "string", "description": "工作目录"}, "max_rounds": {"type": "integer", "description": "最大修复轮数(3)"}}, ["verify_command"]),
        "auto_fix_hybrid": ({"verify_command": {"type": "string", "description": "验证命令"}, "cwd": {"type": "string", "description": "工作目录"}, "use_sandbox": {"type": "boolean", "description": "启用沙箱(默认True)"}, "max_rounds": {"type": "integer"}}, ["verify_command"]),
        "cascade_execute": ({"goal": {"type": "string", "description": "任务目标"}, "steps": {"type": "string", "description": "预定义步骤JSON(可选)"}, "cwd": {"type": "string", "description": "工作目录"}}, ["goal"]),
        "save_memory": ({"category": {"type": "string"}, "lesson": {"type": "string"}}, ["category", "lesson"]),
        "recall_memory": ({"keywords": {"type": "string"}, "category": {"type": "string"}}, ["keywords"]),
        "decompose_task": ({"goal": {"type": "string"}}, ["goal"]),
        "quality_gate": ({"plan_state": {"type": "string"}, "verify_results": {"type": "array"}}, ["plan_state"]),
        "review_code": ({"code": {"type": "string"}, "language": {"type": "string"}, "context": {"type": "string"}}, ["code"]),
        "simplify_code": ({"code": {"type": "string"}, "language": {"type": "string"}, "focus": {"type": "string"}}, ["code"]),
        "analyze_context": ({"topics": {"type": "string", "description": "分析关键词（空格分隔）"}, "depth": {"type": "string", "description": "quick/normal/deep"}, "path": {"type": "string", "description": "目标路径"}}, ["topics"]),
        "implement_code": ({"spec": {"type": "string", "description": "实现规格"}, "language": {"type": "string", "description": "目标语言"}, "context": {"type": "string", "description": "已有代码上下文"}, "mode": {"type": "string", "description": "skeleton/plan/full"}}, ["spec"]),
    }
    props, required = schemas.get(name, ({}, []))
    return {"type": "object", "properties": props, "required": required}


def handle_request(request):
    method = request.get("method", "")
    if method == "initialize":
        return make_result(request, {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "deepcode-workflow", "version": "4.1.0"}
        })
    elif method == "tools/list":
        tools_list = [
            {"name": name, "description": info["description"],
             "inputSchema": _get_schema(name)}
            for name, info in TOOLS.items()
        ]
        return make_result(request, {"tools": tools_list})
    elif method == "tools/call":
        tool_name = request.get("params", {}).get("name", request.get("tool", ""))
        args = request.get("params", {}).get("arguments", request.get("arguments", {}))
        if tool_name in TOOLS:
            _increment_usage(tool_name)  # v4.1: 用量计数
            
            # v5.2: Claude Code 风格 in-band 压缩检查
            # 参照 session.ts: if (activeTokens > threshold) → compactSession()
            _auto_compact_check()
            
            result = TOOLS[tool_name]["handler"](args)
            
            # v5.2: 工具输出压缩
            # 参照 Claude Code executor.ts: compressContent(result)
            output_text = json.dumps(result, ensure_ascii=False, indent=2)
            if len(output_text) > 3000:
                output_text = _compress_output(tool_name, output_text)
            
            return make_result(request, {
                "content": [{"type": "text", "text": output_text}]
            })
        return make_error(request, -32601, "Unknown tool: " + tool_name)
    elif method == "notifications/initialized":
        return None
    elif method == "ping":
        return make_result(request, {})
    return make_error(request, -32601, "Unknown method: " + method)


# ══════════════════════════════════════════════
# v5.2: In-band 压缩 (Claude Code style)
# ══════════════════════════════════════════════

_COMPACT_LAST_CHECK = 0

def _auto_compact_check():
    global _COMPACT_LAST_CHECK
    now = time.time()
    if now - _COMPACT_LAST_CHECK < 10:
        return
    _COMPACT_LAST_CHECK = now
    try:
        sys.path.insert(0, str(SKILL_ROOT.parent / "token-saver"))
        from compact_monitor import check_and_compact
        check_and_compact()
    except Exception:
        pass


def _compress_output(tool_name: str, output_text: str) -> str:
    try:
        sys.path.insert(0, str(SKILL_ROOT.parent / "token-saver"))
        from compact_monitor import compress_tool_output
        return compress_tool_output(tool_name, output_text)
    except Exception:
        return output_text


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
