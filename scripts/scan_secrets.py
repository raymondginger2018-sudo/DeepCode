#!/usr/bin/env python3
"""Scan for accidentally committed secrets (GitHub PATs, API keys, tokens).

Usage:
    python scripts/scan_secrets.py                # scan the whole working tree
    python scripts/scan_secrets.py --staged       # scan staged files only
    python scripts/scan_secrets.py --path FILE    # scan one file
    python scripts/scan_secrets.py --fail-on high # fail only on high-confidence hits

Exit code is 1 when anything matches.  With ``--fail-on high`` the run fails only
on high-confidence matches (vendor-token shapes, JWT, PEM headers); heuristic
generic-assignment matches are still printed but tolerated.  ${ENV_VAR} placeholders never match.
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
# test fixtures or ordinary identifiers.  Order matters: scan_lines stops at the
# first hit, so anthropic-admin-key must precede anthropic-key (its shape also
# matches the looser rule; the full-shape name must win).
PATTERNS = [
    ("github-pat", re.compile(r"\bghp_[A-Za-z0-9]{36}\b")),
    ("github-fine-grained", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    (
        "anthropic-admin-key",
        re.compile(r"\bsk-ant-admin01-[A-Za-z0-9_\-]{80,}AA(?![A-Za-z0-9_\-])"),
    ),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{20,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b")),
    (
        "jwt",
        re.compile(
            r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}"
            r"\.[A-Za-z0-9_\-]{8,}(?![A-Za-z0-9_\-])"
        ),
    ),
    ("private-key", re.compile(r"^-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    (
        "generic-assignment",
        re.compile(
            r"\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|passwd|password|token)"
            r"\s*[=:]\s*['\"][A-Za-z0-9_\-]{16,}['\"]"
        ),
    ),
]


def _combine(patterns: list[re.Pattern]) -> re.Pattern | None:
    """Union of patterns as ONE regex, for boolean pre-filtering only.

    Returns ``None`` (empty input, duplicate group names, inline global flags
    like ``(?i)`` that are illegal inside a group on py3.11+) meaning "cannot
    combine"; callers then fall back to per-pattern matching -- always correct,
    just slower.  Attribution never uses the union: it stays on the ordered
    PATTERNS loop, so leftmost-alternation ordering cannot change which rule
    name wins.
    """
    if not patterns:
        return None
    try:
        return re.compile("|".join(f"(?:{p.pattern})" for p in patterns))
    except re.error:
        return None


# 2026-11-10 profile: re.Pattern.search was 27.35M calls / 7.76s of an 11.0s
# run because every line ran len(allowlist)+len(PATTERNS) separate searches.
# One union pass per line replaces all of them; the union is only a filter --
# rule attribution still walks PATTERNS below, so hit names are unchanged.
COMBINED_PATTERNS: re.Pattern | None = _combine([p for _, p in PATTERNS])

# Match-confidence tiers (claude.exe secret-registry alignment, 2026-10-14).
#   high   = exact vendor/token shape (prefix + fixed or tailed body): a hit is a
#            real credential almost by construction.
#   normal = heuristic shapes (key/value assignment) where prose or fixtures can
#            collide.
# The default exit contract is unchanged -- ANY finding fails.  ``--fail-on high``
# narrows the gate to high-confidence findings only (the two baseline
# generic-assignment fixture hits in BrowserSkill-main are the motivating case).
CONFIDENCE: dict[str, str] = {
    "anthropic-admin-key": "high",  # full shape …{80,}AA (report §8.2 confidence:high)
    "github-pat": "high",
    "github-fine-grained": "high",
    "openai-key": "high",
    "anthropic-key": "high",
    "aws-access-key": "high",
    "slack-token": "high",
    "google-api-key": "high",
    "jwt": "high",
    "private-key": "high",
    "url-credentials": "high",  # scoped to mcp_servers_canonical.json (scan_canonical)
    "generic-assignment": "normal",
}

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
SOURCE_SUFFIXES = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".sh",
    ".ps1",
    ".md",
}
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


def scan_lines(
    text: str,
    allowlist: list[re.Pattern],
    allow_union: re.Pattern | None = None,
) -> list[tuple[int, str, str]]:
    """Return (lineno, rule name, line preview) for each suspicious line.

    ``allow_union`` is the pre-compiled union of ``allowlist`` (``_combine``);
    when given it replaces the per-line ``any(...)`` loop, and ``None`` keeps
    that loop -- identical semantics either way.
    """
    findings = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        if "deepcode-scan-ignore" in raw:
            continue
        if allow_union is not None:
            if allow_union.search(raw):
                continue
        elif any(p.search(raw) for p in allowlist):
            continue
        # Boolean pre-filter: the union matched => the ordered loop below
        # always hits; no union match => no PATTERNS entry matches (same set).
        if COMBINED_PATTERNS is not None and not COMBINED_PATTERNS.search(raw):
            continue
        for name, pattern in PATTERNS:
            if pattern.search(raw):
                findings.append((lineno, name, raw.strip()[:160]))
                break
    return findings


def scan_file(
    path: Path,
    allowlist: list[re.Pattern],
    allow_union: re.Pattern | None = None,
) -> list[tuple[str, int, str, str]]:
    try:
        rel = path.relative_to(ROOT).as_posix()
    except ValueError:
        # --path accepts files outside the repo (P1a regression, 2026-10-14):
        # relative_to raised and crashed main(); fall back to the absolute path.
        rel = path.as_posix()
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
        for lineno, name, snippet in scan_lines(text, allowlist, allow_union)
    ]


def scan_canonical(
    allowlist: list[re.Pattern],
    allow_union: re.Pattern | None = None,
) -> list[tuple[str, int, str, str]]:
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

    findings = list(scan_file(CANONICAL_PATH, allowlist, allow_union))
    seen = {lineno for _, lineno, _, _ in findings}
    rel = CANONICAL_PATH.relative_to(ROOT).as_posix()
    for lineno, raw in enumerate(text.splitlines(), start=1):
        if lineno in seen or "deepcode-scan-ignore" in raw:
            continue
        if allow_union is not None:
            if allow_union.search(raw):
                continue
        elif any(pattern.search(raw) for pattern in allowlist):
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
    # Union compiled once for the whole run (None => per-line any() fallback).
    allow_union = _combine(allowlist)
    findings: list[tuple[str, int, str, str]] = []

    # --fail-on high: fail only on high-confidence findings (vendor tokens, JWT,
    # PEM); heuristic generic-assignment hits are still printed but tolerated.
    # Default (no flag) keeps the old contract: any finding fails the run.
    fail_on = "any"
    if "--fail-on" in args:
        idx = args.index("--fail-on")
        if idx + 1 >= len(args) or args[idx + 1] not in ("any", "high"):
            print("[X] --fail-on requires 'any' or 'high'", file=sys.stderr)
            return 2
        fail_on = args[idx + 1]

    if "--path" in args:
        idx = args.index("--path")
        if idx + 1 >= len(args):
            print("[X] --path requires a file argument", file=sys.stderr)
            return 2
        target = (ROOT / args[idx + 1]).resolve()
        findings = (
            scan_canonical(allowlist, allow_union)
            if target == CANONICAL_PATH.resolve()
            else scan_file(target, allowlist, allow_union)
        )
    else:
        scope = "staged" if "--staged" in args else "tree"
        files = _git_files(scope)
        for rel in files:
            # ROOT is already resolve()d at import (L27) and rel is a git
            # ls-files path (no ".."), so a second resolve() only re-walked
            # every component on Windows (nt._getfinalpathname: ~51K calls /
            # 2.5s of the 2026-11-10 profile).  Plain join is the same path;
            # open()/stat() below follow symlinks anyway.
            path = ROOT / rel
            suffix = Path(rel).suffix
            if path.is_file() and suffix in SOURCE_SUFFIXES and not _is_skippable(rel):
                findings.extend(scan_file(path, allowlist, allow_union))
        # Explicit: the canonical file is gitignored, so the loop above never reaches
        # it -- yet it is exactly where inline credentials are forbidden (scan_canonical).
        findings.extend(scan_canonical(allowlist, allow_union))

    if not findings:
        print("[OK] No secrets found.")
        return 0

    print(f"[X] Found {len(findings)} potential secret(s):")
    for rel, lineno, name, snippet in findings:
        conf = CONFIDENCE.get(name, "normal")
        print(f"  {rel}:{lineno}  [{name}] ({conf})  {snippet}")
    if fail_on == "high":
        high = [f for f in findings if CONFIDENCE.get(f[2], "normal") == "high"]
        if not high:
            print(
                f"[!] {len(findings)} normal-confidence hit(s) tolerated by --fail-on high."
            )
            return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
