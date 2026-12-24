"""
Python 修复规则 — 针对常见的 Python 代码问题
══════════════════════════════════════════════════
"""

from pathlib import Path
from typing import Optional

from core.engine.auto_fixes.rules import BaseFixRule, FixAction, auto_fix_syntax_error
from core.engine.auto_fixes.scanners import Issue


class SyntaxErrorFixRule(BaseFixRule):
    """Python 语法错误自动修复"""

    rule_id = "PY-SYNTAX-FIX-001"
    description = "自动修复 Python 语法错误 (缺少冒号、括号不匹配等)"
    issue_types = ["compile"]

    def match(self, issue: Issue) -> bool:
        return issue.rule_id == "PY-SYNTAX-001"

    def generate_fix(self, issue: Issue, project_root: str) -> Optional[FixAction]:
        file_path = Path(project_root) / issue.file
        if not file_path.exists():
            return None

        source = file_path.read_text(encoding="utf-8", errors="ignore")
        fixed = auto_fix_syntax_error(str(file_path), issue.line, source)

        if fixed and fixed != source:
            return FixAction(
                type="edit",
                file=issue.file,
                description=f"自动修复语法错误: {issue.message[:80]}",
                old_text=source,
                new_text=fixed,
                line=issue.line,
                rule_id=self.rule_id,
                confidence=0.7,
            )
        return None


class ImportSortFixRule(BaseFixRule):
    """Python import 排序修复"""

    rule_id = "PY-IMPORT-FIX-001"
    description = "自动修复 import 顺序问题"
    issue_types = ["lint"]

    def match(self, issue: Issue) -> bool:
        return issue.rule_id and "I001" in issue.rule_id

    def generate_fix(self, issue: Issue, project_root: str) -> Optional[FixAction]:
        return FixAction(
            type="run_command",
            file=issue.file,
            description=f"运行 ruff 自动修复: {issue.file}",
            command=f"ruff check --fix --select=I {Path(project_root) / issue.file}",
            rule_id=self.rule_id,
            confidence=0.95,
        )


class UnusedImportFixRule(BaseFixRule):
    """自动移除未使用的 import"""

    rule_id = "PY-UNUSED-IMPORT-001"
    description = "自动移除未使用的 import"
    issue_types = ["lint"]

    def match(self, issue: Issue) -> bool:
        return issue.rule_id and "F401" in issue.rule_id

    def generate_fix(self, issue: Issue, project_root: str) -> Optional[FixAction]:
        file_path = Path(project_root) / issue.file
        if not file_path.exists():
            return None

        source = file_path.read_text(encoding="utf-8", errors="ignore")
        lines = source.split("\n")
        target_line_idx = issue.line - 1

        if 0 <= target_line_idx < len(lines):
            # 注释掉未使用的 import
            old = lines[target_line_idx]
            if old.strip().startswith("import ") or old.strip().startswith("from "):
                lines[target_line_idx] = f"# {old.lstrip()}"
                return FixAction(
                    type="edit",
                    file=issue.file,
                    description=f"注释掉未使用的 import (第 {issue.line} 行)",
                    old_text=source,
                    new_text="\n".join(lines),
                    line=issue.line,
                    rule_id=self.rule_id,
                    confidence=0.6,
                )
        return None


class LineTooLongFixRule(BaseFixRule):
    """长行自动折行"""

    rule_id = "PY-LINE-LENGTH-001"
    description = "自动将超过 88 字符的行折行"
    issue_types = ["lint"]

    def match(self, issue: Issue) -> bool:
        return issue.rule_id and "E501" in issue.rule_id

    def generate_fix(self, issue: Issue, project_root: str) -> Optional[FixAction]:
        return FixAction(
            type="run_command",
            file=issue.file,
            description=f"运行 ruff format 修复格式: {issue.file}",
            command=f"ruff format {Path(project_root) / issue.file}",
            rule_id=self.rule_id,
            confidence=0.9,
        )


REGISTERED_RULES = [
    SyntaxErrorFixRule(),
    ImportSortFixRule(),
    UnusedImportFixRule(),
    LineTooLongFixRule(),
]
