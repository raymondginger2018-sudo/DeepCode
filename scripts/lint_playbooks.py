#!/usr/bin/env python3
"""Lint bug-bounty playbooks against the 2026-12-01 contract.

Contract (see ``references/playbook-contract.md``):
  * frontmatter with playbook / class / sources / report_count / last_reviewed;
  * ``## 证据门`` and ``## 失效边界`` sections (number prefixes allowed);
  * ``playbook`` matches the file stem; sources non-empty; report_count an int.

Usage:
    python scripts/lint_playbooks.py                 # all playbooks
    python scripts/lint_playbooks.py --json out.json
    python scripts/lint_playbooks.py path/to/file.md # one file

Exit codes: 0 clean, 1 violations, 2 usage error. Stdlib only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ROOT = (
    ROOT / ".deepcode" / "skills" / "bug-bounty-omnibus" / "references" / "playbooks"
)
SKIP = {"00-index.md"}
REQUIRED = ("playbook", "class", "sources", "report_count", "last_reviewed")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HEADING_RE = re.compile(r"^##\s+(?:\d+\.\s*)?(.+?)\s*$", re.MULTILINE)


def _frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    import yaml

    try:
        data = yaml.safe_load(parts[1]) or {}
    except Exception as exc:  # noqa: BLE001 - reported as a violation
        return {"_error": str(exc)}, parts[2]
    return data if isinstance(data, dict) else {
        "_error": "frontmatter is not a mapping"
    }, parts[2]


def lint_file(path: Path) -> list[str]:
    problems: list[str] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    data, body = _frontmatter(text)
    if "_error" in data:
        return [f"frontmatter parse error: {data['_error']}"]
    if not data:
        return ["missing frontmatter block"]
    for key in REQUIRED:
        if key not in data:
            problems.append(f"frontmatter missing {key!r}")
    if data.get("playbook") and str(data["playbook"]) != path.stem:
        problems.append(
            f"playbook field {data['playbook']!r} != file stem {path.stem!r}"
        )
    sources = data.get("sources")
    if not isinstance(sources, list) or not sources:
        problems.append("sources must be a non-empty list")
    count = data.get("report_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        problems.append("report_count must be an integer >= 0")
    reviewed = data.get("last_reviewed")
    if isinstance(reviewed, dt.date):
        reviewed = reviewed.isoformat()
    if not isinstance(reviewed, str) or not DATE_RE.match(reviewed):
        problems.append("last_reviewed must be YYYY-MM-DD")
    headings = [match.group(1) for match in HEADING_RE.finditer(body)]
    if not any("证据门" in h for h in headings):
        problems.append("missing '## 证据门' section")
    if not any("失效边界" in h for h in headings):
        problems.append("missing '## 失效边界' section")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="*", help="files (default: every playbook)")
    ap.add_argument("--json", dest="json_out")
    args = ap.parse_args(argv)

    if args.files:
        targets = [Path(item) for item in args.files]
    else:
        targets = sorted(DEFAULT_ROOT.glob("*.md"))
        targets = [path for path in targets if path.name not in SKIP]

    report = {}
    failed = 0
    for path in targets:
        problems = lint_file(path)
        if problems:
            failed += 1
            report[str(path)] = problems
            print(f"[FAIL] {path}")
            for problem in problems:
                print(f"       - {problem}")
        else:
            print(f"[ok]   {path}")

    print(f"\n[lint] {len(targets) - failed}/{len(targets)} playbooks pass")
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
