#!/usr/bin/env python3
"""Build freshness -- artifacts must match the source tree, per-file sha256.

deepcode-repair mode 41: CRC/RECORD/hash self-checks staying green does NOT
mean a build is current.  The verdict comes from reconciling artifact against
source file by file.  This tool performs exactly that reconciliation for any
two comparable trees (exploded wheel vs package dir, deployed mirror vs
source dir, packaged skill vs working skill...).

Usage:
    python scripts/build_freshness.py --source SRC_DIR --artifact ART_DIR \
        [--include GLOB] [--exclude GLOB]... [--strict] [--json]
    python scripts/build_freshness.py --source a.py --artifact b.py   (single file)

Per-file verdicts:
    MATCH              same sha256 in both trees
    STALE              present in both, content differs  -> artifact is out of date
    MISSING-ARTIFACT   in source but not in artifact      -> artifact is incomplete
    ORPHAN             in artifact but not in source      -> warn (legit build
                       products possible; fails only with --strict)

A tree is FRESH iff there is no STALE and no MISSING-ARTIFACT (ORPHAN only
warns by default).  Exit codes: 0 fresh, 1 stale/incomplete, 2 usage error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def _die(msg: str, code: int = 2) -> None:
    print(f"[X] {msg}", file=sys.stderr)
    sys.exit(code)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _collect(root: Path, includes: list[str], excludes: list[str]) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if includes and not any(
            path.match(pat) or Path(rel).match(pat) for pat in includes
        ):
            continue
        if any(Path(rel).match(pat) for pat in excludes):
            continue
        files[rel] = path
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="artifact vs source freshness check (see module docstring)"
    )
    ap.add_argument("--source", required=True, help="source tree (or single file)")
    ap.add_argument("--artifact", required=True, help="artifact tree (or single file)")
    ap.add_argument(
        "--include",
        action="append",
        default=[],
        help="glob filter on relative paths (repeatable)",
    )
    ap.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="glob exclusion on relative paths (repeatable)",
    )
    ap.add_argument(
        "--strict", action="store_true", help="ORPHAN files also fail the check"
    )
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument(
        "--max-report",
        type=int,
        default=20,
        help="max rows printed per verdict (default 20)",
    )
    args = ap.parse_args(argv)

    src = Path(args.source)
    art = Path(args.artifact)
    if not src.exists():
        _die(f"no such source: {src}")
    if not art.exists():
        _die(f"no such artifact: {art}")

    rows: list[tuple[str, str]] = []  # (verdict, relpath)

    if src.is_file() or art.is_file():
        if src.is_file() != art.is_file():
            verdict = "MISSING-ARTIFACT" if src.is_file() else "ORPHAN"
            rows.append((verdict, src.name))
        else:
            verdict = "MATCH" if _sha256(src) == _sha256(art) else "STALE"
            rows.append((verdict, src.name))
    else:
        src_files = _collect(src, args.include, args.exclude)
        art_files = _collect(art, args.include, args.exclude)
        for rel, path in src_files.items():
            if rel not in art_files:
                rows.append(("MISSING-ARTIFACT", rel))
            elif _sha256(path) != _sha256(art_files[rel]):
                rows.append(("STALE", rel))
            else:
                rows.append(("MATCH", rel))
        for rel in art_files:
            if rel not in src_files:
                rows.append(("ORPHAN", rel))

    counts = {"MATCH": 0, "STALE": 0, "MISSING-ARTIFACT": 0, "ORPHAN": 0}
    for verdict, _ in rows:
        counts[verdict] += 1

    if args.json:
        print(
            json.dumps(
                {
                    "source": str(src),
                    "artifact": str(art),
                    "counts": counts,
                    "rows": [{"verdict": v, "path": p} for v, p in rows],
                    "fresh": counts["STALE"] == 0
                    and counts["MISSING-ARTIFACT"] == 0
                    and (not args.strict or counts["ORPHAN"] == 0),
                },
                ensure_ascii=False,
            )
        )
    else:
        for verdict in ("STALE", "MISSING-ARTIFACT", "ORPHAN", "MATCH"):
            shown = [(v, p) for v, p in rows if v == verdict]
            for _, rel in shown[: args.max_report]:
                mark = {
                    "MATCH": "ok",
                    "STALE": "X",
                    "MISSING-ARTIFACT": "!",
                    "ORPHAN": "?",
                }[verdict]
                print(f"[{mark}] {verdict:16s} {rel}")
            if len(shown) > args.max_report:
                print(f"    ... and {len(shown) - args.max_report} more {verdict}")

    fresh = (
        counts["STALE"] == 0
        and counts["MISSING-ARTIFACT"] == 0
        and (not args.strict or counts["ORPHAN"] == 0)
    )
    if not args.json:
        print(
            f"[{'OK' if fresh else 'FAIL'}] build-freshness: "
            f"match={counts['MATCH']} stale={counts['STALE']} "
            f"missing={counts['MISSING-ARTIFACT']} orphan={counts['ORPHAN']}"
        )
    return 0 if fresh else 1


if __name__ == "__main__":
    sys.exit(main())
