"""Shared constants/types for memory and its split modules."""

from __future__ import annotations

from __future__ import annotations
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from core.agent_runtime.tools.base import Tool, tool_parameters
from core.harness.repo_instructions import (
    format_repo_instructions,
    repo_instructions_trusted,
)
from core.harness.untrusted import (
    frame_untrusted as _frame_data_block,
)


_COMPACTION_NOTE = "compactions.md"


_INDEX_FILE = "MEMORY.md"


_MAX_COMPACTION_CHARS = 32_000


def core_memory_enabled() -> bool:
    """Whether the workspace memory layer is active (env: ``DEEPCODE_CORE_MEMORY``).

    Unset/empty means on; an explicit falsy value (``0``/``off``/``false``/``no``)
    retires the Claude-Code-style layer: the index and the memory-tool prompt
    are left out of the preamble, and the memory/session-summary tools plus the
    side-query hooks are not registered.
    """
    value = os.environ.get(_CORE_MEMORY_ENV, "").strip().lower()
    if not value:
        return True
    return value not in {"0", "false", "off", "no"}


def fetch_memory_topic(workspace: str | Path, reference: str) -> TopicFetch:
    """Read one topic file named by an index pointer (layer 2's reader).

    Never raises. A missing topic returns ``status='not_found'`` so a caller
    can fall back to the index alone; a reference that would leave the memory
    root returns ``status='refused'`` and no text at all. The body is capped
    (:data:`_TOPIC_BODY_MAX_CHARS`) because "on demand" must not mean "whatever
    size the file happens to be".
    """
    name = str(reference or "").strip()
    reason = _topic_refusal_reason(name)
    if reason:
        return TopicFetch(False, "refused", name, reason=reason)
    if not memory_dir_is_real(workspace):
        return TopicFetch(
            False,
            "refused",
            name,
            reason="the memory directory is a link to another folder",
        )
    path = resolve_topic_path(workspace, name)
    if path is None:
        return TopicFetch(
            False,
            "refused",
            name,
            reason="topic reference escapes the memory directory",
        )
    if not path.is_file():
        return TopicFetch(
            False,
            "not_found",
            name,
            reason=f"no topic file at {_MEMORY_SUBDIR}/{path.name}",
        )
    try:
        text = _read_capped(path, _TOPIC_BODY_MAX_CHARS)
    except OSError as exc:  # pragma: no cover - _read_capped already guards
        return TopicFetch(False, "error", name, reason=f"unreadable topic: {exc}")
    if not text.strip():
        return TopicFetch(
            False,
            "not_found",
            name,
            reason=f"topic file {path.name} is empty",
        )
    return TopicFetch(True, "ok", name, text=text)


def memory_dir(workspace: str | Path) -> Path:
    return Path(workspace) / _MEMORY_SUBDIR


def memory_dir_is_real(workspace: str | Path) -> bool:
    """Whether the project's memory directory is a directory of the project.

    A repository can ship ``.deepcode`` or ``.deepcode/memory`` as a link, and
    notes would then be read, written and deleted wherever it points: another
    folder of the project (``.git/hooks``) or any folder of the user's. A
    directory that does not exist yet is fine; it is created as a real one.
    """
    try:
        expected = Path(workspace).resolve() / _MEMORY_SUBDIR
        return memory_dir(workspace).resolve() == expected
    except (OSError, RuntimeError):
        return False


def _note_stays_in_memory_dir(workspace: str | Path, note: Path) -> bool:
    """Whether ``note`` is a file of the project's memory directory.

    False when the directory is not the project's own
    (:func:`memory_dir_is_real`) or the note is a link to a file outside it.
    Asked before a note is written, and before one is read without the user
    or the model having asked for that file: the index put into every
    Session's prompt, and the topic files the tidy-up pass reads.
    """
    if not memory_dir_is_real(workspace):
        return False
    try:
        return note.resolve().parent == memory_dir(workspace).resolve()
    except (OSError, RuntimeError):
        return False


@dataclass(frozen=True)
class TopicFetch:
    """Result of reading one topic file.

    ``status`` is ``ok`` / ``not_found`` / ``refused`` / ``error``. A topic that
    is missing (or empty) is deliberately *not* an exception: an index that
    points at a topic nobody has written yet degrades to index-only mode, which
    is exactly what the pre-P2-2 behaviour was.
    """

    ok: bool
    status: str
    name: str
    text: str = ""
    reason: str = ""

    def __bool__(self) -> bool:
        return self.ok


_CORE_MEMORY_ENV = "DEEPCODE_CORE_MEMORY"


_MEMORY_SUBDIR = ".deepcode/memory"


_TOPIC_BODY_MAX_CHARS = 32_000


def _read_capped(path: Path, cap: int) -> str:
    try:
        # ``-sig``: without the byte order mark some editors save in front.
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""
    return text[:cap] + "\n" + _TRUNCATION_MARK if len(text) > cap else text


def _topic_refusal_reason(reference: str) -> str:
    """Why ``reference`` may not be resolved, or ``''`` when it may be."""
    ref = str(reference or "").strip()
    if not ref:
        return "empty topic reference"
    if "\x00" in ref:
        return "topic reference contains a NUL byte"
    if ":" in ref:
        # Windows drive-relative paths (``C:notes.md``) and alternate data
        # streams (``notes.md::$DATA``) both hide behind a colon.
        return "topic reference contains ':'"
    # Normalize separators so ``..\\x`` cannot slip past on POSIX, where a
    # backslash is an ordinary filename character.
    normalized = ref.replace("\\", "/")
    if normalized.startswith("/"):
        return "absolute topic paths are refused"
    if ".." in [part for part in normalized.split("/") if part]:
        return "topic reference may not contain '..'"
    return ""


def resolve_topic_path(workspace: str | Path, reference: str) -> Path | None:
    """The absolute topic path for ``reference``, or ``None`` when refused.

    Refused covers an empty reference, an absolute or drive-qualified path, any
    ``..`` component, and anything that — after symlinks are resolved — is not
    strictly inside the memory directory. Symlinks matter: a link planted in the
    memory directory would otherwise make an in-root reference read an
    out-of-root file.
    """
    if _topic_refusal_reason(reference):
        return None
    normalized = str(reference).strip().replace("\\", "/")
    root = memory_dir(workspace).resolve()
    try:
        candidate = (root / normalized).resolve()
    except (OSError, RuntimeError):
        return None
    if candidate == root or not candidate.is_relative_to(root):
        return None
    return candidate


_TRUNCATION_MARK = "…[truncated]"
