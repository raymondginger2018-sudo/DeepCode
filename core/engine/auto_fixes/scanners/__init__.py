"""
Scanners — 问题诊断扫描器
═══════════════════════════════
每个 Scanner 是一个可插拔的检测单元，接收项目路径，返回问题列表。

问题格式:
  {
    "type": "compile|lint|style|git|security|deprecation",
    "severity": "error|warning|info",
    "file": "相对路径",
    "line": int,
    "message": "问题描述",
    "suggestion": "修复建议",
    "scanner": "扫描器名称",
  }
"""

from dataclasses import dataclass, field, asdict
from typing import Optional


@dataclass
class Issue:
    """统一的问题表示"""

    type: str  # compile | lint | style | git | security | deprecation
    severity: str  # error | warning | info
    message: str  # 问题描述
    file: str = ""  # 相对路径
    line: int = 0  # 行号
    column: int = 0  # 列号
    suggestion: str = ""  # 修复建议
    scanner: str = ""  # 扫描器名称
    context: str = ""  # 上下文代码片段
    rule_id: str = ""  # 修复规则 ID

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ScanResult:
    """扫描结果"""

    issues: list[Issue] = field(default_factory=list)
    scanned_files: int = 0
    duration_ms: int = 0
    scanner_name: str = ""

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "warning")

    def merge(self, other: "ScanResult") -> "ScanResult":
        self.issues.extend(other.issues)
        self.scanned_files += other.scanned_files
        self.duration_ms += other.duration_ms
        return self


class BaseScanner:
    """扫描器基类"""

    name: str = "base"

    def scan(self, project_root: str, paths: Optional[list[str]] = None) -> ScanResult:
        raise NotImplementedError
