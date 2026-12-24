#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Error Patterns — 错误模式库
═══════════════════════════════════════════════════════════
从 AutoFixLoop v1.0 (mcp_servers/auto_fix_loop.py) 迁移合并。

通过正则匹配常见编译/运行时错误，生成修复建议。
修复器可基于这些模式做确定性修复，或把分析结果交给 LLM Patch 引擎。

用法:
  from core.engine.auto_fixes.error_patterns import analyze_errors, match_fix_template
  suggestions = analyze_errors(["NameError: name 'foo' is not defined"])
  template = match_fix_template(["IndentationError: ..."])
"""

import re
from typing import Callable, List, Optional, Tuple

# ── 错误模式库 ──────────────────────────────────────

# 常见编译/语法错误 → 修复建议
ERROR_PATTERNS: List[Tuple[str, Callable]] = [
    # Python
    (
        r"NameError: name '(\w+)' is not defined",
        lambda m: f"变量 `{m.group(1)}` 未定义。检查是否拼写错误或缺少 import。",
    ),
    (
        r"ImportError: No module named '(\w+)'",
        lambda m: f"缺少模块 `{m.group(1)}`。需要 pip install 或检查导入路径。",
    ),
    (
        r"ModuleNotFoundError: No module named '(\w+)'",
        lambda m: f"缺少模块 `{m.group(1)}`。需要 pip install 或检查导入路径。",
    ),
    (
        r"IndentationError:.*",
        lambda m: "缩进错误。检查空格/Tab 混用，确保统一使用 4 空格缩进。",
    ),
    (
        r"SyntaxError: invalid syntax.*line (\d+)",
        lambda m: f"语法错误在第 {m.group(1)} 行。检查括号匹配、冒号、引号。",
    ),
    (
        r"AttributeError: .*object has no attribute '(\w+)'",
        lambda m: f"对象缺少属性 `{m.group(1)}`。检查属性名拼写或对象类型。",
    ),
    (
        r"TypeError:.*missing (\d+) required positional argument",
        lambda m: f"缺少 {m.group(1)} 个必需参数。检查函数调用是否传入了所有参数。",
    ),
    (
        r"TypeError:.*got an unexpected keyword argument '(\w+)'",
        lambda m: f"函数不接受关键字参数 `{m.group(1)}`。检查参数名。",
    ),
    (
        r"TypeError:.*unsupported operand type.*for (\w+)",
        lambda m: f"不支持 {m.group(1)} 操作。检查两侧变量类型。",
    ),
    (
        r"ValueError:.*invalid literal.*'(\w+)'",
        lambda m: f"无法将 `{m.group(1)}` 转换为数字。检查输入格式。",
    ),
    (
        r"KeyError: '(\w+)'",
        lambda m: f"字典中不存在键 `{m.group(1)}`。使用 .get() 或先初始化。",
    ),
    (
        r"IndexError:.*list index out of range",
        lambda m: "列表索引越界。检查索引范围或使用 try/except。",
    ),
    (r"ZeroDivisionError:.*", lambda m: "除数为零。添加除数检查。"),
    # TypeScript/JavaScript
    (r"error TS(\d+): (.+)", lambda m: f"TypeScript 错误 TS{m.group(1)}: {m.group(2)}"),
    (
        r"Cannot find module '(.+)'",
        lambda m: f"找不到模块 `{m.group(1)}`。检查 import 路径或 npm install。",
    ),
    (
        r"Property '(\w+)' does not exist on type",
        lambda m: f"类型上不存在属性 `{m.group(1)}`。检查类型定义。",
    ),
    # 通用
    (
        r"Permission denied: '(.+)'",
        lambda m: f"权限不足: `{m.group(1)}`。需要 chmod 或以管理员身份运行。",
    ),
    (
        r"No such file or directory: '(.+)'",
        lambda m: f"文件不存在: `{m.group(1)}`。检查路径是否正确。",
    ),
]

# 自动修复规则 (直接可操作的修复模板)
# (pattern, fix_template) — 模板中 \1 为第一个捕获组
AUTO_FIX_TEMPLATES: List[Tuple[str, str]] = [
    # 缺少 import → 建议补充 import
    (
        r"NameError: name '(\w+)' is not defined",
        r"# FIX: 变量 \1 未定义 → 需要补充定义或 import\n",
    ),
    # 缩进修复
    (r"IndentationError:.*", r"# FIX: 缩进错误 → 将 Tab 替换为 4 空格\n"),
    # Import 路径
    (
        r"(?:ImportError|ModuleNotFoundError): No module named '(\w+)'",
        r"# FIX: 缺少模块 \1 → pip install \1\n",
    ),
]


def analyze_errors(errors: List[str]) -> List[str]:
    """分析错误日志, 生成修复建议列表"""
    suggestions = []
    for error in errors:
        for pattern, suggestion_fn in ERROR_PATTERNS:
            m = re.search(pattern, error, re.IGNORECASE)
            if m:
                suggestion = (
                    suggestion_fn(m) if callable(suggestion_fn) else suggestion_fn
                )
                if suggestion not in suggestions:
                    suggestions.append(suggestion)
                break
    return suggestions


def match_fix_template(errors: List[str]) -> Optional[str]:
    """
    基于模板匹配，返回第一个匹配的修复模板字符串。

    Note: 模板中的捕获组 (\\1, \\2...) 会替换为实际匹配的文本。
    """
    for error in errors:
        for pattern, fix_template in AUTO_FIX_TEMPLATES:
            m = re.search(pattern, error, re.IGNORECASE)
            if m:
                return re.sub(
                    r"\\(\d+)",
                    lambda mm: m.group(int(mm.group(1))) or "",
                    fix_template,
                )
    return None


def extract_error_context(errors: List[str], max_lines: int = 8) -> str:
    """截取错误日志核心部分（供 LLM 修复器使用）"""
    joined = "\n".join(errors)
    if len(errors) <= max_lines:
        return joined
    # 保留首尾
    head = "\n".join(errors[: max_lines // 2])
    tail = "\n".join(errors[-(max_lines // 2) :])
    return f"{head}\n... (共 {len(errors)} 行) ...\n{tail}"


__all__ = [
    "ERROR_PATTERNS",
    "AUTO_FIX_TEMPLATES",
    "analyze_errors",
    "match_fix_template",
    "extract_error_context",
]
