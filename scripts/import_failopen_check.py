#!/usr/bin/env python3
"""Fail-open import guard -- "optional dependency missing" must not kill the chain.

Catches the bug class of deepcode-repair mode 53: a module-level bare
``import numpy`` in a hook/dispatch chain dies at import time on interpreters
without numpy, silently deleting every hook.  Two modes:

Static scan (default):
    python scripts/import_failopen_check.py PATH [PATH...]
    python scripts/import_failopen_check.py --deps numpy,playwright hooks/

    Flags module-level imports of optional deps that are NOT wrapped in a
    try/except (fail-open).  Function-level imports are lazy and fine.
    Opt out per line:  # import-failopen: allow
    Opt out per file:  # import-failopen: file-allow

Dual-profile probe:
    python scripts/import_failopen_check.py --probe-import MODULE \
        [--simulate-missing numpy,sklearn] [--probe-python2 /path/to/python]

    Re-imports MODULE in a subprocess with the listed deps stubbed out of
    sys.modules ("the hook's python", which may lack numpy) and reports
    whether the chain survives.  With --probe-python2 the same probe also
    runs under a second interpreter ("my python" != "the hook's python").

Exit codes: 0 clean, 1 findings/probe failure, 2 usage error.
"""

from __future__ import annotations

import argparse
import ast
import os
import subprocess
import sys
from pathlib import Path

# Deliberately "heavy / optional" deps: their absence is normal and must
# degrade gracefully in entry points, hooks and dispatch chains.
DEFAULT_OPTIONAL = {
    "numpy",
    "pandas",
    "scipy",
    "sklearn",
    "torch",
    "tensorflow",
    "playwright",
    "PIL",
    "cv2",
    "matplotlib",
    "anthropic",
    "openai",
    "frida",
    "lark_oapi",
    "zstandard",
    "duckdb",
    "akshare",
    "tushare",
}

LINE_MARK = "# import-failopen: allow"
FILE_MARK = "# import-failopen: file-allow"


def _die(msg: str, code: int = 2) -> None:
    print(f"[X] {msg}", file=sys.stderr)
    sys.exit(code)


def _iter_py_files(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            files.extend(sorted(p.rglob("*.py")))
        elif p.is_file() and p.suffix == ".py":
            files.append(p)
        else:
            _die(f"not a python file or directory: {raw}")
    return files


def _module_level_imports(
    tree: ast.AST,
) -> list[tuple[ast.Import | ast.ImportFrom, bool]]:
    """Return (node, guarded) for every module-level import.

    guarded=True when the import sits anywhere inside a ``try`` block or an
    ``if TYPE_CHECKING`` block -- i.e. a fail-open / lazy boundary exists.
    """
    found: list[tuple[ast.Import | ast.ImportFrom, bool]] = []

    def walk(node: ast.AST, guarded: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Try):
                walk(child, True)
            elif isinstance(child, ast.If):
                test_src = ast.dump(child.test)
                walk(child, guarded or "TYPE_CHECKING" in test_src)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                found.append((child, guarded))
            elif isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                continue  # lazy boundary: imports inside are not module-level
            else:
                walk(child, guarded)

    walk(tree, False)
    return found


def scan_file(path: Path, optional: set[str], lines: list[str]) -> list[str]:
    findings: list[str] = []
    src = "\n".join(lines)
    if FILE_MARK in src:
        return []
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError as exc:
        return [f"{path}:{exc.lineno}: [WARN] unparseable ({exc.msg}) -- skipped"]
    for node, guarded in _module_level_imports(tree):
        names = (
            [a.name.split(".")[0] for a in node.names]
            if isinstance(node, ast.Import)
            else []
        )
        if isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module.split(".")[0]]
        lineno = node.lineno
        line_txt = lines[lineno - 1] if 0 < lineno <= len(lines) else ""
        if LINE_MARK in line_txt:
            continue
        for name in names:
            if name in optional and not guarded:
                findings.append(
                    f"{path}:{lineno}: [X] bare top-level import '{name}' -- wrap in "
                    f"try/except ImportError (fail-open) or mark '{LINE_MARK}'"
                )
    return findings


def probe(
    module: str, simulate_missing: list[str], interpreter: str = ""
) -> tuple[bool, str]:
    deps = ", ".join(repr(d) for d in simulate_missing)
    code = (
        "import sys\n"
        f"for _dep in [{deps}]:\n"
        "    sys.modules[_dep] = None\n"
        "try:\n"
        f"    import {module}\n"
        "except Exception as _exc:\n"
        "    print('IMPORT-FAIL:', type(_exc).__name__, _exc)\n"
        "    raise SystemExit(1)\n"
        "print('IMPORT-OK')\n"
    )
    exe = interpreter or sys.executable
    proc = subprocess.run(
        [exe, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        check=False,
    )
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode == 0, out.splitlines()[-1] if out else "(no output)"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="fail-open import guard (see module docstring)"
    )
    ap.add_argument("paths", nargs="*", help="python files or directories")
    ap.add_argument(
        "--deps",
        help=f"comma-separated optional dep set (default: {','.join(sorted(DEFAULT_OPTIONAL))})",
    )
    ap.add_argument(
        "--probe-import",
        dest="probe_import",
        help="module to import in the dual-profile probe",
    )
    ap.add_argument(
        "--simulate-missing",
        default="",
        help="comma-separated deps to stub out for the probe",
    )
    ap.add_argument(
        "--probe-python2", default="", help="also probe under this second interpreter"
    )
    args = ap.parse_args(argv)

    optional = DEFAULT_OPTIONAL
    if args.deps:
        optional = {d.strip() for d in args.deps.split(",") if d.strip()}

    exit_code = 0

    if args.probe_import:
        missing = [
            d.strip() for d in args.simulate_missing.split(",") if d.strip()
        ] or ["numpy"]
        for exe in [sys.executable] + (
            [args.probe_python2] if args.probe_python2 else []
        ):
            label = exe if exe != sys.executable else f"{exe} (current)"
            ok, tail = probe(
                args.probe_import, missing, exe if exe != sys.executable else ""
            )
            mark = "OK" if ok else "FAIL"
            print(
                f"[{mark}] probe import {args.probe_import} with {missing} stubbed -> {label}: {tail}"
            )
            if not ok:
                exit_code = 1
        return exit_code

    if not args.paths:
        _die("need PATH(s) or --probe-import (see --help)")
    findings: list[str] = []
    for path in _iter_py_files(args.paths):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            findings.append(f"{path}: [WARN] unreadable ({exc})")
            continue
        findings.extend(scan_file(path, optional, lines))
    for f in findings:
        print(f)
    if any("[X]" in f for f in findings):
        exit_code = 1
    status = "FAIL" if exit_code else "OK"
    print(f"[{status}] import-failopen scan: {len(findings)} finding(s)")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
