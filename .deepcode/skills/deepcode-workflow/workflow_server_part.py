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
