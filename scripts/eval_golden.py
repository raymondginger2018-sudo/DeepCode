#!/usr/bin/env python3
"""Golden-task baseline runner for DEEPCODE agent quality.

Executes the headless Goal runner against a small set of self-contained repo
tasks and records pass/fail + wall time for before/after comparison.

Usage:
    python scripts/eval_golden.py --dry-run      # list commands, do not run
    python scripts/eval_golden.py --out eval/results.jsonl
    python scripts/eval_golden.py --task 0       # run a single task

Tasks run in fresh temp workspaces under ``--work-root`` so the repository is
never mutated.  Requires a configured model (see .env / providers); the same
command must be used for both the baseline and the candidate change.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_TASKS = [
    {
        "id": "cli-calculator",
        "prompt": "Build a CLI calculator in this workspace with add/sub/mul/div "
        "commands and a passing pytest suite.",
        "token_budget": 40000,
        "test_cmd": "python -m pytest -q",
    },
    {
        "id": "readme-toc",
        "prompt": "Create a README.md with an accurate table of contents and a "
        "one-paragraph summary of the workspace files.",
        "token_budget": 20000,
        "test_cmd": None,
    },
]


def _run_command(task: dict, work_dir: Path, timeout_s: int) -> dict:
    cmd = [
        sys.executable,
        "-m",
        "cli.loop_cli",
        task["prompt"],
        "--workspace",
        str(work_dir),
    ]
    cmd += ["--trust"]  # ephemeral golden workspaces are trusted for the run
    if task.get("token_budget"):
        cmd += ["--token-budget", str(task["token_budget"])]
    if task.get("test_cmd"):
        cmd += ["--test-cmd", task["test_cmd"]]
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        outcome = "pass" if proc.returncode == 0 else "fail"
        detail = (proc.stdout or "")[-2000:] + (proc.stderr or "")[-1000:]
    except subprocess.TimeoutExpired:
        outcome = "timeout"
        detail = f"exceeded {timeout_s}s"
    elapsed = time.monotonic() - started
    return {
        "ts": datetime.now(UTC).isoformat(),
        "id": task["id"],
        "outcome": outcome,
        "wall_s": round(elapsed, 2),
        "detail": detail[-3000:],
    }


def main() -> int:
    args = sys.argv[1:]
    dry_run = "--dry-run" in args
    out_path = None
    if "--out" in args:
        idx = args.index("--out")
        if idx + 1 < len(args):
            out_path = Path(args[idx + 1])
    task_filter = None
    if "--task" in args:
        idx = args.index("--task")
        if idx + 1 < len(args):
            task_filter = args[idx + 1]

    tasks = [t for t in DEFAULT_TASKS if task_filter is None or t["id"] == task_filter]
    if not tasks:
        print(f"[X] no task matched filter {task_filter!r}", file=sys.stderr)
        return 2

    results = []
    for task in tasks:
        if dry_run:
            print(
                f"[dry-run] {task['id']}: python -m cli.loop_cli ... --workspace <tmp>"
            )
            continue
        with tempfile.TemporaryDirectory(prefix="dc-golden-") as tmp:
            result = _run_command(task, Path(tmp), timeout_s=600)
        print(f"[{result['outcome']:7s}] {result['id']}  wall={result['wall_s']}s")
        results.append(result)

    if out_path is not None and results:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        existing = []
        if out_path.is_file():
            existing = [
                json.loads(line)
                for line in out_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        existing.extend(results)
        out_path.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in existing) + "\n",
            encoding="utf-8",
        )
        print(f"[OK] wrote {len(results)} result(s) to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
