"""
通用修复规则 — 跨语言的基础修复能力
══════════════════════════════════════
"""

from pathlib import Path
from typing import Optional

from core.engine.auto_fixes.rules import BaseFixRule, FixAction
from core.engine.auto_fixes.scanners import Issue


class RuffAutoFixRule(BaseFixRule):
    """通过 ruff --fix 自动修复所有可修复的 lint 问题"""

    rule_id = "GENERAL-RUFF-FIX-001"
    description = "运行 ruff --fix 自动修复所有可修复问题"
    issue_types = ["lint"]

    def match(self, issue: Issue) -> bool:
        return issue.scanner == "ruff_lint" and bool(issue.suggestion)

    def generate_fix(self, issue: Issue, project_root: str) -> Optional[FixAction]:
        return FixAction(
            type="run_command",
            file=issue.file,
            description=f"ruff --fix 自动修复: {issue.file}",
            command=f'ruff check --fix "{Path(project_root) / issue.file}"',
            rule_id=self.rule_id,
            confidence=0.9,
        )


class RuffFormatFixRule(BaseFixRule):
    """通过 ruff format 格式化代码"""

    rule_id = "GENERAL-RUFF-FMT-001"
    description = "运行 ruff format 格式化代码"
    issue_types = ["lint", "style"]

    def match(self, issue: Issue) -> bool:
        return issue.scanner == "ruff_lint"

    def generate_fix(self, issue: Issue, project_root: str) -> Optional[FixAction]:
        return FixAction(
            type="run_command",
            file=issue.file,
            description=f"ruff format: {issue.file}",
            command=f'ruff format "{Path(project_root) / issue.file}"',
            rule_id=self.rule_id,
            confidence=0.85,
        )


class GitStashFixRule(BaseFixRule):
    """Git 未提交更改 → 自动 stash"""

    rule_id = "GIT-STASH-FIX-001"
    description = "自动 stash 未提交的更改"
    issue_types = ["git"]

    def match(self, issue: Issue) -> bool:
        return "未提交" in issue.message

    def generate_fix(self, issue: Issue, project_root: str) -> Optional[FixAction]:
        return FixAction(
            type="run_command",
            file=".",
            description="自动 stash 未提交的更改 (保留工作区)",
            command=f'git -C "{project_root}" stash push -m "auto_fixes: automatic stash before repair"',
            rule_id=self.rule_id,
            confidence=0.8,
        )


class GitAutoCommitFixRule(BaseFixRule):
    """修复后自动 commit"""

    rule_id = "GIT-COMMIT-FIX-001"
    description = "修复完成后自动 commit"
    issue_types = ["git"]

    def match(self, issue: Issue) -> bool:
        return "auto_fixes" in issue.message

    def generate_fix(self, issue: Issue, project_root: str) -> Optional[FixAction]:
        return None  # 由管线在最后阶段统一处理


REGISTERED_RULES = [
    RuffAutoFixRule(),
    RuffFormatFixRule(),
    GitStashFixRule(),
    GitAutoCommitFixRule(),
]
