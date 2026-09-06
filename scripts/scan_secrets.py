#!/usr/bin/env python3
"""Scan for accidentally committed secrets (GitHub PATs, API keys, tokens).

Usage:
    python scripts/scan_secrets.py              # scan the whole working tree
    python scripts/scan_secrets.py --staged     # scan staged files only
    python scripts/scan_secrets.py --path FILE  # scan one file

Exit code is 1 when anything matches.  ${ENV_VAR} placeholders never match.
Lines may opt out with a trailing comment:  # deepcode-scan-ignore
An optional .secrets-allowlist file (one regex per line) is honoured.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# High-signal secret shapes.  Deliberately narrow to avoid false positives on
# test fixtures or ordinary identifiers.
PATTERNS = [
    ("github-pat", re.compile(r"\bghp_[A-Za-z0-9]{36}\b")),
    ("github-fine-grained", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{20,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b")),
    ("private-key", re.compile(r"^-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    (
        "generic-assignment",
        re.compile(
            r"\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|passwd|password|token)"
            r"\s*[=:]\s*['\"][A-Za-z0-9_\-]{16,}['\"]"
        ),
    ),
]

# Directories never worth scanning (huge toolchains / vendored deps).
SKIP_DIR_PARTS = {
    ".git",
    ".venv",
    ".dsh",
    ".tmp",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "site-packages",
}

# Tracked file suffixes that count as source for a full-tree scan.
SOURCE_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".json", ".yaml", ".yml", ".toml", ".sh", ".ps1", ".md"}
MAX_FILE_BYTES = 2 * 1024 * 1024


def _load_allowlist() -> list[re.Pattern]:
    path = ROOT / ".secrets-allowlist"
    if not path.is_file():
        return []
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            out.append(re.compile(line))
    return out


def _is_skippable(rel: str) -> bool:
    parts = set(rel.replace("\\", "/").split("/"))
    return bool(parts & SKIP_DIR_PARTS)


def scan_lines(text: str, allowlist: list[re.Pattern]) -> list[tuple[int, str, str]]:
    findings = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        if "deepcode-scan-ignore" in raw:
            continue
        if any(p.search(raw) for p in allowlist):
            continue
        for name, pattern in PATTERNS:
            if pattern.search(raw):
                findings.append((lineno, name, raw.strip()[:160]))
                break
    return findings


def scan_file(path: Path, allowlist: list[re.Pattern]) -> list[tuple[str, int, str, str]]:
    rel = path.relative_to(ROOT).as_posix()
    if _is_skippable(rel):
        return []
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return []
    except OSError:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [
        (rel, lineno, name, snippet)
        for lineno, name, snippet in scan_lines(text, allowlist)
    ]


def _git_files(scope: str) -> list[str]:
    cmd = ["git", "-C", str(ROOT), "-c", f"safe.directory={ROOT}"]
    if scope == "staged":
        cmd += ["diff", "--cached", "--name-only", "-z"]
    else:
        cmd += ["ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    out = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if out.returncode != 0:
        print(f"[X] git command failed: {out.stderr.strip()}", file=sys.stderr)
        sys.exit(2)
    return [p for p in out.stdout.split("\0") if p]


def main() -> int:
    args = sys.argv[1:]
    allowlist = _load_allowlist()
    findings: list[tuple[str, int, str, str]] = []

    if "--path" in args:
        idx = args.index("--path")
        if idx + 1 >= len(args):
            print("[X] --path requires a file argument", file=sys.stderr)
            return 2
        findings = scan_file((ROOT / args[idx + 1]).resolve(), allowlist)
    else:
        scope = "staged" if "--staged" in args else "tree"
        files = _git_files(scope)
        for rel in files:
            path = (ROOT / rel).resolve()
            suffix = Path(rel).suffix
            if path.is_file() and suffix in SOURCE_SUFFIXES and not _is_skippable(rel):
                findings.extend(scan_file(path, allowlist))

    if not findings:
        print("[OK] No secrets found.")
        return 0

    print(f"[X] Found {len(findings)} potential secret(s):")
    for rel, lineno, name, snippet in findings:
        print(f"  {rel}:{lineno}  [{name}]  {snippet}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
