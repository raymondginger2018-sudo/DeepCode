"""History availability status: never let 'unknown' read as 'clean'.

Borrowed from Mantis ``mantis-history``: when VCS metadata is missing or the
clone is shallow, attach an explicit status so downstream claims do not read
"no history found" as "no historical vulnerabilities".
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from core.agent_runtime.processes import hidden_console_kwargs

SUPPORTED = "SUPPORTED"
UNSUPPORTED_VCS = "UNSUPPORTED_VCS"
PARTIAL_SHALLOW = "PARTIAL_SHALLOW"
HISTORY_STATUSES = frozenset({SUPPORTED, UNSUPPORTED_VCS, PARTIAL_SHALLOW})

HISTORY_STATUS_NOTES: dict[str, str] = {
    SUPPORTED: "Full history available.",
    UNSUPPORTED_VCS: "No supported VCS metadata; history was not examined. Never fabricate history.",
    PARTIAL_SHALLOW: "Shallow clone; history is partial. Absence of a historical fix is not evidence of absence.",
}


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            stdin=subprocess.DEVNULL,
            **hidden_console_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def detect_history_status(repo: str | Path) -> str:
    """Return SUPPORTED / PARTIAL_SHALLOW / UNSUPPORTED_VCS for a repo."""

    root = Path(repo)
    # Could be a worktree file (.git is a file) or not a repo at all.
    if not (root / ".git").exists() and not (root / ".git").is_file():
        return UNSUPPORTED_VCS
    top = _git(["rev-parse", "--is-inside-work-tree"], root)
    if top is None or top.returncode != 0 or top.stdout.strip() != "true":
        return UNSUPPORTED_VCS
    shallow = _git(["rev-parse", "--is-shallow-repository"], root)
    if (
        shallow is not None
        and shallow.returncode == 0
        and shallow.stdout.strip() == "true"
    ):
        return PARTIAL_SHALLOW
    depth = _git(["rev-list", "--count", "HEAD"], root)
    if depth is not None and depth.returncode == 0:
        try:
            if int(depth.stdout.strip()) <= 1:
                return PARTIAL_SHALLOW
        except ValueError:
            pass
    return SUPPORTED


def history_trust(state: str) -> str:
    """History tier: only SUPPORTED history may assert anything about past state."""

    return "history" if state == SUPPORTED else "intent"


def describe_history_status(state: str) -> dict[str, Any]:
    normalized = state if state in HISTORY_STATUSES else UNSUPPORTED_VCS
    return {
        "history_status": normalized,
        "note": HISTORY_STATUS_NOTES[normalized],
        "may_assert_history": normalized == SUPPORTED,
        "trust_tier": history_trust(normalized),
    }
