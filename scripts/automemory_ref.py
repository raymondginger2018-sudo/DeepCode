#!/usr/bin/env python3
"""Read the Auto_Memory reference hub without installing its CLI.

The upstream ``ask_ref`` CLI is a Typer app that only reads
``reference/hub/technique_map.json`` (plus line-spliced reference files). This
reader reproduces the three useful commands with the standard library, so the
catalog is usable as a memory-design reference even on a machine where
installing the external package is not authorized.

    python scripts/automemory_ref.py ls
    python scripts/automemory_ref.py ls extraction
    python scripts/automemory_ref.py grep dedup -l intelligent
    python scripts/automemory_ref.py cat zep-reflexion
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

DEFAULT_HUB = (
    Path(__file__).resolve().parents[1]
    / "tools"
    / "automemory"
    / "src"
    / "reference"
    / "hub"
)
HUB = Path(os.environ.get("AUTOMEMORY_HUB", DEFAULT_HUB))


def _load() -> dict[str, Any]:
    path = HUB / "technique_map.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(
            f"technique map not found at {path}; clone Auto_Memory first "
            "(tools/automemory/src) or set AUTOMEMORY_HUB."
        ) from exc


def _card(t: dict[str, Any]) -> str:
    weight = ", ".join(t["philosophy"]["weight"])
    logic = ", ".join(t["philosophy"]["logic"])
    return (
        f"[{t['id']}] {t['name']}\n"
        f"  Source: {t['source']} | Weight: {weight} | Logic: {logic}\n"
        f"  {t['summary']}\n"
        f"  Tradeoffs: {t['tradeoffs']}"
    )


def _technique_to_dict(t: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "id",
        "name",
        "source",
        "category",
        "summary",
        "tradeoffs",
        "when_to_use",
        "philosophy",
        "detail_refs",
        "prompt_refs",
    )
    return {key: t.get(key) for key in keys}


def cmd_ls(category: str | None, as_json: bool) -> int:
    catalog = _load()
    by_cat: dict[str, list[dict[str, Any]]] = {}
    for technique in catalog["techniques"]:
        by_cat.setdefault(technique["category"], []).append(technique)
    if category is None:
        data = [
            {
                "category": cat,
                "description": catalog["categories"].get(cat, ""),
                "count": len(items),
                "ids": [t["id"] for t in items],
            }
            for cat, items in by_cat.items()
        ]
        if as_json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        for item in data:
            print(f"{item['category']}/ ({item['count']})")
            print("  " + "  ".join(item["ids"]))
            print()
        return 0
    items = by_cat.get(category)
    if not items:
        print(
            f"Unknown category '{category}'. Valid: {', '.join(by_cat)}",
            file=sys.stderr,
        )
        return 1
    data = [_technique_to_dict(t) for t in items]
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f"{category}/ ({len(data)})\n")
    for technique in data:
        print(_card(technique) + "\n")
    return 0


def cmd_grep(
    pattern: str, category: str | None, logic: str | None, as_json: bool
) -> int:
    catalog = _load()
    tokens = pattern.lower().split()
    matches: list[tuple[int, int, dict[str, Any]]] = []
    for technique in catalog["techniques"]:
        if category and technique["category"] != category:
            continue
        if logic and logic not in technique["philosophy"]["logic"]:
            continue
        searchable = (
            f"{technique['name']} {technique['summary']} "
            f"{technique['tradeoffs']} {technique['when_to_use']}"
        ).lower()
        token_hits = sum(1 for token in tokens if token in searchable)
        if token_hits:
            total_hits = sum(searchable.count(token) for token in tokens)
            matches.append((token_hits, total_hits, technique))
    matches.sort(key=lambda item: (-item[0], -item[1]))
    data = [_technique_to_dict(t) for _, _, t in matches]
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f'grep "{pattern}" ({len(data)} match{"es" if len(data) != 1 else ""})\n')
    for technique in data:
        print(_card(technique) + "\n")
    return 0


def cmd_cat(technique_id: str, as_json: bool) -> int:
    catalog = _load()
    technique = next(
        (t for t in catalog["techniques"] if t["id"] == technique_id), None
    )
    if technique is None:
        ids = ", ".join(t["id"] for t in catalog["techniques"])
        print(f"Unknown technique '{technique_id}'. Available: {ids}", file=sys.stderr)
        return 1
    sections: list[str] = []
    for ref in technique.get("detail_refs", []):
        path = HUB.parent / ref["file"]
        if not path.is_file():
            sections.append(f"--- {ref['file']} (file not found) ---")
            continue
        start, end = ref["lines"]
        lines = path.read_text(encoding="utf-8").splitlines()
        content = "\n".join(lines[start - 1 : end])
        sections.append(f"--- {ref['file']} (lines {start}-{end}) ---\n{content}")
    data = _technique_to_dict(technique)
    data["detail_content"] = sections
    data["prompt_refs_full"] = [
        f"reference/{p}" for p in technique.get("prompt_refs", [])
    ]
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    weight = ", ".join(data["philosophy"]["weight"])
    logic = ", ".join(data["philosophy"]["logic"])
    print(f"[{data['id']}] {data['name']}")
    print(f"Source: {data['source']} | Category: {data['category']}")
    print(f"Weight: {weight} | Logic: {logic}\n")
    print(f"Summary: {data['summary']}")
    print(f"Tradeoffs: {data['tradeoffs']}")
    print(f"When to use: {data['when_to_use']}")
    for section in sections:
        print("\n" + section)
    if data["prompt_refs_full"]:
        print("\nSee also:")
        for ref in data["prompt_refs_full"]:
            print(f"  {ref}")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description="Browse the Auto_Memory reference hub."
    )
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    p_ls = sub.add_parser("ls")
    p_ls.add_argument("category", nargs="?")
    p_grep = sub.add_parser("grep")
    p_grep.add_argument("pattern")
    p_grep.add_argument("-c", "--category", default=None)
    p_grep.add_argument("-l", "--logic", default=None)
    p_cat = sub.add_parser("cat")
    p_cat.add_argument("technique_id")
    args = parser.parse_args(argv)
    if args.command == "ls":
        return cmd_ls(args.category, args.json)
    if args.command == "grep":
        return cmd_grep(args.pattern, args.category, args.logic, args.json)
    return cmd_cat(args.technique_id, args.json)


if __name__ == "__main__":
    sys.exit(main())
