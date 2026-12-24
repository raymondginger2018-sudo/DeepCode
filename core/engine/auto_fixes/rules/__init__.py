"""
Fix Rules — 修复规则引擎
═══════════════════════════
每个 FixRule 匹配特定类型的 Issue，生成具体的修复操作。

修复操作格式:
  {
    "type": "edit|replace|delete|insert|run_command",
    "file": "相对路径",
    "old_text": "替换前的文本（edit 类型）",
    "new_text": "替换后的文本（edit 类型）",
    "line": int,          # 目标行号
    "command": "命令",     # run_command 类型
    "description": "修复说明",
  }
"""

from dataclasses import dataclass, field, asdict
from typing import Optional


@dataclass
class FixAction:
    """修复操作"""

    type: str  # edit | replace | delete | insert | run_command
    file: str  # 相对路径
    description: str = ""  # 修复说明
    old_text: str = ""  # edit/replace 类型需要
    new_text: str = ""  # edit/replace 类型需要
    line: int = 0  # 目标行号 (insert/delete)
    column: int = 0  # 目标列号
    command: str = ""  # run_command 类型需要
    rule_id: str = ""  # 匹配的规则 ID
    confidence: float = 1.0  # 修复置信度 0.0-1.0

    def to_dict(self) -> dict:
        return asdict(self)


class BaseFixRule:
    """修复规则基类"""

    rule_id: str = ""
    description: str = ""
    issue_types: list[str] = field(default_factory=list)

    def match(self, issue) -> bool:
        """判断是否匹配此修复规则"""
        return issue.type in self.issue_types

    def generate_fix(self, issue, project_root: str) -> Optional[FixAction]:
        """生成修复操作"""
        raise NotImplementedError


def auto_fix_syntax_error(
    file_path: str, issue_line: int, source: str
) -> Optional[str]:
    """尝试自动修复常见语法错误"""
    lines = source.split("\n")
    if issue_line < 1 or issue_line > len(lines):
        return None
    line = lines[issue_line - 1]
    stripped = line.lstrip()
    indent = line[: len(line) - len(stripped)]

    # 常见修复模式
    fixes = [
        # 缺少冒号 — 检查行是否以 Python 关键字开头且没有冒号
        (
            lambda l: (
                any(
                    l.lstrip().startswith(k)
                    for k in (
                        "if ",
                        "elif ",
                        "else",
                        "for ",
                        "while ",
                        "def ",
                        "class ",
                        "try",
                        "except ",
                        "finally",
                        "with ",
                    )
                )
                and ":" not in l.split("#")[0]
            ),
            lambda l: l.rstrip() + " :",
        ),
        # 多余的空格括号
        (
            lambda l: l.count("(") > l.count(")"),
            lambda l: l + ")" * (l.count("(") - l.count(")")),
        ),
        (
            lambda l: l.count(")") > l.count("("),
            lambda l: "(" * (l.count(")") - l.count("(")) + l.lstrip(),
        ),
        # 多余的引号
        (lambda l: l.count("'") % 2 == 1 and l.count('"') % 2 == 1, lambda l: l + "'"),
    ]

    for condition, fixer in fixes:
        if condition(line):
            new_line = fixer(line)
            if new_line != line:
                lines[issue_line - 1] = new_line
                return "\n".join(lines)
    return None
