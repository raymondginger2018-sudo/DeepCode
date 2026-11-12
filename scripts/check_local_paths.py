#!/usr/bin/env python3
"""Refuse to commit this machine's local paths.

Why this exists. DEEPCODE is developed privately and contributes upstream
(see ``WORKLOG-20260819-pr186-claude-code-lessons.md``: PRs to HKUDS/DeepCode).
An absolute path from the developer's machine in a diff is not a credential,
but it is still information that should not travel: it names the user account,
the drive layout, and often the private project's internal directory names —
exactly the kind of detail that turns "someone uses this tool" into "this
specific person works on this specific private fork". The most useful thing
learned from the leaked Claude Code tree on this point is that a product needs
a deliberate mechanism for scrubbing its own internal traces before output
leaves the building; this is the small version of that.

It is a *hygiene* check, not a security boundary. It reads added lines only, so
it never blocks a commit for something already in history, and it is trivially
waivable by adding a justified pattern to the allowlist.

Usage:
    python scripts/check_local_paths.py --staged
    python scripts/check_local_paths.py path/to/file [...]
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST_PATH = REPO_ROOT / ".local-paths-allowlist"

# Patterns are deliberately about *this machine's* layout, not about absolute
# paths in general. A POSIX path like /home/user/... in a doc example is
# usually fine; a Windows user-profile path never is -- and note this comment
# cannot *show* one, because the guard reads its own future commits: an
# example naming the real account is precisely the leak it exists to stop.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "windows-user-profile",
        re.compile(r"[A-Za-z]:\\\\?Users\\\\?[^\\\s\"']+", re.IGNORECASE),
    ),
    (
        "workspace-root",
        re.compile(
            r"[A-Za-z]:\\\\?(?:deepcode|DS-HARNESS|deepcode-personal-bak)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "msys-workspace",
        # The lookbehind requires a boundary before the slash, so a URL path
        # segment does not match: the PyPI badge URL carries ``pypi/v/`` plus
        # ``deepcode-hku`` and reads as a mount point only when the slash is
        # taken out of context. A real msys path follows whitespace, a quote,
        # ``=`` or the line start and still matches; ``file://`` URLs also
        # still match, because there the drive segment is preceded by a plain
        # slash rather than a word character.
        re.compile(r"(?<![\w.])/[a-z]/(?:deepcode|DS-HARNESS)\b", re.IGNORECASE),
    ),
)

_ADDED = re.compile(r"^\+")


def _allowlist() -> tuple[str, ...]:
    """Lines in ``.local-paths-allowlist``; blank lines and ``#`` are ignored."""

    try:
        text = ALLOWLIST_PATH.read_text(encoding="utf-8")
    except OSError:
        return ()
    entries = []
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].strip()
        if stripped:
            entries.append(stripped)
    return tuple(entries)


def _is_allowlisted(path: str, entry: str) -> bool:
    """A path matches an entry exactly or as a directory prefix."""

    normalised = path.replace("\\", "/")
    candidate = entry.replace("\\", "/").rstrip("/")
    return normalised == candidate or normalised.startswith(candidate + "/")


def _staged_changed_lines() -> list[tuple[str, int, str]]:
    """(path, line-number, text) for every added line in the index."""

    try:
        diff = subprocess.run(
            ["git", "diff", "--cached", "--unified=0", "--no-color"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            # The diff carries file contents, and this repo holds UTF-8 Chinese
            # (and older GBK) text. ``text=True`` alone decodes with the locale
            # codepage -- cp936 here -- so the first commit touching Chinese
            # killed the hook with UnicodeDecodeError before it scanned
            # anything. Pin UTF-8 and never raise: the patterns this looks for
            # are ASCII, so replacement characters cost nothing.
            encoding="utf-8",
            errors="replace",
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []

    results: list[tuple[str, int, str]] = []
    current_path = ""
    line_no = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            current_path = raw[4:].strip()
            current_path = current_path.removeprefix("b/")
            continue
        if raw.startswith("@@"):
            match = re.search(r"\+(\d+)", raw)
            line_no = int(match.group(1)) if match else 0
            continue
        if _ADDED.match(raw) and not raw.startswith("+++"):
            results.append((current_path, line_no, raw[1:]))
            line_no += 1
    return results


def _lines_in_files(paths: list[str]) -> list[tuple[str, int, str]]:
    results: list[tuple[str, int, str]] = []
    for name in paths:
        try:
            text = Path(name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for index, line in enumerate(text.splitlines(), start=1):
            results.append((name, index, line))
    return results


def scan(lines: list[tuple[str, int, str]]) -> list[tuple[str, int, str, str]]:
    """Return ``(path, line, rule, snippet)`` for every finding."""

    allow = _allowlist()
    findings: list[tuple[str, int, str, str]] = []
    for path, line_no, text in lines:
        if any(_is_allowlisted(path, entry) for entry in allow):
            continue
        for rule, pattern in _PATTERNS:
            match = pattern.search(text)
            if match:
                findings.append((path, line_no, rule, match.group(0)))
                break
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--staged",
        action="store_true",
        help="scan added lines in the git index instead of named files",
    )
    parser.add_argument("paths", nargs="*", help="files to scan")
    args = parser.parse_args(argv)

    lines = _staged_changed_lines() if args.staged else _lines_in_files(args.paths)
    findings = scan(lines)

    if not findings:
        return 0

    print("Local machine paths found in this change:\n", file=sys.stderr)
    for path, line_no, rule, snippet in findings:
        print(f"  {path}:{line_no}  [{rule}]  {snippet}", file=sys.stderr)
    print(
        "\nThese name this machine's user account and drive layout, and they "
        "travel with the commit.\n"
        f"Replace them with a relative path or a placeholder, or add a "
        f"justified entry to {ALLOWLIST_PATH.name}.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
