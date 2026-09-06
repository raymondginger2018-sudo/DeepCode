#!/usr/bin/env python3
"""Audit skill directories for SKILL.md hygiene (front-matter + duplicates).

Usage:
    python scripts/skill_audit.py             # text report
    python scripts/skill_audit.py --json      # machine-readable report

A "skill" is a directory containing a SKILL.md.  The audit reports:
  - skill dirs missing SKILL.md
  - SKILL.md files missing YAML front-matter (name / description)
  - duplicate skill names across the scanned roots
Roots scanned by default: .deepcode/skills (project) and core/skills/builtin.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ROOTS = [ROOT / ".deepcode" / "skills", ROOT / "core" / "skills" / "builtin"]
FRONT_MATTER_REQUIRED = ("name", "description")


def _parse_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    meta: dict[str, str] = {}
    for raw in text[3:end].splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip().strip("\"'")
    return meta


def audit_root(root: Path) -> dict:
    result = {"root": str(root.relative_to(ROOT)), "skills": [], "missing_skill_md": []}
    if not root.is_dir():
        return result
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            result["missing_skill_md"].append(child.name)
            continue
        text = skill_md.read_text(encoding="utf-8", errors="replace")
        meta = _parse_frontmatter(text)
        missing = [f for f in FRONT_MATTER_REQUIRED if not meta.get(f)]
        result["skills"].append(
            {
                "name": meta.get("name") or child.name,
                "path": child.relative_to(ROOT).as_posix(),
                "missing": missing,
            }
        )
    return result


def main() -> int:
    want_json = "--json" in sys.argv
    roots = [r for r in DEFAULT_ROOTS if r.is_dir()]
    reports = [audit_root(root) for root in roots]

    names: dict[str, list[str]] = {}
    for report in reports:
        for skill in report["skills"]:
            names.setdefault(skill["name"], []).append(skill["path"])

    duplicates = {name: paths for name, paths in names.items() if len(paths) > 1}

    if want_json:
        print(
            json.dumps(
                {
                    "roots": [r.as_posix() for r in roots],
                    "reports": reports,
                    "duplicates": duplicates,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    total_skills = sum(len(r["skills"]) for r in reports)
    total_missing_md = sum(len(r["missing_skill_md"]) for r in reports)
    total_missing_meta = sum(len(s["missing"]) for r in reports for s in r["skills"] if s["missing"])
    print(f"Skill roots scanned : {len(roots)}")
    print(f"Skills found        : {total_skills}")
    print(f"Missing SKILL.md    : {total_missing_md}")
    print(f"Missing frontmatter : {total_missing_meta}")
    print(f"Duplicate names     : {len(duplicates)}")
    for report in reports:
        print(f"\n-- {report['root']} --")
        for name in report["missing_skill_md"]:
            print(f"  [no SKILL.md]      {name}/")
        for skill in report["skills"]:
            if skill["missing"]:
                print(
                    "  [missing {}] {}".format(
                        ",".join(skill["missing"]), skill["path"]
                    )
                )
    if duplicates:
        print("\nDuplicate skill names:")
        for name, paths in duplicates.items():
            print(f"  {name}: {', '.join(paths)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
