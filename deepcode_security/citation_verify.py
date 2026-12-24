"""Mechanical verification of LLM-reported ``path:line[:symbol]`` citations.

Borrowed from Mantis ``research_tools.py``: validate every claimed location
against disk before it enters a report — file exists, line is within EOF, and
the named symbol (if any) appears on or near the cited line.  Problems are
capped and symlinked/oversized/unreadable files are unverifiable rather than
counted as false.  Also exports per-role write permissions (separation of
duties): only certain stages may report findings.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

MAX_CITATION_PROBLEMS = 5
MAX_CITATION_CHECK_BYTES = 8 * 1024 * 1024

_LINE_ONLY_RE = re.compile(r"^(?P<path>[^\s:]+):(?P<line>\d+)$")
_LINE_SYM_RE = re.compile(
    r"^(?P<path>[^\s:]+):(?P<line>\d+)(?::(?P<symbol>[A-Za-z_][A-Za-z0-9_.]*))?$"
)

# Stages allowed to write findings.  Mutating/planner stages may not.
FINDING_WRITER_STAGES = frozenset(
    {"researcher", "explorer", "hunter", "reviewer", "verifier"}
)
NON_WRITER_STAGES = frozenset(
    {"planner", "reproducer", "patcher", "reporter", "reflector", "critic"}
)


def parse_citation(locator: str) -> dict[str, Any] | None:
    """Parse ``path:line`` or ``path:line:symbol``; None if malformed."""

    text = (locator or "").strip().strip("`")
    match = _LINE_SYM_RE.match(text)
    if not match:
        return None
    return {
        "path": match.group("path"),
        "line": int(match.group("line")),
        "symbol": match.group("symbol") or "",
    }


def _verifiable_file(root: Path, rel: str) -> tuple[Path | None, str]:
    candidate = (root / rel).resolve() if not os.path.isabs(rel) else Path(rel)
    try:
        resolved_root = root.resolve()
        candidate.relative_to(resolved_root)
    except ValueError:
        return None, "outside_root"
    try:
        if candidate.is_symlink():
            return None, "symlink"
        if not candidate.is_file():
            return None, "missing"
        if candidate.stat().st_size > MAX_CITATION_CHECK_BYTES:
            return None, "oversized"
    except OSError:
        return None, "unreadable"
    return candidate, "ok"


def check_citations(
    locators: Iterable[str],
    repo_root: str | os.PathLike[str],
    *,
    max_problems: int = MAX_CITATION_PROBLEMS,
) -> dict[str, Any]:
    """Return ``{ok, checked, problems, unverifiable, truncated}``."""

    root = Path(repo_root)
    problems: list[dict[str, Any]] = []
    unverifiable: list[dict[str, Any]] = []
    checked = 0
    for raw in locators:
        parsed = parse_citation(raw)
        if parsed is None:
            problems.append({"locator": raw, "reason": "malformed"})
            continue
        checked += 1
        target, status = _verifiable_file(root, parsed["path"])
        if target is None:
            if status in {"symlink", "oversized", "unreadable"}:
                unverifiable.append({"locator": raw, "reason": status})
            else:
                problems.append({"locator": raw, "reason": status})
            continue
        try:
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            unverifiable.append({"locator": raw, "reason": "unreadable"})
            continue
        if parsed["line"] < 1 or parsed["line"] > len(lines):
            problems.append(
                {
                    "locator": raw,
                    "reason": f"line {parsed['line']} past EOF ({len(lines)})",
                }
            )
            continue
        symbol = parsed["symbol"]
        if symbol:
            lo = max(0, parsed["line"] - 3)
            hi = min(len(lines), parsed["line"] + 2)
            window = "\n".join(lines[lo:hi])
            if symbol not in window:
                problems.append({"locator": raw, "reason": f"symbol {symbol} absent"})
        if len(problems) >= max_problems:
            break
    return {
        "ok": not problems,
        "checked": checked,
        "problems": problems,
        "unverifiable": unverifiable,
        "truncated": len(problems) >= max_problems,
    }


def check_finding_citations(
    finding: dict[str, Any],
    repo_root: str | os.PathLike[str],
) -> dict[str, Any]:
    """Validate ``code_paths`` / ``trace`` entries of a finding record."""

    locators: list[str] = []
    for item in finding.get("code_paths", []) or []:
        if isinstance(item, str):
            locators.append(item)
        elif isinstance(item, dict) and item.get("file"):
            line = item.get("line", 1)
            locators.append(f"{item['file']}:{line}")
    for step in finding.get("trace", []) or []:
        if isinstance(step, dict) and step.get("file"):
            locators.append(f"{step['file']}:{step.get('line', 1)}")
    return check_citations(locators, repo_root)


def may_report_findings(stage: str) -> bool:
    """Separation of duties: only writer stages may call report_findings."""

    return str(stage or "").strip().lower() in FINDING_WRITER_STAGES


def stage_violation(stage: str) -> str | None:
    if str(stage or "").strip().lower() in NON_WRITER_STAGES:
        return f"stage '{stage}' is not permitted to write findings (INV-2 separation of duties)"
    if not may_report_findings(stage):
        return f"stage '{stage}' is not a finding writer"
    return None


def summarize(result: dict[str, Any]) -> str:
    problems = result.get("problems", [])
    shown = "; ".join(f"{p.get('locator')} ({p.get('reason')})" for p in problems)
    extra = max(0, len(problems) - MAX_CITATION_PROBLEMS)
    if extra:
        shown += f" (+{extra} more)"
    return shown
