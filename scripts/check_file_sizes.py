#!/usr/bin/env python3
"""Guard against unbounded single-file growth (repo rule: keep files small).

Usage:
    python scripts/check_file_sizes.py                 # check (CI/pre-commit)
    python scripts/check_file_sizes.py --limit 1500    # custom threshold
    python scripts/check_file_sizes.py --write-allowlist  # refresh allowlist

Tracked Python files over ``--limit`` lines are reported.  Files listed in the
root ``.size-allowlist`` carry a fixed ceiling. A known-debt file at or below
that ceiling warns; a new oversized file or any growth beyond its recorded
ceiling fails. Unreadable tracked files also fail closed.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST_PATH = ROOT / ".size-allowlist"
DEFAULT_LIMIT = 1200
_ALLOWLIST_ENTRY = re.compile(
    r"^(?P<path>\S+)\s+#\s+(?P<ceiling>[1-9][0-9]*)(?P<note>.*)$"
)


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
    return sum(1 for _ in path.open("r", encoding="utf-8", errors="replace"))


def _load_allowlist() -> dict[str, tuple[int, str]]:
    if not ALLOWLIST_PATH.is_file():
        return {}
    entries: dict[str, tuple[int, str]] = {}
    lines = ALLOWLIST_PATH.read_text(encoding="utf-8").splitlines()
    for line_number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ALLOWLIST_ENTRY.fullmatch(stripped)
        if match is None:
            raise ValueError(
                f"{ALLOWLIST_PATH.name}:{line_number}: expected "
                "'<path>  # <maximum-lines> [note]'"
            )
        path = match.group("path")
        if path in entries:
            raise ValueError(
                f"{ALLOWLIST_PATH.name}:{line_number}: duplicate entry for {path}"
            )
        entries[path] = (
            int(match.group("ceiling")),
            match.group("note").strip(),
        )
    return entries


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
    try:
        allowlist = _load_allowlist()
    except (OSError, ValueError) as exc:
        print(f"[X] could not load {ALLOWLIST_PATH.name}: {exc}", file=sys.stderr)
        return 1

    offenders: list[tuple[str, int]] = []
    unreadable: list[tuple[str, str]] = []
    for rel in files:
        path = ROOT / rel
        try:
            lines = _count_lines(path)
        except OSError as exc:
            unreadable.append((rel, str(exc)))
            continue
        if lines > limit:
            offenders.append((rel, lines))

    if unreadable:
        print("[X] tracked Python files could not be read:", file=sys.stderr)
        for rel, error in unreadable:
            print(f"  {rel}: {error}", file=sys.stderr)

    if "--write-allowlist" in args:
        if unreadable:
            return 1
        offenders.sort(key=lambda item: item[1], reverse=True)
        rendered = [
            "# Known oversized files. The number after # is a fixed line ceiling.",
            "# Lower it or remove the entry when splitting a file. Deliberately",
            "# raising it requires this command and a reviewable diff.",
            "#   python scripts/check_file_sizes.py --write-allowlist",
        ]
        for rel, lines in offenders:
            note = allowlist.get(rel, (0, ""))[1]
            suffix = f" {note}" if note else ""
            rendered.append(f"{rel}  # {lines}{suffix}")
        try:
            ALLOWLIST_PATH.write_text("\n".join(rendered) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"[X] could not write {ALLOWLIST_PATH.name}: {exc}", file=sys.stderr)
            return 1
        print(f"[OK] Wrote {len(offenders)} entries to .size-allowlist")
        return 0

    new_debt: list[tuple[str, int]] = []
    known_debt: list[tuple[str, int, int]] = []
    growth: list[tuple[str, int, int]] = []
    for rel, lines in offenders:
        if rel not in allowlist:
            new_debt.append((rel, lines))
            continue
        ceiling = allowlist[rel][0]
        if lines > ceiling:
            growth.append((rel, lines, ceiling))
        else:
            known_debt.append((rel, lines, ceiling))

    if known_debt:
        print(f"[WARN] {len(known_debt)} known oversized file(s) (allowlisted):")
        for rel, lines, ceiling in sorted(
            known_debt, key=lambda item: item[1], reverse=True
        ):
            print(f"  {rel}: {lines} lines (ceiling {ceiling})")
    if growth:
        print("[X] allowlisted file(s) exceeded their recorded ceiling:")
        for rel, lines, ceiling in sorted(
            growth, key=lambda item: item[1], reverse=True
        ):
            print(f"  {rel}: {lines} lines > {ceiling}")
    if new_debt:
        print(f"[X] {len(new_debt)} NEW file(s) exceed {limit} lines:")
        for rel, lines in sorted(new_debt, key=lambda x: x[1], reverse=True):
            print(f"  {rel}: {lines} lines")
    if unreadable or growth or new_debt:
        return 1
    if not known_debt:
        print(f"[OK] No tracked Python file exceeds {limit} lines.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
