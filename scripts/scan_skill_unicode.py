#!/usr/bin/env python3
"""Scan Skill text for invisible instructions (Unicode Tag run / bidi / zero-width).

Why this exists: a Skill is model-visible input. A reviewed ``SKILL.md`` can
carry instructions nobody can see - the Unicode Tag block maps one-to-one onto
ASCII and renders as nothing, and bidi controls can reorder what the reviewer
reads. This is the offline half of the defence; ``core/skills/catalog.py``
strips the same codepoints at load time.

Usage:
    python scripts/scan_skill_unicode.py                        # default roots
    python scripts/scan_skill_unicode.py .deepcode/skills       # one tree
    python scripts/scan_skill_unicode.py --json out.json
    python scripts/scan_skill_unicode.py --min-severity high    # gate mode
    python scripts/scan_skill_unicode.py --warn-only            # never exit 1

Exit codes: 0 clean (or --warn-only), 1 high/critical found, 2 usage error.
Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.unicode_guard import (
    _SEVERITY_RANK,
    scan_text,
)

DEFAULT_ROOTS = (
    ROOT / ".deepcode" / "skills",
    ROOT / "core" / "skills" / "builtin",
)
TEXT_SUFFIXES = {".md", ".yaml", ".yml", ".txt", ".json"}


def iter_files(root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    if not root.is_dir():
        return []
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() in TEXT_SUFFIXES:
            files.append(path)
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "roots", nargs="*", help="files or directories (default: skill trees)"
    )
    ap.add_argument("--json", dest="json_out", help="write machine-readable findings")
    ap.add_argument(
        "--min-severity",
        default="high",
        choices=["info", "low", "medium", "high", "critical"],
        help="fail threshold (default high: Tag/bidi gate, zero-width only reported)",
    )
    ap.add_argument("--warn-only", action="store_true", help="report without failing")
    args = ap.parse_args(argv)

    roots = [Path(item) for item in (args.roots or DEFAULT_ROOTS)]
    threshold = _SEVERITY_RANK[args.min_severity]
    report = []
    worst = "info"
    counts: dict[str, int] = {}

    for root in roots:
        for path in iter_files(root):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                print(f"[skip] {path}: {exc}", file=sys.stderr)
                continue
            findings = scan_text(text)
            if not findings:
                continue
            for finding in findings:
                counts[finding.severity] = counts.get(finding.severity, 0) + 1
                if _SEVERITY_RANK[finding.severity] > _SEVERITY_RANK[worst]:
                    worst = finding.severity
                report.append({"file": str(path), **finding.as_dict()})
                decoded = f" -> {finding.decoded!r}" if finding.decoded else ""
                print(
                    f"{finding.severity.upper():<8} {path}:{finding.line}:{finding.column} "
                    f"{finding.category} {finding.codepoint} {finding.detail}{decoded}"
                )

    print(
        f"\n[scan] {len(report)} finding(s)"
        + (
            " | " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            if counts
            else ""
        )
        + f" | worst={worst}"
    )
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(
                {"roots": [str(r) for r in roots], "findings": report},
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
        print(f"[scan] json -> {args.json_out}")

    if args.warn_only:
        return 0
    if _SEVERITY_RANK[worst] >= threshold:
        print(f"[scan] FAIL: severity {worst} >= {args.min_severity}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
