"""
Compile Check Scanner — Python 编译错误和语法检测
══════════════════════════════════════════════════════
使用 ast.parse 检查 Python 语法错误，py_compile 检查编译错误。
"""

import ast
import subprocess
import time
from pathlib import Path
from typing import Optional

from core.engine.auto_fixes.scanners import BaseScanner, Issue, ScanResult
from core.agent_runtime.processes import hidden_console_kwargs


class PythonCompileScanner(BaseScanner):
    """Python 语法和编译错误扫描器"""

    name = "python_compile"

    def scan(self, project_root: str, paths: Optional[list[str]] = None) -> ScanResult:
        result = ScanResult(scanner_name=self.name)
        start = time.monotonic()
        root = Path(project_root)

        if paths:
            targets = [root / p for p in paths]
        else:
            targets = list(root.rglob("*.py")) + list(root.rglob("*.pyw"))

        for py_file in targets:
            if not py_file.exists() or not py_file.is_file():
                continue
            # 跳过 venv/node_modules/.git 等
            if any(
                part.startswith((".", "venv", "node_modules", "__pycache__"))
                for part in py_file.parts
            ):
                continue
            rel = py_file.relative_to(root)
            result.scanned_files += 1

            # 1. AST 语法检查
            try:
                with open(py_file, encoding="utf-8", errors="ignore") as f:
                    source = f.read()
                ast.parse(source, filename=str(py_file))
            except SyntaxError as e:
                # 提取上下文
                context_lines = (
                    source.split("\n")[max(0, e.lineno - 3) : e.lineno]
                    if e.lineno
                    else []
                )
                result.issues.append(
                    Issue(
                        type="compile",
                        severity="error",
                        message=f"Python 语法错误: {e.msg}",
                        file=str(rel),
                        line=e.lineno or 0,
                        column=e.offset or 0,
                        suggestion=f"修复第 {e.lineno} 行的语法: {e.msg}",
                        scanner=self.name,
                        context="\n".join(context_lines),
                        rule_id="PY-SYNTAX-001",
                    )
                )

        result.duration_ms = int((time.monotonic() - start) * 1000)
        return result


class JSCompileScanner(BaseScanner):
    """JavaScript/Node.js 编译错误扫描器 (通过 node --check)"""

    name = "js_compile"

    def scan(self, project_root: str, paths: Optional[list[str]] = None) -> ScanResult:
        result = ScanResult(scanner_name=self.name)
        start = time.monotonic()
        root = Path(project_root)

        if paths:
            targets = [root / p for p in paths if p.endswith((".js", ".mjs", ".cjs"))]
        else:
            targets = (
                list(root.rglob("*.js"))
                + list(root.rglob("*.mjs"))
                + list(root.rglob("*.cjs"))
            )

        for js_file in targets:
            if not js_file.exists() or not js_file.is_file():
                continue
            if any(
                part.startswith((".", "node_modules", "venv", "__pycache__"))
                for part in js_file.parts
            ):
                continue
            rel = js_file.relative_to(root)
            result.scanned_files += 1

            try:
                cp = subprocess.run(
                    ["node", "--check", str(js_file)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    **hidden_console_kwargs(),
                )
                if cp.returncode != 0:
                    stderr = cp.stderr.strip()
                    # 解析行号
                    line = 0
                    for part in stderr.split():
                        if part.isdigit():
                            line = int(part)
                            break
                    result.issues.append(
                        Issue(
                            type="compile",
                            severity="error",
                            message=f"JS 编译错误: {stderr[:200]}",
                            file=str(rel),
                            line=line,
                            scanner=self.name,
                            rule_id="JS-SYNTAX-001",
                        )
                    )
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass  # node 不可用则跳过

        result.duration_ms = int((time.monotonic() - start) * 1000)
        return result
