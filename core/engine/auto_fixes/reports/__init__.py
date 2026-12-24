"""
Reports — 修复报告输出
════════════════════════
"""

from datetime import datetime
from pathlib import Path
from typing import Optional


def generate_report(
    scan_issues: list[dict],
    fix_actions: list[dict],
    fix_results: list[dict],
    project_root: str,
    duration_ms: int,
    output_path: Optional[str] = None,
) -> str:
    """生成 Markdown 格式的修复报告"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_issues = len(scan_issues)
    total_fixes = len(fix_actions)
    successful = sum(1 for r in fix_results if r.get("success"))
    failed = sum(1 for r in fix_results if not r.get("success"))

    report_lines = [
        "# Auto-Fixes 修复报告",
        "",
        f"**时间**: {now}",
        f"**项目**: `{project_root}`",
        f"**扫描耗时**: {duration_ms}ms",
        "",
        "## 摘要",
        "",
        "| 指标 | 数值 |",
        "|:-----|:-----|",
        f"| 发现问题 | {total_issues} |",
        f"| 可修复 | {total_fixes} |",
        f"| 成功修复 | {successful} |",
        f"| 修复失败 | {failed} |",
        "",
    ]

    if scan_issues:
        report_lines.extend(
            [
                "## 发现的问题",
                "",
                "| # | 严重度 | 文件 | 行号 | 描述 |",
                "|---|:------:|:----|:----:|:-----|",
            ]
        )
        for i, issue in enumerate(scan_issues, 1):
            report_lines.append(
                f"| {i} | {_sev_icon(issue.get('severity', ''))} "
                f"| `{issue.get('file', '')}` | {issue.get('line', 0)} "
                f"| {issue.get('message', '')} |"
            )

    if fix_results:
        report_lines.extend(
            [
                "",
                "## 修复详情",
                "",
                "| # | 文件 | 修复规则 | 状态 |",
                "|---|:----|:---------|:----:|",
            ]
        )
        for i, r in enumerate(fix_results, 1):
            status = "✅" if r.get("success") else "❌"
            status += f" ({r.get('error', '')})" if r.get("error") else ""
            report_lines.append(
                f"| {i} | `{r.get('file', '')}` | `{r.get('rule_id', '')}` | {status} |"
            )

    report = "\n".join(report_lines)

    if output_path:
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(report, encoding="utf-8")
        print(f"[auto_fixes] 报告已保存: {output_path}")

    return report


def _sev_icon(severity: str) -> str:
    icons = {"error": "🔴", "warning": "🟡", "info": "🔵"}
    return icons.get(severity, "⚪")
