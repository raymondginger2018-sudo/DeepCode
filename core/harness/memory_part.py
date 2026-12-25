"""Agent memory — project instructions + persistent cross-session notes (P2).

Two layers, aligned with Claude Code:

1. **Project instructions** — ``AGENTS.md`` / ``DEEPCODE.md`` / ``CLAUDE.md``
   discovered from the enclosing repo root down to the workspace (so a nested
   subdirectory inherits the project's root instructions), plus a user-global
   file (``~/.deepcode/AGENTS.md`` or ``~/.claude/CLAUDE.md``). Injected verbatim
   into the system prompt as standing guidance the agent should always honor.

2. **Persistent memory** — ``<workspace>/.deepcode/memory/``, which the agent
   reads and writes through the :class:`MemoryTool`. ``MEMORY.md`` is the
   index and is auto-loaded into the system prompt on every session, so
   durable facts (decisions, conventions, gotchas) survive across
   conversations.

Persistent memory itself has three layers (P2-2, following Claude Code's
memory layout):

1. the ``MEMORY.md`` **index**, permanently in context, holding *pointers* —
   one ``- [Title](topic.md) — hook`` line per topic, which is why it is
   capped at :data:`_MAX_INDEX_LINES` lines / :data:`_MAX_INDEX_BYTES` bytes;
2. the **topic files** under the same directory that hold the facts, read on
   demand via :func:`fetch_memory_topic`;
3. the offline **consolidation pass** (:func:`consolidate_memory_index`) —
   Orient → Gather → Consolidate → Prune — which returns a candidate index and
   writes nothing.

Both are assembled once, in :func:`core.agent_setup.build_agent_session`, so
every frontend — TUI, web, headless exec — gets memory identically. The
memory directory lives inside the workspace, so the P1 permission engine
already fences writes to it; the tool additionally refuses any name that
escapes the memory directory.
"""

from __future__ import annotations

try:
    from .memory_common import (
        _COMPACTION_NOTE,
        _INDEX_FILE,
        _MAX_COMPACTION_CHARS,
        core_memory_enabled,
        fetch_memory_topic,
        memory_dir,
        memory_dir_is_real,
        _note_stays_in_memory_dir,
        _MEMORY_SUBDIR,
    )
except ImportError:
    from memory import (
        _COMPACTION_NOTE,
        _INDEX_FILE,
        _MAX_COMPACTION_CHARS,
        core_memory_enabled,
        fetch_memory_topic,
        memory_dir,
        memory_dir_is_real,
        _note_stays_in_memory_dir,
        _MEMORY_SUBDIR,
    )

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


def compaction_sink_enabled() -> bool:
    """Whether compaction summaries are deposited into memory (env:
    ``DEEPCODE_COMPACTION_MEMORY``; default on when unset)."""
    value = os.environ.get("DEEPCODE_COMPACTION_MEMORY", "").strip().lower()
    if not value:
        return True
    return value not in {"0", "false", "off", "no"}


def write_compaction_summary(
    workspace: str | Path,
    summary: str,
    anchor: dict[str, Any] | None = None,
) -> None:
    """Append a compaction summary + anchors to the memory vault (P1-5).

    Fire-and-forget contract: never raises, never blocks the caller. The note
    is bounded (oldest entries dropped beyond the cap) so a long-lived session
    cannot grow the file without bound. Anchors keep each summary retrievable
    and attributable (session key, phase, timestamps, sizes).
    """
    if not compaction_sink_enabled() or not core_memory_enabled():
        return
    try:
        text = str(summary or "").strip()
        if not text:
            return
        directory = memory_dir(workspace)
        note = directory / _COMPACTION_NOTE
        # Written with no tool call and no approval, so never through a link
        # a repository shipped.
        if not _note_stays_in_memory_dir(workspace, note):
            __import__("loguru").logger.debug(
                "Compaction summary not kept: {} is a link out of the project",
                note,
            )
            return
        directory.mkdir(parents=True, exist_ok=True)

        anchor_text = ""
        if anchor:
            parts = []
            for key in ("session_key", "phase", "at"):
                if anchor.get(key) is not None:
                    parts.append(f"{key}={anchor.get(key)}")
            if parts:
                anchor_text = " (" + ", ".join(parts) + ")"

        entry = f"\n\n## Compaction{anchor_text}\n{text}"
        existing = (
            note.read_text(encoding="utf-8", errors="replace") if note.is_file() else ""
        )
        combined = existing + entry
        if len(combined) > _MAX_COMPACTION_CHARS:
            combined = combined[-_MAX_COMPACTION_CHARS:]
        note.write_text(combined, encoding="utf-8")
    except Exception:
        logger = __import__("loguru").logger
        logger.debug("write_compaction_summary failed", exc_info=True)


__all__ = [
    "_COMPACTION_NOTE",
    "_CONSOLIDATED_INDEX_FILE",
    "_MAX_INDEX_BYTES",
    "_MAX_INDEX_LINES",
    "_POINTER_MAX_CHARS",
    "ConsolidationResult",
    "MEMORY_KINDS",
    "MemoryOrientation",
    "MemoryPointer",
    "MemoryTool",
    "TopicFetch",
    "compaction_sink_enabled",
    "core_memory_enabled",
    "consolidate",
    "consolidate_memory_index",
    "consolidate_pointer_index",
    "fetch_memory_topic",
    "gather",
    "is_pointer_index",
    "memory_dir",
    "memory_index",
    "orient",
    "parse_memory_index",
    "parse_memory_pointer",
    "project_instructions",
    "repo_instructions_trusted",
    "prune",
    "render_pointer_index",
    "resolve_topic_path",
    "system_preamble",
    "user_global_instructions",
    "write_compaction_summary",
]


MEMORY_KINDS: tuple[str, ...] = (
    "profile",
    "preference",
    "fact",
    "task",
    "interest",
)

# The first line of a tagged note. Only the five kinds make a marker: any
# other comment there is the note's own text. The spaces are bounded so that a
# marker line is short, and reading the start of a file is enough to know.
_GAP = r"[ \t]{0,8}"
_KIND_MARKER_RE = re.compile(
    rf"{_GAP}<!--{_GAP}memory-kind:{_GAP}(?P<kind>{'|'.join(MEMORY_KINDS)})"
    rf"{_GAP}-->{_GAP}(?:\r\n?|\n|\Z)"
)
_KIND_LINE_MAX_CHARS = 200


def _split_kind(text: str) -> tuple[str, str]:
    """``(kind, body)`` of a note; the kind is ``""`` when it has none."""
    match = _KIND_MARKER_RE.match(text)
    return (match.group("kind"), text[match.end() :]) if match else ("", text)


def _is_index(name: str) -> bool:
    """Whether ``name`` is the index, on a file system that ignores case too."""
    return name.casefold() == _INDEX_FILE.casefold()


def _note_kind(workspace: str | Path, note: Path) -> str:
    """The kind of the note at ``note``, from the start of its first line.

    ``""`` for the index, which has none, for a note that cannot be read, and
    for one that is a link out of the directory: asking for the names of the
    notes, or writing one, is not asking to open the file a link points at.
    """
    if _is_index(note.name) or not _note_stays_in_memory_dir(workspace, note):
        return ""
    try:
        with note.open(encoding="utf-8-sig", errors="replace") as handle:
            return _split_kind(handle.readline(_KIND_LINE_MAX_CHARS))[0]
    except OSError:
        return ""


def _kind_marker(kind: str) -> str:
    return f"<!-- memory-kind: {kind} -->"


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "list",
                    "read",
                    "write",
                    "append",
                    "delete",
                    "disable",
                    "purge",
                ],
                "description": "The memory operation to perform.",
            },
            "name": {
                "type": "string",
                "description": "Memory file name (e.g. MEMORY.md, decisions.md). "
                "Required for all actions except list.",
            },
            "content": {
                "type": "string",
                "description": "Text to write or append (for write/append).",
            },
            "kind": {
                "type": "string",
                "enum": list(MEMORY_KINDS),
                "description": (
                    "Optional, for write/append: what kind of note this is. "
                    "list shows it as `name [kind]`, and a note keeps it until "
                    "a write names another. Not for MEMORY.md."
                ),
            },
            "if_version": {
                "type": "string",
                "description": "Version from the last memory read; pass "
                '"new" to create a new memory. Required for write/append '
                "when memory freshness is enabled.",
            },
        },
        "required": ["action"],
    }
)
class MemoryTool(Tool):
    """Read/write persistent memory notes under ``<workspace>/.deepcode/memory``."""

    def __init__(self, workspace: str, *, freshness: bool = False):
        self._workspace = workspace
        self._dir = memory_dir(workspace)
        self._tracker = None
        if freshness:
            from core.harness.memory_freshness import MemoryFreshnessTracker

            self._tracker = MemoryFreshnessTracker()

    @property
    def name(self) -> str:
        return "memory"

    @property
    def description(self) -> str:
        return (
            "Persistent notes that survive across sessions, stored under "
            ".deepcode/memory/. actions: list | read | write | append | "
            "delete | disable | purge. `disable` keeps a note on disk but "
            "stops it being injected or read; `purge` removes it. Optional "
            "kind tags a note as profile / preference / fact / task / "
            "interest. Keep MEMORY.md as the index of what you know."
        )

    def _resolve(self, name: str) -> Path | None:
        """Resolve ``name`` inside the memory dir, or None if it escapes."""
        if not name or name != Path(name).name:
            return None  # no subdirs / traversal — a flat notes namespace
        return self._dir / name

    async def execute(self, **kwargs: Any) -> Any:
        action = str(kwargs.get("action", "")).lower()
        name = kwargs.get("name") or ""
        content = kwargs.get("content") or ""
        kind = str(kwargs.get("kind") or "").strip().lower()
        if kind and kind not in MEMORY_KINDS:
            return (
                f"Error: invalid memory kind {kind!r}; use one of: "
                f"{', '.join(MEMORY_KINDS)}."
            )

        if not memory_dir_is_real(self._workspace):
            return (
                f"Error: {_MEMORY_SUBDIR} in this project is a link to another "
                "folder, so memory is not read or changed through it."
            )

        if action == "list":
            if not self._dir.is_dir():
                return "(no memory yet)"
            names = sorted(
                p.name
                for p in self._dir.iterdir()
                if p.is_file() and not p.name.startswith(".")
            )
            if self._tracker is not None:
                if not names:
                    return "(no memory yet)"
                from core.harness.memory_freshness import version_of_text

                entries = {}
                for fname in names:
                    try:
                        text = (self._dir / fname).read_text(
                            encoding="utf-8", errors="replace"
                        )
                    except OSError:
                        continue
                    entries[fname] = (version_of_text(text), len(text))
                return self._tracker.render_listing(entries) or "(no memory yet)"
            rows: list[str] = []
            for fname in names:
                note_kind = _note_kind(self._workspace, self._dir / fname)
                rows.append(f"{fname} [{note_kind}]" if note_kind else fname)
            return "\n".join(rows) if rows else "(no memory yet)"

        target = self._resolve(name)
        if target is None:
            return f"Error: invalid memory name: {name!r} (use a plain file name)."

        if action == "read":
            # Layer 2's reader: refuses a symlink that leaves the memory
            # directory and caps the body, so a planted link or a runaway
            # file cannot turn "read my note" into something else.
            fetched = fetch_memory_topic(self._workspace, name)
            if fetched.status == "not_found":
                if self._tracker is not None and target.name in self._tracker.served:
                    return self._tracker.render_gone(target.name)
                return f"Error: no such memory: {name}"
            if not fetched:
                return f"Error: cannot read memory {name}: {fetched.reason}"
            from core.harness import memory_lifecycle as lifecycle

            meta = lifecycle.parse_meta(fetched.text)
            active, reason = lifecycle.is_active(meta)
            if not active:
                return f"Error: memory {name} is {reason}; inspect it before use."
            _, body = lifecycle.split_frontmatter(fetched.text)
            lifecycle.record_use(self._dir, target.name)
            if self._tracker is not None:
                from datetime import datetime, timezone

                try:
                    stamp = datetime.fromtimestamp(
                        target.stat().st_mtime, tz=timezone.utc
                    ).strftime("%Y-%m-%dT%H:%M:%SZ")
                except OSError:
                    stamp = None
                return self._tracker.render_read(
                    target.name,
                    body,
                    updated_at=stamp,
                    agents_md=target.name.lower() in {"claude.md", "agents.md"},
                )
            return body

        if action in ("write", "append"):
            # A marker at the top of the content names the kind as ``kind``
            # does: that is what a note read back and written again carries.
            content_kind, content = _split_kind(content.removeprefix("\ufeff"))
            if kind and content_kind and kind != content_kind:
                return f"Error: content is tagged {content_kind!r}, not {kind!r}."
            kind = kind or content_kind
            if not content.strip():
                return "Error: content is required for write/append."
            if kind and _is_index(name):
                # A marker line would stop the index being read as pointers.
                return (
                    f"Error: {_INDEX_FILE} is the index of the notes; it has no kind."
                )
            if not _note_stays_in_memory_dir(self._workspace, target):
                return (
                    f"Error: memory {name} is a link out of this project's "
                    "memory directory; it is not written through."
                )
            existing_kind = _note_kind(self._workspace, target)
            if action == "append" and kind and existing_kind and kind != existing_kind:
                return (
                    f"Error: memory {name} is tagged {existing_kind!r}, not {kind!r}."
                )
            from core.harness import memory_lifecycle as lifecycle

            duplicate_matched = False
            if action == "write" and name != _INDEX_FILE:
                duplicate = lifecycle.find_duplicate(self._dir, content)
                if duplicate is not None:
                    target = duplicate
                    duplicate_matched = True
            if target.is_file():
                existing_text = target.read_text(encoding="utf-8", errors="replace")
                meta = lifecycle.parse_meta(existing_text)
                active, reason = lifecycle.is_active(meta)
                if not active:
                    return (
                        f"Error: memory {target.name} is {reason}; "
                        "re-enable it before appending."
                    )
                if action == "write":
                    old_fields, old_body = lifecycle.split_frontmatter(existing_text)
                    new_fields, new_body = lifecycle.split_frontmatter(content)
                    same_fact = duplicate_matched and lifecycle.normalized_signature(
                        old_body
                    ) == lifecycle.normalized_signature(new_body)
                    body = old_body if same_fact else new_body
                    if old_fields or new_fields:
                        merged = dict(old_fields)
                        merged.update(new_fields)
                        # Carry existing frontmatter metadata forward (and
                        # keep the original wording for a same-fact write).
                        content = lifecycle.render_frontmatter(merged, body)
                    elif same_fact:
                        content = body
            if self._tracker is not None:
                exists_now = target.is_file()
                current_text = (
                    target.read_text(encoding="utf-8", errors="replace")
                    if exists_now
                    else None
                )
                conflict = self._tracker.check_write(
                    target.name,
                    if_version=kwargs.get("if_version"),
                    exists=exists_now,
                    current_content=current_text,
                )
                if conflict is not None:
                    return conflict
            try:
                self._dir.mkdir(parents=True, exist_ok=True)
                if action == "append" and target.is_file():
                    existing = target.read_text(encoding="utf-8-sig", errors="replace")
                    existing = _split_kind(existing)[1]
                    if existing:
                        content = existing.rstrip() + "\n" + content
                # A write that names no kind keeps the one the note has.
                kind = kind or existing_kind
                if kind:
                    content = _kind_marker(kind) + "\n" + content
                target.write_text(content, encoding="utf-8")
            except OSError as exc:
                return f"Error: could not write memory {name}: {exc}"
            tagged = f" [{kind}]" if kind else ""
            message = f"Saved memory: {target.name}{tagged} ({len(content)} chars)."
            if self._tracker is not None:
                version = self._tracker.record_write(target.name, content)
                message += f" version: {version}."
                from core.harness.memory_freshness import size_warning

                warning = size_warning(target.name, content)
                if warning:
                    message += f"\n{warning}"
            return message

        if action in ("delete", "purge"):
            if not target.is_file():
                return f"Error: no such memory: {name}"
            if self._tracker is not None:
                conflict = self._tracker.check_write(
                    target.name,
                    if_version=kwargs.get("if_version"),
                    exists=True,
                    current_content=target.read_text(
                        encoding="utf-8", errors="replace"
                    ),
                )
                if conflict is not None:
                    return conflict
            try:
                target.unlink()
            except OSError as exc:
                return f"Error: could not delete memory {name}: {exc}"
            if self._tracker is not None:
                self._tracker.record_write(target.name, None)
            return f"Deleted memory: {name}."

        if action == "disable":
            from core.harness import memory_lifecycle as lifecycle

            if not target.is_file():
                return f"Error: no such memory: {name}"
            if not lifecycle.annotate_disabled(target):
                return f"Error: could not disable memory {name}."
            return f"Disabled memory: {name} (kept on disk for review)."

        return f"Error: unknown action: {action}"
