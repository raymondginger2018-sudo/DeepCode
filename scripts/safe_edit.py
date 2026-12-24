#!/usr/bin/env python3
"""Byte-safe anchored editor -- stop hand-writing one-off edit scripts.

Every skill/ledger repair recently re-invented the same 40-line temp script:
read bytes, replace one anchor, assert it matched exactly once, keep CRLF,
backup, re-read to verify.  This tool is that script, once.

Usage:
    python scripts/safe_edit.py FILE --replace ANCHOR --text NEW [--expect N]
    python scripts/safe_edit.py FILE --insert-after ANCHOR --text NEW
    python scripts/safe_edit.py FILE --insert-before ANCHOR --text NEW
    python scripts/safe_edit.py FILE --ops ops.json
    python scripts/safe_edit.py FILE --check ANCHOR [--expect N]   (count only)

Either --text or --text-file supplies the replacement text; likewise
--anchor / --anchor-file for the anchor.  In --ops mode the file is a JSON
array of objects: {"kind": "replace|insert-after|insert-before",
"anchor": "...", "text": "...", "expect": 1, optional "anchor_file"/"text_file"}
(paths relative to the ops file).  Ops apply sequentially to the evolving
content, each asserting its own anchor count.

Guarantees:
  * utf-8 strict in/out (non-utf-8 files are refused, not mangled);
  * anchors and text newlines are normalized to the file's dominant EOL
    (CRLF files stay CRLF -- LF-only count must not change, and vice versa);
  * anchor must match exactly --expect times (default 1) or nothing is written;
  * write is atomic (tmp file + os.replace) and a backup is taken by default;
  * readback verification: on-disk bytes must equal the intended bytes and
    the EOL invariant must hold, or the tool exits non-zero loudly.

Exit codes: 0 ok, 1 mismatch/verify failure, 2 usage error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

KINDS = ("replace", "insert-after", "insert-before")


def _die(msg: str, code: int = 2) -> None:
    print(f"[X] {msg}", file=sys.stderr)
    sys.exit(code)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _detect_eol(text: str) -> str:
    crlf = text.count("\r\n")
    lf_only = text.count("\n") - crlf
    return "crlf" if crlf >= lf_only else "lf"


def _normalize_newlines(s: str, eol: str) -> str:
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return s.replace("\n", "\r\n") if eol == "crlf" else s


def _eol_invariant_ok(before: str, after: str, eol: str) -> bool:
    def lf_only(t: str) -> int:
        return t.count("\n") - t.count("\r\n")

    def crlf(t: str) -> int:
        return t.count("\r\n")

    if eol == "crlf":
        return lf_only(after) == lf_only(before)
    return crlf(after) == crlf(before)


def _load_ops(path: Path) -> list[dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _die(f"cannot read ops file {path}: {exc}")
    if not isinstance(raw, list) or not raw:
        _die(f"ops file {path} must be a non-empty JSON array")
    for i, op in enumerate(raw):
        if not isinstance(op, dict) or op.get("kind") not in KINDS:
            _die(f"ops[{i}]: need object with kind in {KINDS}")
        for key in ("anchor_file", "text_file"):
            if key in op:
                src = (path.parent / op[key]).resolve()
                try:
                    op[key[:-5]] = src.read_text(encoding="utf-8")
                except OSError as exc:
                    _die(f"ops[{i}].{key}: {exc}")
    return raw


def _apply_op(content: str, op: dict, eol: str, label: str) -> str:
    anchor = _normalize_newlines(str(op.get("anchor", "")), eol)
    text = _normalize_newlines(str(op.get("text", "")), eol)
    expect = op.get("expect", 1)
    if not anchor:
        _die(f"{label}: empty anchor")
    if not isinstance(expect, int) or expect < 1:
        _die(f"{label}: expect must be a positive integer")
    count = content.count(anchor)
    if count != expect:
        _die(
            f"{label}: anchor matched {count} times, expected {expect} -- aborting, nothing written",
            1,
        )
    parts = content.split(anchor)
    if op["kind"] == "replace":
        return text.join(parts)
    if op["kind"] == "insert-after":
        return parts[0] + "".join(anchor + text + part for part in parts[1:])
    return parts[0] + "".join(text + anchor + part for part in parts[1:])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="byte-safe anchored editor (see module docstring)"
    )
    ap.add_argument("file", help="target file (utf-8)")
    ap.add_argument("--replace", dest="anchor", help="anchor for single-op mode")
    ap.add_argument("--insert-after", dest="anchor_after")
    ap.add_argument("--insert-before", dest="anchor_before")
    ap.add_argument(
        "--check", dest="check_anchor", help="only count anchor matches, do not edit"
    )
    ap.add_argument("--anchor-file", help="read anchor from file")
    ap.add_argument("--text", default=None, help="replacement/inserted text")
    ap.add_argument("--text-file", help="read text from file")
    ap.add_argument(
        "--expect", type=int, default=1, help="required anchor count (default 1)"
    )
    ap.add_argument("--ops", help="JSON ops file (sequential multi-edit)")
    ap.add_argument("--no-backup", action="store_true", help="skip the pre-edit backup")
    args = ap.parse_args(argv)

    path = Path(args.file)
    if not path.is_file():
        _die(f"no such file: {path}")
    try:
        before_bytes = path.read_bytes()
        before = before_bytes.decode("utf-8")  # strict: refuse non-utf-8
    except UnicodeDecodeError as exc:
        _die(f"{path} is not valid utf-8, refusing to edit: {exc}")
    eol = _detect_eol(before)
    sha_before = _sha256(before_bytes)

    if args.check_anchor is not None:
        anchor_raw = (
            Path(args.anchor_file).read_text(encoding="utf-8")
            if args.anchor_file
            else args.check_anchor
        )
        anchor = _normalize_newlines(anchor_raw, eol)
        count = before.count(anchor)
        status = "OK" if count == args.expect else "MISMATCH"
        print(
            f"[{status}] {path}: anchor count={count} expected={args.expect} (eol={eol}, {len(before_bytes)} bytes)"
        )
        return 0 if count == args.expect else 1

    if args.ops:
        ops = _load_ops(Path(args.ops))
    else:
        if args.anchor_after is not None:
            kind, anchor_raw = "insert-after", args.anchor_after
        elif args.anchor_before is not None:
            kind, anchor_raw = "insert-before", args.anchor_before
        elif args.anchor is not None or args.anchor_file:
            kind, anchor_raw = "replace", args.anchor if args.anchor is not None else ""
        else:
            _die(
                "need --replace/--insert-after/--insert-before/--check/--ops (see --help)"
            )
        if args.anchor_file:
            anchor_raw = Path(args.anchor_file).read_text(encoding="utf-8")
        if args.text is None and not args.text_file:
            _die("need --text or --text-file for single-op mode")
        text = (
            args.text
            if args.text is not None
            else Path(args.text_file).read_text(encoding="utf-8")
        )
        ops = [
            {"kind": kind, "anchor": anchor_raw, "text": text, "expect": args.expect}
        ]

    content = before
    for i, op in enumerate(ops):
        content = _apply_op(content, op, eol, f"op[{i}]")

    if not args.no_backup:
        stamp = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
        shutil.copy2(path, backup)
        print(f"[bak] {backup.name}")

    tmp = path.with_name(path.name + ".tmp-edit")
    out_bytes = content.encode("utf-8")
    tmp.write_bytes(out_bytes)
    tmp.replace(path)

    after_bytes = path.read_bytes()
    after = after_bytes.decode("utf-8", errors="replace")
    if after_bytes != out_bytes:
        _die(
            f"readback mismatch in {path}: on-disk bytes differ from intended bytes", 1
        )
    if not _eol_invariant_ok(before, after, eol):
        _die(f"EOL invariant broken in {path}: {eol} file gained foreign newlines", 1)
    sha_after = _sha256(after_bytes)
    print(
        f"[ok] {path}  {len(before_bytes)} -> {len(after_bytes)} bytes  eol={eol}"
        f"  sha256={sha_before[:12]} -> {sha_after[:12]}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
