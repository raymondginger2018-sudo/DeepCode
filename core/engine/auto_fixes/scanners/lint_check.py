"""
Lint Check Scanner — 代码风格和质量检测
════════════════════════════════════════════
集成 ruff (Python) 和 eslint (JS) 进行代码质量扫描。
"""

import json
import subprocess
import time
from pathlib import Path
from typing import Optional

from core.engine.auto_fixes.scanners import BaseScanner, Issue, ScanResult
from core.agent_runtime.processes import hidden_console_kwargs


class RuffLintScanner(BaseScanner):
    """Python lint 扫描器 (通过 ruff)"""

    name = "ruff_lint"

    def scan(self, project_root: str, paths: Optional[list[str]] = None) -> ScanResult:
        result = ScanResult(scanner_name=self.name)
        start = time.monotonic()
        root = Path(project_root)

        target_dir = str(root)
        if paths:
            target_dir = " ".join(str(root / p) for p in paths)

        try:
            cp = subprocess.run(
                ["ruff", "check", "--output-format", "json", target_dir],
                capture_output=True,
                text=True,
                timeout=60,
                **hidden_console_kwargs(),
            )
            if cp.stdout:
                findings = json.loads(cp.stdout)
                for f in findings:
                    rel_path = (
                        Path(f["filename"]).relative_to(root)
                        if Path(f["filename"]).is_absolute()
                        else f["filename"]
                    )
                    result.issues.append(
                        Issue(
                            type="lint",
                            severity="warning" if f.get("fixable") else "info",
                            message=f["message"],
                            file=str(rel_path),
                            line=f.get("location", {}).get("row", 0),
                            column=f.get("location", {}).get("column", 0),
                            suggestion=f.get("suggestion", ""),
                            scanner=self.name,
                            rule_id=f.get("code", ""),
                        )
                    )
            result.scanned_files = (
                len(set(f["filename"] for f in findings)) if findings else 0
            )

        except (subprocess.TimeoutExpired, FileNotFoundError):
            # ruff 不可用则跳过
            result.scanned_files = 0
        except json.JSONDecodeError:
            pass

        result.duration_ms = int((time.monotonic() - start) * 1000)
        return result


class ESLintScanner(BaseScanner):
    """JavaScript lint 扫描器 (通过 eslint)"""

    name = "eslint"

    def scan(self, project_root: str, paths: Optional[list[str]] = None) -> ScanResult:
        result = ScanResult(scanner_name=self.name)
        start = time.monotonic()
        root = Path(project_root)

        try:
            cmd = ["npx", "--yes", "eslint", "--format", "json"]
            if paths:
                cmd.extend(str(root / p) for p in paths)
            else:
                cmd.append(str(root))
            cp = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
                **hidden_console_kwargs(),
            )
            if cp.stdout:
                findings = json.loads(cp.stdout)
                for file_result in findings:
                    rel_path = file_result.get("filePath", "")
                    for msg in file_result.get("messages", []):
                        result.issues.append(
                            Issue(
                                type="lint",
                                severity="error"
                                if msg.get("severity") == 2
                                else "warning",
                                message=msg.get("message", ""),
                                file=rel_path,
                                line=msg.get("line", 0),
                                column=msg.get("column", 0),
                                suggestion=f"Rule: {msg.get('ruleId', '')}",
                                scanner=self.name,
                                rule_id=msg.get("ruleId", ""),
                            )
                        )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass

        result.duration_ms = int((time.monotonic() - start) * 1000)
        return result


class GitStateScanner(BaseScanner):
    """Git 状态扫描器 — 检测未提交、冲突、大文件等问题"""

    name = "git_state"

    def scan(self, project_root: str, paths: Optional[list[str]] = None) -> ScanResult:
        result = ScanResult(scanner_name=self.name)
        start = time.monotonic()
        root = Path(project_root)

        try:
            # 检查是否有未提交的更改
            cp = subprocess.run(
                ["git", "-C", str(root), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=10,
                **hidden_console_kwargs(),
            )
            if cp.stdout:
                lines = cp.stdout.strip().split("\n")
                unstaged = sum(
                    1
                    for line in lines
                    if line.startswith(" M") or line.startswith(" D")
                )
                untracked = sum(1 for line in lines if line.startswith("?"))
                result.issues.append(
                    Issue(
                        type="git",
                        severity="info",
                        message=f"有 {len(lines)} 个未提交的更改 ({unstaged} 未暂存, {untracked} 未跟踪)",
                        file=".",
                        scanner=self.name,
                        rule_id="GIT-UNCOMMITTED-001",
                    )
                )

            # 检查大文件 (超过 10MB)
            cp2 = subprocess.run(
                ["git", "-C", str(root), "ls-files"],
                capture_output=True,
                text=True,
                timeout=10,
                **hidden_console_kwargs(),
            )
            if cp2.stdout:
                for git_file in cp2.stdout.strip().split("\n"):
                    try:
                        fp = root / git_file
                        if fp.exists() and fp.stat().st_size > 10 * 1024 * 1024:
                            mb = fp.stat().st_size / 1024 / 1024
                            result.issues.append(
                                Issue(
                                    type="git",
                                    severity="warning",
                                    message=f"大文件: {git_file} ({mb:.1f}MB)",
                                    file=git_file,
                                    scanner=self.name,
                                    suggestion="考虑使用 .gitignore 或 git-lfs",
                                    rule_id="GIT-LARGEFILE-001",
                                )
                            )
                    except (OSError, PermissionError):
                        pass

        except subprocess.TimeoutExpired:
            pass

        result.duration_ms = int((time.monotonic() - start) * 1000)
        return result
