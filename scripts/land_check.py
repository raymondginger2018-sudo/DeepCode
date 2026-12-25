#!/usr/bin/env python3
"""DEEPCODE landing self-check -- turn the manual "落地铁律" into one command.

Usage:
    python scripts/land_check.py                 # fast checks (default)
    python scripts/land_check.py --full          # also run the full pytest suite
    python scripts/land_check.py --pytest tests/test_config_layering.py

Exit code is 0 only when every enabled gate passes.  Gates:
  1. secret scan          scripts/scan_secrets.py
  2. file-size guard      scripts/check_file_sizes.py
  3. skill audit          scripts/skill_audit.py (hygiene fails; mirrors/pins warn)
  4. ruff lint            core/ cli/ app_server/ (skipped with WARN if missing)
  5. pytest smoke / full  (offline subset by default; --full for everything)
  6. ledger landings      scripts/check_ledger_landings.py
  7. repair sediment      scripts/check_repair_sediment.py (deepcode-repair 三件套)

Gate 3 runs skill_audit WITHOUT --strict: pre-existing mirror asymmetry and unpinned
MCP packages are reported, not enforced (see that script's STAGING note).  What does
fail the gate is a NEW hygiene violation -- a skill dir without SKILL.md, a SKILL.md
without name/description, or a duplicate skill name.

Gate 6 verifies the sync ledger's "已应用" rows against the code.  The ledger lives
OUTSIDE this repo, so it cannot be hard-coded here: give its path in
DEEPCODE_SYNC_LEDGER.  When unset, a local ignored checkout copy
(.deepcode/skills/dsh-to-deepcode-sync/sync_ledger.md) is used if present.
Without either the gate prints [SKIP] and passes -- it must not go
red on a fresh clone or in CI, where the ledger simply does not exist.

Gate 7 enforces deepcode-repair's sediment discipline (reference.md case row +
version +0.1 with a history-note entry + no split mirrors) when that skill changed;
deepcode-repair untouched → [skip], same fresh-clone rule as Gate 6.

[SKIP] is never hidden: a gate that verified nothing is reported as [SKIP] in the
summary and in the closing line, not as [PASS].  Passing while printing PASS is the
exact defect this gate exists to catch (see deepcode-repair 模式 28), and it is how
Gate 6's own absence went unnoticed for as long as the variable stayed unset.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_SMOKE_TESTS = [
    "tests/test_config_layering.py",
    "tests/test_platform_compat.py",
    "tests/test_private_storage.py",
    "tests/test_harness_tools.py",
]
ALWAYS_LINTED = [
    "scripts/scan_secrets.py",
    "scripts/check_file_sizes.py",
    "scripts/check_import_boundaries.py",
    "scripts/land_check.py",
    "scripts/sync_mcp_config.py",
    "scripts/skill_audit.py",
    "scripts/eval_golden.py",
    "scripts/check_ledger_landings.py",
    "scripts/safe_edit.py",
    "scripts/import_failopen_check.py",
    "scripts/copy_reconcile.py",
    "scripts/build_freshness.py",
    "scripts/session_lint.py",
    "scripts/check_repair_sediment.py",
    "scripts/self_harness_loop.py",
]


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


def _changed_python_files() -> list[str]:
    """Python files this change will actually commit.

    = staged files + unstaged tracked modifications + the always-linted
    helper scripts.  Linting whole directories would also scan the many
    untracked personal helper scripts under core/mcp_servers and scripts/,
    which are not part of the product and never enter CI.
    """
    git = ["git", "-C", str(ROOT), "-c", f"safe.directory={ROOT}"]
    paths: set[str] = set()
    for extra in (["diff", "--name-only", "HEAD"], ["diff", "--cached", "--name-only"]):
        proc = subprocess.run(
            [*git, *extra],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode == 0:
            paths.update(p for p in proc.stdout.splitlines() if p.endswith(".py"))
    paths.update(ALWAYS_LINTED)
    return sorted(paths)


def main() -> int:
    # Gate output is captured from subprocesses that decode with
    # errors="replace", so it can carry U+FFFD, and the ledger gate's report is
    # Chinese.  On a GBK console (cp936 here) printing either raises
    # UnicodeEncodeError -- and it raises in the branch that *reports a
    # failing gate*, so the failure takes down the report that was about to
    # explain it.  Print with replacement instead: mojibake beats no verdict.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass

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
    # Gates that ran but verified nothing (missing tool, no ledger to read).
    # They stay out of ``passed`` -- a fresh clone must not go red for a gate it
    # cannot run -- but they must not be *reported* as PASS either: a no-op
    # dressed as a check is the defect this file's Gate 6 docstring names.
    skipped: set[str] = set()

    ok, _ = _run([sys.executable, "scripts/scan_secrets.py"], "Gate 1/7  secret scan")
    results.append(("secret-scan", ok))

    ok, _ = _run(
        [sys.executable, "scripts/check_file_sizes.py"], "Gate 2/7  file-size guard"
    )
    results.append(("file-size", ok))

    ok, _ = _run(
        [sys.executable, "scripts/skill_audit.py"],
        "Gate 3/7  skill audit (hygiene; mirrors/pins warn only)",
    )
    playbook_ok, _ = _run(
        [sys.executable, "scripts/lint_playbooks.py"],
        "Gate 3b/7  playbook contract (frontmatter + evidence gate + boundary)",
    )
    ok = ok and playbook_ok
    results.append(("skill-audit", ok))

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
        ruff_base = (
            ["ruff", "check"] if ruff_bin else [sys.executable, "-m", "ruff", "check"]
        )
        ruff_cmd = [
            *ruff_base,
            "--no-cache",
            "--select",
            "E4,E7,E9,F",
            "--ignore",
            "E402",
        ]
        ruff_targets = _changed_python_files()
        if not ruff_targets:
            print("\n==> Gate 4/7  ruff lint")
            print("    [PASS] no changed Python files to lint")
            results.append(("ruff", True))
        else:
            ok, _ = _run([*ruff_cmd, *ruff_targets], "Gate 4/7  ruff lint")
            results.append(("ruff", ok))
    else:
        print("\n==> Gate 4/7  ruff lint")
        print("    [SKIP] ruff not installed (pip install ruff to enable)")
        results.append(("ruff", True))
        skipped.add("ruff")

    if pytest_target:
        targets = [pytest_target]
        label = f"Gate 5/7  pytest {pytest_target}"
    elif full:
        targets = ["tests"]
        label = "Gate 5/7  pytest (full suite)"
    else:
        targets = DEFAULT_SMOKE_TESTS
        label = "Gate 5/7  pytest (smoke)"
    ok, _ = _run([sys.executable, "-m", "pytest", "-q", *targets], label)
    results.append(("pytest", ok))

    # Gate 6 -- the sync ledger's claim/code cross-check.  The ledger lives
    # outside the repo, so its path is injected, never hard-coded here; that
    # inlined-path habit is what silently killed the previous ledger.
    ledger = os.environ.get("DEEPCODE_SYNC_LEDGER", "").strip()
    if not ledger:
        local_ledger = (
            ROOT / ".deepcode" / "skills" / "dsh-to-deepcode-sync" / "sync_ledger.md"
        )
        if local_ledger.is_file():
            ledger = str(local_ledger)
    ledger_cmd = [sys.executable, "scripts/check_ledger_landings.py"]
    if ledger:
        ledger_cmd += ["--ledger", ledger]
    ok, out = _run(ledger_cmd, "Gate 6/7  ledger landings")
    if ok and "[skip]" in out:
        # ``_run`` already printed [PASS]; say out loud that nothing was
        # verified rather than let a no-op pose as a check.
        print(
            "    [SKIP] no ledger found -- nothing verified "
            "(export DEEPCODE_SYNC_LEDGER=<path/to/sync_ledger.md> to enforce)"
        )
        skipped.add("ledger-landings")
    results.append(("ledger-landings", ok))

    # Gate 7 -- deepcode-repair sedimentation three-piece (P1-3): case row,
    # version +0.1 with history-note entry, no split mirrors.  Same [skip]
    # discipline as Gate 6 -- an untouched skill verifies nothing.
    ok, out = _run(
        [sys.executable, "scripts/check_repair_sediment.py"],
        "Gate 7/7  repair sediment (deepcode-repair 三件套)",
    )
    if ok and "[skip]" in out:
        print("    [SKIP] deepcode-repair 未改动 -- nothing verified")
        skipped.add("repair-sediment")
    results.append(("repair-sediment", ok))

    print("\n==== LAND CHECK SUMMARY ====")
    passed = True
    for name, ok in results:
        status = "PASS" if ok else "FAIL"
        if ok and name in skipped:
            # Never print PASS for a gate that verified nothing.
            status = "SKIP"
        print(f"  [{status}] {name}")
        passed = passed and ok
    if passed:
        if skipped:
            print(
                f"\n[OK] Every enabled gate passed. {len(skipped)} gate(s) could not "
                f"run here and verified nothing: {', '.join(sorted(skipped))}."
            )
            return 0
        print("\n[OK] All gates passed -- safe to land.")
        return 0
    print("\n[X] One or more gates failed. Fix before landing (land first, PR second).")
    return 1


if __name__ == "__main__":
    sys.exit(main())
