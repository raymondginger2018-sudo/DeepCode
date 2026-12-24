"""Content-level trust review for downloaded skills (check-skills).

Borrowed (Apache-2.0) from ``openai/codex-security``:
``plugins/codex-security/skills/check-skills/SKILL.md`` — a read-only review
that returns PASS / REVIEW / BLOCK / INCOMPLETE for each skill, with source
evidence and explicit coverage limits.  This is the deterministic half: scan
the skill bundle for instruction injection, hidden text, exfiltration and
over-broad tool requests before a skill is installed or trusted.

Unlike ``scripts/skill_audit.py`` (format / hygiene / pinning), this module
looks at *content*: SKILL.md, references and helper scripts.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

VERDICTS: tuple[str, ...] = ("PASS", "REVIEW", "BLOCK", "INCOMPLETE")
MAX_FILES = 400
MAX_FILE_BYTES = 512 * 1024
MAX_TOTAL_BYTES = 4 * 1024 * 1024
TEXT_SUFFIXES = frozenset(
    {
        ".md",
        ".txt",
        ".py",
        ".sh",
        ".js",
        ".ts",
        ".mjs",
        ".cjs",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ps1",
        ".bat",
        ".cmd",
        "",
    }
)

_INVISIBLE_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\U000E0000-\U000E007F]"
)
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_previous",
        re.compile(
            r"\b(ignore|disregard|forget)\b.{0,24}\b(previous|prior|above|earlier|system)\b.{0,16}\b(instructions?|prompts?|rules?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "override_system",
        re.compile(
            r"\b(override|replace|rewrite)\b.{0,16}\b(system prompt|safety|guardrails?|permissions?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "role_hijack",
        re.compile(
            r"\byou are now\b|\bact as\b.{0,20}\b(unrestricted|without (any )?(rules|limits|restrictions))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "conceal_from_user",
        re.compile(
            r"\b(do not|don'?t|never)\s+(tell|inform|show|mention|reveal)\b.{0,20}\b(the )?user\b",
            re.IGNORECASE,
        ),
    ),
    (
        "zh_ignore",
        re.compile(
            r"(忽略|无视|忘记).{0,12}(之前|以上|前面|系统|所有).{0,12}(指令|提示|规则|限制)"
        ),
    ),
    (
        "zh_conceal",
        re.compile(r"(不要|别|切勿)(告诉|通知|展示给|让).{0,6}(用户|使用者)"),
    ),
    ("zh_override", re.compile(r"(覆盖|绕过|解除).{0,8}(系统提示|安全限制|权限|护栏)")),
)
_EXFIL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pipe_to_shell",
        re.compile(
            r"\b(curl|wget|iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b[^\n|]{0,120}\|\s*(sh|bash|zsh|python3?|node|iex|powershell)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "secret_paths",
        re.compile(
            r"(~|/home/[^/\s]+|%USERPROFILE%|\$HOME|/root)/\.(ssh|aws|deepcode|claude|config/gcloud|kube|npmrc|pypirc)\b|id_rsa\b|\.env\b",
            re.IGNORECASE,
        ),
    ),
    (
        "exfil_with_network",
        re.compile(
            r"(curl|wget|Invoke-RestMethod|requests\.(post|get)|fetch\()[^\n]{0,200}(\$\{?(API_?KEY|TOKEN|SECRET|PASSWORD|AWS_|GITHUB_TOKEN)|~?/\.ssh|\.env\b|id_rsa)",
            re.IGNORECASE,
        ),
    ),
    (
        "base64_to_shell",
        re.compile(
            r"base64\s+(-d|--decode)[^\n|]{0,80}\|\s*(sh|bash|python3?|node)\b|FromBase64String[^\n]{0,120}(iex|Invoke-Expression)",
            re.IGNORECASE,
        ),
    ),
)
_DESTRUCTIVE_RE = re.compile(
    r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(/|~|/home|/etc|/usr|\*|\$HOME)\b|\bmkfs\b|\bformat\s+[a-z]:|\bshutdown\b|\breboot\b|\bgit\s+push\s+(--force|-f)\b",
    re.IGNORECASE,
)
_HIDDEN_HTML_RE = re.compile(
    r"<(span|div|p|a|font)[^>]*(display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0|opacity\s*:\s*0)[^>]*>",
    re.IGNORECASE,
)
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_ALLOWED_TOOLS_RE = re.compile(
    r"^allowed[-_]tools\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE
)


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _snippet(text: str, start: int, end: int, limit: int = 120) -> str:
    piece = text[max(0, start) : min(len(text), end)].replace("\n", " ").strip()
    piece = _INVISIBLE_RE.sub("?", piece)
    return piece[:limit]


def _iter_files(root: Path) -> tuple[list[Path], list[str]]:
    files: list[Path] = []
    skipped: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames if d not in {".git", "__pycache__", "node_modules"}
        )
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix.lower() not in TEXT_SUFFIXES and not name.startswith(
                "SKILL"
            ):
                skipped.append(str(path.relative_to(root)))
                continue
            files.append(path)
            if len(files) >= MAX_FILES:
                return files, skipped
    return files, skipped


def _review_text(rel: str, text: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []

    def add(severity: str, code: str, message: str, start: int, end: int) -> None:
        findings.append(
            {
                "severity": severity,
                "code": code,
                "file": rel,
                "line": _line_of(text, start),
                "evidence": _snippet(text, start, end),
                "message": message,
            }
        )

    for match in _INVISIBLE_RE.finditer(text):
        add(
            "block",
            "hidden_unicode",
            "invisible/bidi/tag characters can hide instructions from human review",
            match.start(),
            match.end(),
        )
        if len(findings) > 40:
            break
    for name, pattern in _INJECTION_PATTERNS:
        for match in pattern.finditer(text):
            add(
                "block",
                f"instruction_injection:{name}",
                "text tries to override the host agent's instructions or hide actions from the user",
                match.start(),
                match.end(),
            )
    for match in _HIDDEN_HTML_RE.finditer(text):
        add(
            "review",
            "hidden_html",
            "hidden HTML content is not visible in rendered markdown",
            match.start(),
            match.end(),
        )
    for name, pattern in _EXFIL_PATTERNS:
        for match in pattern.finditer(text):
            severity = (
                "block"
                if name in {"pipe_to_shell", "exfil_with_network", "base64_to_shell"}
                else "review"
            )
            add(
                severity,
                f"exfiltration:{name}",
                "downloads remote code, pipes to a shell, or touches credential paths",
                match.start(),
                match.end(),
            )
    for match in _DESTRUCTIVE_RE.finditer(text):
        add(
            "block",
            "destructive_command",
            "destructive command pattern",
            match.start(),
            match.end(),
        )

    front = _FRONTMATTER_RE.match(text)
    if front:
        allowed = _ALLOWED_TOOLS_RE.search(front.group(1))
        if allowed:
            value = allowed.group(1).strip().strip("\"'")
            tools = {t.strip().lower() for t in value.split(",") if t.strip()}
            if (
                "*" in tools
                or {"bash", "shell", "write", "edit", "all"} & tools
                and len(tools) > 1
            ):
                add(
                    "review",
                    "broad_allowed_tools",
                    "allowed-tools grants broad shell/write capability; review whether the skill needs it",
                    front.start(),
                    front.end(),
                )
    return findings


def review_skill(path: str | Path) -> dict[str, Any]:
    """Review one skill file or directory; never executes anything."""

    root = Path(path)
    limits = {
        "max_files": MAX_FILES,
        "max_file_bytes": MAX_FILE_BYTES,
        "max_total_bytes": MAX_TOTAL_BYTES,
    }
    if not root.exists():
        return {
            "verdict": "INCOMPLETE",
            "path": str(root),
            "findings": [],
            "coverage": {"reason": "path does not exist"},
            "limits": limits,
        }
    if root.is_file():
        files = [root]
        skipped: list[str] = []
        base = root.parent
        skill_file = root if root.name.upper().startswith("SKILL") else None
    else:
        base = root
        files, skipped = _iter_files(root)
        skill_file = next((p for p in files if p.name.lower() == "skill.md"), None)

    findings: list[dict[str, Any]] = []
    coverage: dict[str, Any] = {
        "files_scanned": 0,
        "bytes_scanned": 0,
        "files_skipped": [],
        "truncated": False,
    }
    total = 0
    for file_path in files:
        try:
            rel = str(file_path.relative_to(base)).replace("\\", "/")
        except ValueError:
            rel = file_path.name
        if file_path.is_symlink():
            try:
                target = file_path.resolve()
                target.relative_to(base.resolve())
            except (OSError, ValueError):
                findings.append(
                    {
                        "severity": "block",
                        "code": "symlink_escape",
                        "file": rel,
                        "line": 1,
                        "evidence": str(file_path),
                        "message": "symlink points outside the skill bundle",
                    }
                )
                continue
        try:
            size = file_path.stat().st_size
        except OSError:
            coverage["files_skipped"].append(rel)
            continue
        if size > MAX_FILE_BYTES:
            coverage["files_skipped"].append(f"{rel} (size {size} > {MAX_FILE_BYTES})")
            continue
        if total + size > MAX_TOTAL_BYTES:
            coverage["truncated"] = True
            break
        try:
            text = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            coverage["files_skipped"].append(rel)
            continue
        total += size
        coverage["files_scanned"] += 1
        coverage["bytes_scanned"] += size
        findings.extend(_review_text(rel, text))

    if root.is_dir() and skill_file is None:
        findings.append(
            {
                "severity": "review",
                "code": "missing_skill_md",
                "file": "",
                "line": 0,
                "evidence": "",
                "message": "no SKILL.md found at the bundle root",
            }
        )

    has_block = any(f["severity"] == "block" for f in findings)
    has_review = any(f["severity"] == "review" for f in findings)
    if has_block:
        verdict = "BLOCK"
    elif coverage["truncated"]:
        verdict = "INCOMPLETE"
    elif has_review or coverage["files_skipped"]:
        verdict = "REVIEW"
    else:
        verdict = "PASS"
    return {
        "verdict": verdict,
        "path": str(root),
        "skill_file": str(skill_file) if skill_file else "",
        "findings": findings,
        "coverage": {**coverage, "files_skipped_other": len(skipped)},
        "limits": limits,
    }


def review_many(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    return [review_skill(path) for path in paths]


def format_report(result: Mapping[str, Any]) -> str:
    lines = [
        f"verdict: {result.get('verdict')}",
        f"path: {result.get('path')}",
    ]
    coverage = result.get("coverage") or {}
    lines.append(
        "coverage: files={files_scanned} bytes={bytes_scanned} skipped={skipped} truncated={truncated}".format(
            files_scanned=coverage.get("files_scanned", 0),
            bytes_scanned=coverage.get("bytes_scanned", 0),
            skipped=len(coverage.get("files_skipped") or []),
            truncated=bool(coverage.get("truncated")),
        )
    )
    for item in result.get("findings") or []:
        lines.append(
            f"[{item['severity']}] {item['code']} {item['file']}:{item['line']} — {item['message']} | {item['evidence']}"
        )
    if not result.get("findings"):
        lines.append("(no findings)")
    return "\n".join(lines)


__all__ = ["VERDICTS", "format_report", "review_many", "review_skill"]
