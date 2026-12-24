#!/usr/bin/env python3
"""Copy reconciler -- canonical file vs its copies, per-file sha256.

Born from deepcode-repair lesson "multi-copy drift": components that live in
several places (.deepcode canonical + .dsh + .claude mirrors) drift silently,
and the fix itself missed one copy.  This tool makes "are all copies equal?"
a one-command question and optionally syncs them.

Usage:
    python scripts/copy_reconcile.py --canonical F --copies A,B[,C...] [--sync]
    python scripts/copy_reconcile.py --manifest manifest.json [--sync] [--json]

Manifest format (relative paths resolve against the manifest's directory):
    {"groups": [
        {"name": "cerebellum_core",
         "canonical": "../.deepcode/skills/deepcode-cerebellum/cerebellum_core.py",
         "copies": ["../.dsh/skills/deepcode-cerebellum/cerebellum_core.py"]}
    ]}

Verdicts per copy: OK (same sha256) / DRIFT (different content) / MISSING.
With --sync every non-OK copy is overwritten from the canonical after a
backup (FILE.bak-<stamp>), then re-verified.  Extra files on disk that look
like stale backups are never touched.

Exit codes: 0 all copies in sync (or synced), 1 drift/missing found,
2 usage error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path


def _die(msg: str, code: int = 2) -> None:
    print(f"[X] {msg}", file=sys.stderr)
    sys.exit(code)


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_manifest(path: Path) -> list[dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _die(f"cannot read manifest {path}: {exc}")
    groups = raw.get("groups") if isinstance(raw, dict) else None
    if not isinstance(groups, list) or not groups:
        _die(f"manifest {path} must contain a non-empty 'groups' array")
    base = path.parent
    for g in groups:
        if not isinstance(g, dict) or "canonical" not in g or "copies" not in g:
            _die(f"manifest {path}: each group needs 'canonical' and 'copies'")
        g["canonical"] = (
            str((base / g["canonical"]).resolve())
            if not Path(g["canonical"]).is_absolute()
            else g["canonical"]
        )
        g["copies"] = [
            str((base / c).resolve()) if not Path(c).is_absolute() else c
            for c in g["copies"]
        ]
        g.setdefault("name", Path(g["canonical"]).name)
    return groups


def reconcile_group(group: dict, sync: bool, as_json: bool) -> bool:
    """Return True when the group is (or ends up) in sync."""
    canon = Path(group["canonical"])
    canon_hash = _sha256(canon)
    if canon_hash is None:
        print(f"[X] {group['name']}: canonical missing: {canon}")
        return False
    in_sync = True
    rows = []
    for copy in group["copies"]:
        cp = Path(copy)
        cp_hash = _sha256(cp)
        if cp_hash is None:
            verdict = "MISSING"
        elif cp_hash == canon_hash:
            verdict = "OK"
        else:
            verdict = "DRIFT"
        if verdict != "OK" and sync:
            stamp = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d-%H%M%S")
            if cp.is_file():
                backup = cp.with_name(f"{cp.name}.bak-{stamp}")
                shutil.copy2(cp, backup)
            cp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(canon, cp)
            verdict = "SYNCED" if _sha256(cp) == canon_hash else "SYNC-FAILED"
        if verdict not in ("OK", "SYNCED"):
            in_sync = False
        rows.append((verdict, cp, cp_hash))
        mark = {"OK": "ok", "SYNCED": "ok"}.get(
            verdict, "X" if verdict != "MISSING" else "!"
        )
        if not as_json:
            print(f"[{mark}] {group['name']}: {verdict:10s} {cp}")
    if as_json:
        print(
            json.dumps(
                {
                    "group": group["name"],
                    "canonical": str(canon),
                    "canonical_sha256": canon_hash,
                    "copies": [
                        {"path": str(p), "verdict": v, "sha256": h} for v, p, h in rows
                    ],
                    "in_sync": in_sync,
                },
                ensure_ascii=False,
            )
        )
    return in_sync


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="canonical vs copies sha256 reconciler (see module docstring)"
    )
    ap.add_argument("--canonical", help="canonical file path")
    ap.add_argument("--copies", help="comma-separated copy paths")
    ap.add_argument("--manifest", help="JSON manifest with named groups")
    ap.add_argument(
        "--sync",
        action="store_true",
        help="overwrite non-OK copies from canonical (with backups)",
    )
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)

    if args.manifest:
        groups = _load_manifest(Path(args.manifest))
    elif args.canonical and args.copies:
        groups = [
            {
                "name": Path(args.canonical).name,
                "canonical": args.canonical,
                "copies": [c for c in args.copies.split(",") if c],
            }
        ]
    else:
        _die("need --manifest, or --canonical + --copies (see --help)")

    all_ok = True
    for group in groups:
        if not reconcile_group(group, args.sync, args.json):
            all_ok = False
    status = "OK" if all_ok else "DRIFT"
    if not args.json:
        print(
            f"[{status}] copy-reconcile: {'all in sync' if all_ok else 'drift/missing present'}"
        )
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
