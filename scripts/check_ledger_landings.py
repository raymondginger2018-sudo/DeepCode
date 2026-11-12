#!/usr/bin/env python3
"""Verify that sync-ledger rows still point at real landing points.

The ledger records *what was applied and where*. A row ages badly in two ways:

* **The landing point moved or was deleted** — the note still names a file
  that no longer exists.
* **The row was never updated** — the status says pending while the code has
  already landed (or the reverse).

Both have happened here. ``.gitleaksignore`` was written off as having "no
corresponding hook" while ``.github/workflows/security-ci.yml`` ran a full
history scan with it; P1-2 sat at pending after ``runner.py`` had wired it.
Neither was visible by reading the ledger — only by checking the code.

This guard checks the code instead of the prose. Three passes:

1. **Generic** — for every row marked applied, extract backticked
   repo-relative ``*.py`` paths from the note and assert they exist. The
   ``path::symbol`` form the ledger already uses is honoured too, so a symbol
   that moved is caught as well.
2. **Explicit** — a small table of claims that have already gone stale once.
   These are checked in both directions: pending-but-present and applied-but-absent
   are both failures.
3. **Tracked** — every landing point that passed the first two passes must also
   be in git, unless it is gitignored. Existing on disk is not enough: a
   *tracked* gate calling an *untracked* script looks healthy here and is dead
   on every clone and on CI. That is exactly how ``scripts/check_local_paths.py``
   came to be referenced by ``.pre-commit-config.yaml`` while never being
   committed. Ignored paths are skipped — those are deliberate exclusions, not
   accidents. Paths in ``KNOWN_UNTRACKED`` (the pre-existing personal layer)
   are also skipped, so this behaves as a ratchet: today's debt is frozen and
   a new untracked landing point fails.

The ledger lives outside the repo, so its path is given, never hard-coded — a
hard-coded path is how the previous ledger silently stopped being read.

    python scripts/check_ledger_landings.py --ledger <path>
    DEEPCODE_SYNC_LEDGER=<path> python scripts/check_ledger_landings.py

Exit codes: 0 = every checked claim holds (or no ledger and not required);
1 = a claim does not hold; 2 = the ledger was required but not found.

Usage: python scripts/check_ledger_landings.py [--ledger PATH] [--require-ledger]
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Claims that aged once. (marker in the ledger, repo-relative file, symbol or None)
LANDING_ASSERTIONS: tuple[tuple[str, str, str | None], ...] = (
    ("P1-2 工具调用异常筛查", "core/agent_runtime/runner.py", "_screen_tool_call"),
    ("P1-4 工具参数键白名单", "core/agent_runtime/tools/base.py", "_cast_object"),
    ("P0-3 高危工具闸门", "core/harness/command_guard.py", None),
    ("P1-1 追加式透明日志", "scripts/verify_transparency_log.py", None),
    ("P2-3 Undercover 卫生", "scripts/check_local_paths.py", None),
)

_ROW_RE = re.compile(r"^\|\s*(\d{4}-\d{2}-\d{2})\s*\|")
_TICKED_RE = re.compile(r"`([^`]+)`")
_STRIKE_RE = re.compile(r"~~.+?~~")
_APPLIED = "已应用"
_PENDING = "待"

# Landing points that are real and run here but are NOT in git: the known
# "personal layer" (deepcode-repair 常见坑 -- ~415 untracked files with no
# history, so a fresh clone does not run them). Frozen rather than deleted or
# gitignored, so the debt stays countable: a *new* name below is the
# regression this pass exists to catch, and a name that has since been
# committed is reported so the set shrinks instead of rotting.
KNOWN_UNTRACKED: frozenset[str] = frozenset(
    {
        "core/harness/env_sanitize.py",
        "core/harness/frustration.py",
        "core/harness/redaction.py",
        "core/harness/toolcall_anomaly.py",
        "core/providers/egress.py",
        "core/providers/envelope.py",
    }
)


def _live(text: str) -> str:
    """Drop strikethrough spans.

    A correction has to be able to *name* the path it retracted, which means
    writing a dead path down. ``~~...~~`` is this ledger's already-used mark
    for "kept for history, not a live claim", so those tokens are not claims
    to assert. Everything else still is.
    """
    return _STRIKE_RE.sub(" ", text)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _repo_path(token: str) -> tuple[str, str | None] | None:
    """A backticked token -> (repo-relative .py path, symbol) or None.

    Absolute Windows paths and bare identifiers are not landing points; only
    relative ``*.py`` paths (optionally ``path::symbol``) are.
    """
    token = token.strip()
    if not token or "\\" in token or re.match(r"^[A-Za-z]:", token):
        return None
    path, _, symbol = token.partition("::")
    path = path.strip()
    if not path.endswith(".py") or "/" not in path:
        return None
    # Prose writes a call as ``path::fn()``; what must exist in the source is
    # the *name*.  Strip a trailing empty call so a ledger row can read
    # naturally -- otherwise the gate hunts for a literal ``fn()`` and reports
    # against correct prose.  (Found exactly that way: on the row documenting
    # this very gate.)
    symbol = re.sub(r"\(\)$", "", symbol.strip()).strip()
    return path, (symbol or None)


def _present(path: str, symbol: str | None) -> str | None:
    """None when the claim holds, else why it does not."""
    target = ROOT / path
    if not target.is_file():
        return f"{path} does not exist"
    if symbol is not None:
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return f"{path} unreadable ({exc})"
        if symbol not in text:
            return f"{symbol} not found in {path}"
    return None


def _git(args: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Run git in this repo; None when git itself is unavailable."""
    try:
        return subprocess.run(
            ["git", "-C", str(ROOT), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return None


def git_state(path: str) -> str:
    """``tracked`` | ``ignored`` | ``untracked`` | ``unknown`` (no git on PATH).

    An existing file is not enough. A tracked gate (a pre-commit hook, say)
    that calls an untracked script looks healthy on the machine where the
    script happens to sit on disk, and is dead on every clone and on CI.

    ``git check-ignore`` is what keeps this honest: an ignored path is a
    deliberate "not part of this repo", so it is not an accident. Only
    *untracked and not ignored* is the accident.
    """
    tracked = _git(["ls-files", "--error-unmatch", "--", path])
    if tracked is None:
        return "unknown"
    if tracked.returncode == 0:
        return "tracked"
    ignored = _git(["check-ignore", "--quiet", "--", path])
    if ignored is not None and ignored.returncode == 0:
        return "ignored"
    return "untracked"


def check(ledger: Path) -> list[str]:
    rows = [
        ln
        for ln in ledger.read_text(encoding="utf-8").splitlines()
        if _ROW_RE.match(ln)
    ]
    failures: list[str] = []
    landings: list[tuple[str, str]] = []

    for line in rows:
        cells = _cells(line)
        if len(cells) < 5:
            continue
        name, note = cells[1], cells[-1]
        if _APPLIED not in line:
            continue
        for token in _TICKED_RE.findall(_live(note)):
            claim = _repo_path(token)
            if claim is None:
                continue
            path, symbol = claim
            why = _present(path, symbol)
            if why is not None:
                failures.append(f"[{cells[0]}] {name}: {why}")
            else:
                landings.append((name, path))

    for marker, path, symbol in LANDING_ASSERTIONS:
        matching = [ln for ln in rows if marker in ln]
        if not matching:
            failures.append(f"assertion marker {marker!r} is gone from the ledger")
            continue
        row = matching[0]
        why = _present(path, symbol)
        claims_applied = _APPLIED in row
        claims_pending = _PENDING in row
        if why is None:
            landings.append((marker, path))
            if claims_pending:
                failures.append(
                    f"[stale status] {marker}: marked pending but {path} already has "
                    f"{symbol or 'it'}"
                )
        elif claims_applied:
            failures.append(f"[stale claim] {marker}: marked applied but {why}")

    seen: set[str] = set()
    for name, path in landings:
        if path in seen:
            continue
        seen.add(path)
        state = git_state(path)
        if state == "untracked" and path not in KNOWN_UNTRACKED:
            failures.append(f"[not in git] {name}: {path} is untracked and not ignored")
        elif state == "tracked" and path in KNOWN_UNTRACKED:
            print(
                f"[note] {path} is tracked now -- drop it from KNOWN_UNTRACKED",
                file=sys.stderr,
            )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ledger", default=os.environ.get("DEEPCODE_SYNC_LEDGER", ""))
    parser.add_argument(
        "--require-ledger",
        action="store_true",
        help="fail instead of skipping when the ledger is not present",
    )
    args = parser.parse_args(argv)

    if not args.ledger:
        print(
            "[skip] no ledger given (--ledger or DEEPCODE_SYNC_LEDGER); nothing checked"
        )
        return 0
    ledger = Path(args.ledger)
    if not ledger.is_file():
        message = f"ledger not found: {ledger}"
        if args.require_ledger:
            print(f"[X] {message}", file=sys.stderr)
            return 2
        print(f"[skip] {message}; nothing checked")
        return 0

    failures = check(ledger)
    if failures:
        print(f"[X] {len(failures)} ledger claim(s) do not hold:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    print(f"[OK] ledger landings verified: {ledger}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
