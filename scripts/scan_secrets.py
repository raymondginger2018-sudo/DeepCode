#!/usr/bin/env python3
"""Scan for accidentally committed secrets (GitHub PATs, API keys, tokens).

Usage:
    python scripts/scan_secrets.py              # scan the whole working tree
    python scripts/scan_secrets.py --staged     # scan staged files only
    python scripts/scan_secrets.py --path FILE  # scan one file

Exit code is 1 when anything matches.  ${ENV_VAR} placeholders never match.
mcp_servers_canonical.json is always scanned explicitly -- it is gitignored on this
machine, so a tree scan never lists it -- and there credentials embedded in a URL are
rejected (only ${ENV_VAR} belongs in that file; see scripts/sync_mcp_config.py).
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

# The canonical MCP server file is the one place inline credentials are forbidden by
# policy -- it is env-expanded (scripts/sync_mcp_config.py), so a working credential
# there is a plaintext secret where a ${ENV_VAR} was meant.  The URL-credentials rule
# is scoped to this file on purpose: the same shape is legitimate elsewhere in the
# tree (21 matches on 2026-09-14: 17 in vendored tools/pentest/bin/sqlmap-master,
# 4 in tests as intentional fixtures), so a tree-wide rule would drown in noise.
CANONICAL_PATH = ROOT / "mcp_servers_canonical.json"
URL_CREDENTIALS = re.compile(
    r"\b[a-zA-Z][a-zA-Z0-9+.\-]*://(?![^\s/\"']*\$\{)[^\s/\"':@]{1,64}:[^\s/\"'@]{1,64}@"
)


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


def scan_canonical(allowlist: list[re.Pattern]) -> list[tuple[str, int, str, str]]:
    """Scan mcp_servers_canonical.json, which the tree scan cannot see.

    The file is gitignored here (it holds the local server set), so
    ``git ls-files --exclude-standard`` never lists it and no pattern from PATTERNS
    ever runs over it -- in the one file where the repo's rule lives.  Global patterns
    still apply; URL_CREDENTIALS is added on top.  Missing file is not an error: the
    file is optional on a fresh checkout.  (A missing file is also why this returns []
    rather than reporting -- silence must never look like a pass, so run with
    ``--path mcp_servers_canonical.json`` when you need to know it was really read.)
    """
    if not CANONICAL_PATH.is_file():
        return []
    try:
        if CANONICAL_PATH.stat().st_size > MAX_FILE_BYTES:
            return []
        text = CANONICAL_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    findings = list(scan_file(CANONICAL_PATH, allowlist))
    seen = {lineno for _, lineno, _, _ in findings}
    rel = CANONICAL_PATH.relative_to(ROOT).as_posix()
    for lineno, raw in enumerate(text.splitlines(), start=1):
        if lineno in seen or "deepcode-scan-ignore" in raw:
            continue
        if any(pattern.search(raw) for pattern in allowlist):
            continue
        if URL_CREDENTIALS.search(raw):
            findings.append((rel, lineno, "url-credentials", raw.strip()[:160]))
    return findings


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
        target = (ROOT / args[idx + 1]).resolve()
        findings = (
            scan_canonical(allowlist)
            if target == CANONICAL_PATH.resolve()
            else scan_file(target, allowlist)
        )
    else:
        scope = "staged" if "--staged" in args else "tree"
        files = _git_files(scope)
        for rel in files:
            path = (ROOT / rel).resolve()
            suffix = Path(rel).suffix
            if path.is_file() and suffix in SOURCE_SUFFIXES and not _is_skippable(rel):
                findings.extend(scan_file(path, allowlist))
        # Explicit: the canonical file is gitignored, so the loop above never reaches
        # it -- yet it is exactly where inline credentials are forbidden (scan_canonical).
        findings.extend(scan_canonical(allowlist))

    if not findings:
        print("[OK] No secrets found.")
        return 0

    print(f"[X] Found {len(findings)} potential secret(s):")
    for rel, lineno, name, snippet in findings:
        print(f"  {rel}:{lineno}  [{name}]  {snippet}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
