"""Goal handoff and loop-control files kept inside a workspace.

Design borrowed from Anthropic's ``cwc-long-running-agents`` (Apache-2.0):
fresh-context continuations need an agent-maintained progress handoff, a
one-shot steering note, and a kill switch that stops the unattended loop.
DEEPCODE keeps these files under ``<workspace>/.deepcode/goal/`` so they never
collide with repository files:

- ``PROGRESS.md`` — handoff notes; latest bounded content is injected into the
  next Goal continuation prompt and the agent is asked to keep it current.
- ``STEER.md`` — one-shot guidance for the next continuation; consumed (renamed
  to ``STEER.consumed.md``) when a continuation prompt is built.
- ``AGENT_STOP`` — while present, automatic Goal continuation stops and the
  Goal is blocked with the file's content as the reason.

Every helper is fail-safe: missing files read as empty, and write errors are
logged instead of breaking the Goal lifecycle.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

GOAL_CONTROL_DIR = Path(".deepcode") / "goal"
PROGRESS_FILENAME = "PROGRESS.md"
STOP_FILENAME = "AGENT_STOP"
STEER_FILENAME = "STEER.md"
STEER_CONSUMED_FILENAME = "STEER.consumed.md"

MAX_HANDOFF_CHARS = 6_000
MAX_PROMPT_HANDOFF_CHARS = 4_000
MAX_STEER_CHARS = 2_000
MAX_STOP_CHARS = 500

_HANDOFF_INSTRUCTIONS = (
    "## Goal handoff\n"
    "This Goal may resume in a fresh context with no memory of earlier turns.\n"
    "Read `.deepcode/goal/PROGRESS.md` (its latest content is below when present) "
    "and keep it current with the write tool: what is done, the concrete "
    "evidence for each finished requirement, what is left, and the next step.\n"
    "Treat completion as unproven until fresh evidence verifies every "
    "requirement; never rely on an earlier claim or summary as proof."
)


def control_dir(workspace: str | Path | None) -> Path | None:
    if workspace is None:
        return None
    return Path(workspace) / GOAL_CONTROL_DIR


def _read_bounded(path: Path, max_chars: int) -> str:
    try:
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        logger.info("Could not read Goal control file %s: %s", path, exc)
        return ""
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "\n… (truncated)"
    return text


def read_handoff(
    workspace: str | Path | None,
    *,
    max_chars: int = MAX_PROMPT_HANDOFF_CHARS,
) -> str:
    directory = control_dir(workspace)
    if directory is None:
        return ""
    return _read_bounded(directory / PROGRESS_FILENAME, max_chars)


def stop_requested(workspace: str | Path | None) -> str | None:
    """Return the kill-switch reason, or ``None`` when no stop is requested."""

    directory = control_dir(workspace)
    if directory is None:
        return None
    path = directory / STOP_FILENAME
    try:
        if not path.is_file():
            return None
        detail = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        logger.info("Could not read Goal stop file %s: %s", path, exc)
        return None
    if not detail:
        return "AGENT_STOP is present"
    return detail[:MAX_STOP_CHARS]


def read_steer(workspace: str | Path | None) -> str:
    directory = control_dir(workspace)
    if directory is None:
        return ""
    return _read_bounded(directory / STEER_FILENAME, MAX_STEER_CHARS)


def consume_steer(workspace: str | Path | None) -> str:
    """Read one-shot steering and retire the file so it applies only once."""

    directory = control_dir(workspace)
    if directory is None:
        return ""
    path = directory / STEER_FILENAME
    content = _read_bounded(path, MAX_STEER_CHARS)
    if not path.is_file():
        return content
    target = directory / STEER_CONSUMED_FILENAME
    try:
        os.replace(path, target)
    except OSError as exc:
        logger.info("Could not archive consumed steer file %s: %s", path, exc)
        try:
            path.unlink()
        except OSError:
            pass
    return content


def write_handoff(
    workspace: str | Path | None,
    content: str,
    *,
    max_chars: int = MAX_HANDOFF_CHARS,
) -> Path | None:
    """Atomically write the handoff file; returns its path or ``None``."""

    directory = control_dir(workspace)
    if directory is None:
        return None
    path = directory / PROGRESS_FILENAME
    bounded = content.strip()[:max_chars]
    temp = directory / f".{PROGRESS_FILENAME}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        temp.write_text(bounded + "\n", encoding="utf-8")
        os.replace(temp, path)
    except OSError as exc:
        logger.warning("Could not write Goal handoff %s: %s", path, exc)
        try:
            temp.unlink()
        except OSError:
            pass
        return None
    return path


def write_handoff_snapshot(
    workspace: str | Path | None,
    *,
    goal_id: str,
    objective: str,
    status: str,
    reason: str,
    note: str = "",
) -> Path | None:
    """Record a harness stop/completion snapshot, preserving agent notes."""

    existing = read_handoff(workspace, max_chars=MAX_HANDOFF_CHARS)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    lines = [
        f"### Harness snapshot — {status} ({stamp})",
        f"- Goal: `{goal_id}`",
        f"- Objective: {objective}",
        f"- Reason: {reason}",
    ]
    if note.strip():
        lines.append(f"- Note: {note.strip()}")
    snapshot = "\n".join(lines)
    combined = f"{existing}\n\n{snapshot}" if existing else f"# Goal handoff\n\n{snapshot}"
    if len(combined) > MAX_HANDOFF_CHARS:
        combined = combined[-MAX_HANDOFF_CHARS:]
    return write_handoff(workspace, combined, max_chars=MAX_HANDOFF_CHARS)


def handoff_prompt_section(
    workspace: str | Path | None,
    *,
    consume_steer_note: bool = False,
) -> str:
    """Prompt addendum with steering, handoff instructions, current handoff."""

    if workspace is None:
        return ""
    parts: list[str] = []
    steer = (
        consume_steer(workspace) if consume_steer_note else read_steer(workspace)
    )
    if steer:
        parts.append(
            "## User steering (.deepcode/goal/STEER.md)\n"
            "Apply this guidance in this continuation:\n\n"
            f"{steer}"
        )
    parts.append(_HANDOFF_INSTRUCTIONS)
    handoff = read_handoff(workspace)
    if handoff:
        parts.append(f"### Current PROGRESS.md\n{handoff}")
    return "\n\n".join(parts)


__all__ = [
    "GOAL_CONTROL_DIR",
    "MAX_HANDOFF_CHARS",
    "MAX_PROMPT_HANDOFF_CHARS",
    "MAX_STEER_CHARS",
    "PROGRESS_FILENAME",
    "STEER_CONSUMED_FILENAME",
    "STEER_FILENAME",
    "STOP_FILENAME",
    "consume_steer",
    "control_dir",
    "handoff_prompt_section",
    "read_handoff",
    "read_steer",
    "stop_requested",
    "write_handoff",
    "write_handoff_snapshot",
]
