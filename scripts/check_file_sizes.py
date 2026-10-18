#!/usr/bin/env python3
"""Guard against unbounded single-file growth (repo rule: keep files small).

Usage:
    python scripts/check_file_sizes.py                 # check (CI/pre-commit)
    python scripts/check_file_sizes.py --limit 1500    # custom threshold
    python scripts/check_file_sizes.py --write-allowlist  # refresh allowlist

Tracked Python files over ``--limit`` lines are reported.  Files listed in the
root ``.size-allowlist`` (known debt, see DEEPCODE review 2026-09-06) only
produce a warning; any *new* oversized file fails with exit code 1 so the debt
cannot grow silently.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST_PATH = ROOT / ".size-allowlist"
DEFAULT_LIMIT = 1200


def _tracked_python_files() -> list[str]:
    out = subprocess.run(
        [
            "git",
            "-C",
            str(ROOT),
            "-c",
            f"safe.directory={ROOT}",
            "ls-files",
            "-z",
            "*.py",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if out.returncode != 0:
        print(f"[X] git ls-files failed: {out.stderr.strip()}", file=sys.stderr)
        sys.exit(2)
    return [p for p in out.stdout.split("\0") if p]


def _count_lines(path: Path) -> int:
    try:
        return sum(1 for _ in path.open("r", encoding="utf-8", errors="replace"))
    except OSError:
        return 0


def _load_allowlist() -> set[str]:
    if not ALLOWLIST_PATH.is_file():
        return set()
    paths = set()
    for line in ALLOWLIST_PATH.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        path = stripped.split("#", 1)[0].strip()
        if path:
            paths.add(path)
    return paths


def main() -> int:
    args = sys.argv[1:]
    limit = DEFAULT_LIMIT
    if "--limit" in args:
        idx = args.index("--limit")
        try:
            limit = int(args[idx + 1])
        except (IndexError, ValueError):
            print("[X] --limit requires an integer", file=sys.stderr)
            return 2

    files = _tracked_python_files()
    allowlist = _load_allowlist()
    offenders = []
    for rel in files:
        path = ROOT / rel
        if not path.is_file():
            continue
        lines = _count_lines(path)
        if lines > limit:
            offenders.append((rel, lines))

    if "--write-allowlist" in args:
        offenders.sort(key=lambda item: item[1], reverse=True)
        ALLOWLIST_PATH.write_text(
            "# Known oversized files (repo debt). Remove a line once the file is\n"
            "# split below the limit. Regenerate with:\n"
            "#   python scripts/check_file_sizes.py --write-allowlist\n"
            + "".join(f"{rel}  # {lines}\n" for rel, lines in offenders),
            encoding="utf-8",
        )
        print(f"[OK] Wrote {len(offenders)} entries to .size-allowlist")
        return 0

    new_debt, known_debt = [], []
    for rel, lines in offenders:
        (known_debt if rel in allowlist else new_debt).append((rel, lines))

    if known_debt:
        print(f"[WARN] {len(known_debt)} known oversized file(s) (allowlisted):")
        for rel, lines in sorted(known_debt, key=lambda x: x[1], reverse=True):
            print(f"  {rel}: {lines} lines")
    if new_debt:
        print(f"[X] {len(new_debt)} NEW file(s) exceed {limit} lines:")
        for rel, lines in sorted(new_debt, key=lambda x: x[1], reverse=True):
            print(f"  {rel}: {lines} lines")
        return 1
    if not known_debt and not new_debt:
        print(f"[OK] No tracked Python file exceeds {limit} lines.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
