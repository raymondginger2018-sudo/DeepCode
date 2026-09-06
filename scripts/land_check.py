#!/usr/bin/env python3
"""DEEPCODE landing self-check -- turn the manual "落地铁律" into one command.

Usage:
    python scripts/land_check.py                 # fast checks (default)
    python scripts/land_check.py --full          # also run the full pytest suite
    python scripts/land_check.py --pytest tests/test_config_layering.py

Exit code is 0 only when every enabled gate passes.  Gates:
  1. secret scan          scripts/scan_secrets.py
  2. file-size guard      scripts/check_file_sizes.py
  3. ruff lint            core/ cli/ app_server/ (skipped with WARN if missing)
  4. pytest smoke / full  (offline subset by default; --full for everything)
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_SMOKE_TESTS = [
    "tests/test_config_layering.py",
    "tests/test_platform_compat.py",
    "tests/test_private_storage.py",
]
RUF_TARGETS = ["core", "cli", "app_server", "scripts/scan_secrets.py", "scripts/check_file_sizes.py", "scripts/land_check.py"]


def _run(cmd: list[str], label: str, cwd: Path = ROOT) -> tuple[bool, str]:
    print(f"\n==> {label}")
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        print(f"    [WARN] command not found: {cmd[0]}")
        return True, ""
    out = (proc.stdout or "") + (proc.stderr or "")
    tail = "\n".join(out.splitlines()[-12:]) if out else "(no output)"
    if proc.returncode == 0:
        print("    [PASS]")
        return True, out
    print(f"    [FAIL] rc={proc.returncode}")
    print("    " + tail.replace("\n", "\n    "))
    return False, out


def main() -> int:
    args = sys.argv[1:]
    full = "--full" in args
    pytest_target = None
    if "--pytest" in args:
        idx = args.index("--pytest")
        if idx + 1 >= len(args):
            print("[X] --pytest requires a target", file=sys.stderr)
            return 2
        pytest_target = args[idx + 1]

    results: list[tuple[str, bool]] = []

    ok, _ = _run([sys.executable, "scripts/scan_secrets.py"], "Gate 1/4  secret scan")
    results.append(("secret-scan", ok))

    ok, _ = _run([sys.executable, "scripts/check_file_sizes.py"], "Gate 2/4  file-size guard")
    results.append(("file-size", ok))

    ruff_bin = shutil.which("ruff")
    ruff_available = ruff_bin is not None
    if not ruff_available:
        probe = subprocess.run(
            [sys.executable, "-m", "ruff", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        ruff_available = probe.returncode == 0
    if ruff_available:
        ruff_base = ["ruff", "check"] if ruff_bin else [sys.executable, "-m", "ruff", "check"]
        ruff_cmd = [*ruff_base, "--select", "E4,E7,E9,F", "--ignore", "E402"]
        ok, _ = _run([*ruff_cmd, *RUF_TARGETS], "Gate 3/4  ruff lint")
        results.append(("ruff", ok))
    else:
        print("\n==> Gate 3/4  ruff lint")
        print("    [SKIP] ruff not installed (pip install ruff to enable)")
        results.append(("ruff", True))

    if pytest_target:
        targets = [pytest_target]
        label = f"Gate 4/4  pytest {pytest_target}"
    elif full:
        targets = ["tests"]
        label = "Gate 4/4  pytest (full suite)"
    else:
        targets = DEFAULT_SMOKE_TESTS
        label = "Gate 4/4  pytest (smoke)"
    ok, _ = _run([sys.executable, "-m", "pytest", "-q", *targets], label)
    results.append(("pytest", ok))

    print("\n==== LAND CHECK SUMMARY ====")
    passed = True
    for name, ok in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        passed = passed and ok
    if passed:
        print("\n[OK] All gates passed -- safe to land.")
        return 0
        print("\n[X] One or more gates failed. Fix before landing (land first, PR second).")
    return 1


if __name__ == "__main__":
    sys.exit(main())
