#!/usr/bin/env python3
"""Session jsonl lint -- catch poison records BEFORE they kill a session.

deepcode-repair mode 47: one persisted assistant tool_call with
``function.name=null`` gets replayed verbatim in every later request, the API
rejects it (400/422 missing field name) and the session is dead forever --
the existing repair scripts fix this *after the fact*.  This lint is the
prevention side: run it on write (pipe mode) or as a batch gate.

Usage:
    python scripts/session_lint.py FILE.jsonl [FILE...]
    python scripts/session_lint.py --dir SESSIONS_DIR      (recursive *.jsonl)
    python scripts/session_lint.py --stdin                  (one JSON per line)
    ... [--strict] [--json]

Checks per record:
    corrupt-json            line is not valid JSON                  -> ERROR
    toolcall-missing-name   tool_calls[i].function.name empty/null  -> ERROR
    missing-role            record has no role                      -> ERROR
    unknown-role            role outside the known set              -> WARN
    toolcall-missing-id     tool_calls[i].id missing                -> WARN
    tool-missing-ref        role=tool without tool_call_id          -> WARN
    bad-content-type        content not str/list/null               -> WARN

--strict turns WARNs into failures.  Exit codes: 0 clean, 1 findings,
2 usage error.  Read-only by design -- repairs live in
scripts/repair_*_sessions.py; this tool only gates.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

KNOWN_ROLES = {"system", "user", "assistant", "tool", "developer"}


def _die(msg: str, code: int = 2) -> None:
    print(f"[X] {msg}", file=sys.stderr)
    sys.exit(code)


def lint_record(record: object, index: int) -> list[tuple[str, str, str]]:
    """Return list of (level, check, detail) for one parsed record."""
    issues: list[tuple[str, str, str]] = []
    if not isinstance(record, dict):
        return [("ERROR", "corrupt-json", f"record {index}: not a JSON object")]
    role = record.get("role")
    if not isinstance(role, str) or not role:
        issues.append(("ERROR", "missing-role", f"record {index}: role missing"))
        role = "?"
    elif role not in KNOWN_ROLES:
        issues.append(("WARN", "unknown-role", f"record {index}: role={role!r}"))
    content = record.get("content")
    if content is not None and not isinstance(content, (str, list)):
        issues.append(
            (
                "WARN",
                "bad-content-type",
                f"record {index} ({role}): content is {type(content).__name__}",
            )
        )
    tool_calls = record.get("tool_calls")
    if tool_calls is not None:
        if not isinstance(tool_calls, list):
            issues.append(
                (
                    "ERROR",
                    "corrupt-json",
                    f"record {index} ({role}): tool_calls is not a list",
                )
            )
        else:
            for j, call in enumerate(tool_calls):
                where = f"record {index} ({role}) tool_calls[{j}]"
                if not isinstance(call, dict):
                    issues.append(("ERROR", "corrupt-json", f"{where}: not an object"))
                    continue
                if not isinstance(call.get("id"), str) or not call.get("id"):
                    issues.append(
                        ("WARN", "toolcall-missing-id", f"{where}: id missing")
                    )
                fn = call.get("function")
                name = fn.get("name") if isinstance(fn, dict) else None
                if not isinstance(name, str) or not name:
                    issues.append(
                        (
                            "ERROR",
                            "toolcall-missing-name",
                            f"{where}: function.name is {name!r} -- poisons every replayed request (mode 47)",
                        )
                    )
    if role == "tool" and not (
        isinstance(record.get("tool_call_id"), str) and record.get("tool_call_id")
    ):
        issues.append(
            ("WARN", "tool-missing-ref", f"record {index} (tool): tool_call_id missing")
        )
    return issues


def lint_lines(
    lines: list[str], label: str, strict: bool, as_json: bool
) -> tuple[int, int]:
    """Lint raw jsonl lines; return (errors, warnings)."""
    errors = warnings = 0
    records = 0
    for i, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        records += 1
        try:
            record = json.loads(line)
            issues = lint_record(record, i)
        except json.JSONDecodeError as exc:
            issues = [
                ("ERROR", "corrupt-json", f"line {i}: {exc.msg} at col {exc.colno}")
            ]
        for level, check, detail in issues:
            if level == "ERROR":
                errors += 1
            else:
                warnings += 1
            if not as_json:
                mark = "X" if level == "ERROR" else "?"
                print(f"[{mark}] {label}:{detail} [{check}]")
    if records == 0 and not as_json:
        print(f"[?] {label}: empty session (0 records)")
    return errors, warnings


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="session jsonl poison-record lint (see module docstring)"
    )
    ap.add_argument("files", nargs="*", help="session .jsonl files")
    ap.add_argument("--dir", help="scan a directory recursively for *.jsonl")
    ap.add_argument(
        "--stdin", action="store_true", help="read one JSON record per line from stdin"
    )
    ap.add_argument("--strict", action="store_true", help="WARN findings also fail")
    ap.add_argument("--json", action="store_true", help="machine-readable summary")
    args = ap.parse_args(argv)

    targets: list[tuple[str, list[str]]] = []
    if args.stdin:
        targets.append(("<stdin>", sys.stdin.read().splitlines()))
    if args.dir:
        root = Path(args.dir)
        if not root.is_dir():
            _die(f"no such directory: {root}")
        for path in sorted(root.rglob("*.jsonl")):
            targets.append(
                (
                    str(path),
                    path.read_text(encoding="utf-8", errors="replace").splitlines(),
                )
            )
    for raw in args.files:
        path = Path(raw)
        if not path.is_file():
            _die(f"no such file: {raw}")
        targets.append(
            (str(path), path.read_text(encoding="utf-8", errors="replace").splitlines())
        )
    if not targets:
        _die("need FILE(s), --dir or --stdin (see --help)")

    total_err = total_warn = 0
    per_file = []
    for label, lines in targets:
        errors, warnings = lint_lines(lines, label, args.strict, args.json)
        total_err += errors
        total_warn += warnings
        per_file.append({"file": label, "errors": errors, "warnings": warnings})

    failed = total_err > 0 or (args.strict and total_warn > 0)
    if args.json:
        print(
            json.dumps(
                {
                    "files": per_file,
                    "errors": total_err,
                    "warnings": total_warn,
                    "ok": not failed,
                },
                ensure_ascii=False,
            )
        )
    else:
        print(
            f"[{'FAIL' if failed else 'OK'}] session-lint: "
            f"{len(targets)} file(s), {total_err} error(s), {total_warn} warning(s)"
            + (" [strict]" if args.strict else "")
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
