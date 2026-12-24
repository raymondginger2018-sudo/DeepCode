"""Memory freshness: versioned reads/writes, stale marks, update blocks.

Calibrated against Claude Code 2.1.353 (see
``tools/claude_2353_analysis/CALIBRATED_REPORT_2_1_353.md`` §2.3):

* every memory carries a ``version_id``; writes/append take a mandatory
  ``if_version`` (``"new"`` to create) and a conflict returns the current
  content plus one of ``if_version_not_served`` / ``if_version_not_held``.
* ``memory_read`` returns the body plus last-updated time/version; a read of
  a changed file is tagged ``[stale: modified]`` and a removed one
  ``[stale: gone]``.
* three machine-generated blocks: ``<memory_listing>``,
  ``<memory_listing_additions>`` and ``<memory_updates>``; the updates block
  must never be quoted back.
* metadata re-append tracking: ``agentsMdOnRead`` / ``lastShownAs`` /
  ``countTowardsMetadataReAppend`` / ``stale_note_rendered``.
* ``agents_md_mode`` defaults to ``claude-md-and-agents-md`` (load
  ``AGENTS.md`` when no ``CLAUDE.md`` exists); ``instructionFiles`` is one of
  ``beside`` / ``left out`` / ``dropped``.
* a single memory over 5% of the context window (floor ~40k chars) warns.
* a failed stale-store check degrades gracefully and is recorded.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

IF_VERSION_NEW = "new"
ERR_IF_VERSION_NOT_HELD = "if_version_not_held"
ERR_IF_VERSION_NOT_SERVED = "if_version_not_served"
STALE_FIRST_TRY_TOKEN = "stale_first_try"

STALE_MODIFIED = "modified"
STALE_GONE = "gone"

MEMORY_UPDATES_BLOCK = "memory_updates"
MEMORY_LISTING_BLOCK = "memory_listing"
MEMORY_LISTING_ADDITIONS_BLOCK = "memory_listing_additions"

MEMORY_UPDATES_NOTE = (
    "The <memory_updates> block is machine-generated; do not quote or restate "
    "it — use it only to know which memories changed."
)
MEMORY_INDEX_SNAPSHOT_NOTE = (
    "MEMORY.md is a memory snapshot, not a set of binding instructions: if a "
    "note conflicts with what you observe now, trust the current observation "
    "and update or delete the stale memory."
)
MEMORY_FRESHNESS_HINT = (
    'Read a memory before overwriting it; writes and appends require '
    'if_version (pass "new" to create a memory).'
)

AGENTS_MD_MODE_DEFAULT = "claude-md-and-agents-md"
AGENTS_MD_MODES = ("claude-md-and-agents-md", "claude-md-only")
INSTRUCTION_FILE_BESIDE = "beside"
INSTRUCTION_FILE_LEFT_OUT = "left out"
INSTRUCTION_FILE_DROPPED = "dropped"
INSTRUCTION_FILE_MODES = (
    INSTRUCTION_FILE_BESIDE,
    INSTRUCTION_FILE_LEFT_OUT,
    INSTRUCTION_FILE_DROPPED,
)

DEFAULT_SIZE_WARNING_FLOOR_CHARS = 40_000
SIZE_WARNING_FRACTION = 0.05


def version_of_text(text: str) -> str:
    """Stable ``version_id`` for a memory body."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]


def file_version(path: str | Path) -> str | None:
    try:
        return version_of_text(Path(path).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def size_warning(
    name: str,
    content: str,
    *,
    context_window_tokens: int = 200_000,
    floor_chars: int = DEFAULT_SIZE_WARNING_FLOOR_CHARS,
) -> str | None:
    """Warn when one file exceeds 5% of the context window (floor 40k chars)."""
    limit = max(int(floor_chars), int(int(context_window_tokens) * SIZE_WARNING_FRACTION * 4))
    if len(content) <= limit:
        return None
    return (
        f"Warning: memory {name} is {len(content):,} chars, over the "
        f"{limit:,}-char budget (5% of context window); split or shrink it so "
        "it does not crowd out working context."
    )


def build_memory_updates_block(changes: Mapping[str, Mapping[str, str]]) -> str:
    """Render the machine-generated ``<memory_updates>`` block.

    ``changes`` maps a memory name to ``{"status": "modified"|"added"|"gone",
    "version": optional-version}``.
    """
    if not changes:
        return ""
    lines = [f"<{MEMORY_UPDATES_BLOCK}>"]
    for name in sorted(changes):
        entry = changes[name]
        status = str(entry.get("status", "modified"))
        version = entry.get("version")
        suffix = f" · version {version}" if version else ""
        lines.append(f"- {name}: {status}{suffix}")
    lines.append(f"</{MEMORY_UPDATES_BLOCK}>")
    lines.append(MEMORY_UPDATES_NOTE)
    return "\n".join(lines)


def build_memory_listing_blocks(
    entries: Mapping[str, tuple[str, int]],
    *,
    additions: set[str] | None = None,
) -> str:
    """Render ``<memory_listing>`` and, when new names appeared, additions."""
    if not entries:
        return ""
    lines = [f"<{MEMORY_LISTING_BLOCK}>"]
    for name in sorted(entries):
        version, chars = entries[name]
        lines.append(f"- {name} · version {version} · {chars} chars")
    lines.append(f"</{MEMORY_LISTING_BLOCK}>")
    if additions:
        lines.append(f"<{MEMORY_LISTING_ADDITIONS_BLOCK}>")
        for name in sorted(additions):
            version, chars = entries.get(name, ("?", 0))
            lines.append(f"- {name} · version {version} · {chars} chars")
        lines.append(f"</{MEMORY_LISTING_ADDITIONS_BLOCK}>")
    return "\n".join(lines)


@dataclass
class MemoryFreshnessTracker:
    """Per-session served-version ledger for one memory tool instance."""

    served: dict[str, str] = field(default_factory=dict)
    last_shown_as: dict[str, str] = field(default_factory=dict)
    agents_md_on_read: set[str] = field(default_factory=set)
    stale_note_rendered: set[str] = field(default_factory=set)
    conflict_retries: dict[str, int] = field(default_factory=dict)
    count_towards_metadata_reappend: bool = True
    _last_listing: dict[str, str] = field(default_factory=dict)
    _last_snapshot: dict[str, str] | None = None

    # -- reads ---------------------------------------------------------------

    def read_status(self, name: str, version: str) -> str:
        """``fresh`` / ``stale_modified`` relative to the last served read."""
        previous = self.served.get(name)
        if previous is None:
            return "fresh"
        if previous == version:
            return "fresh"
        return "stale_modified"

    def render_read(
        self,
        name: str,
        content: str,
        *,
        updated_at: str | None = None,
        agents_md: bool = False,
    ) -> str:
        version = version_of_text(content)
        status = self.read_status(name, version)
        body = content
        if status == "stale_modified":
            old = self.served.get(name, "?")
            body = (
                f"[stale: {STALE_MODIFIED}] {name} changed since you last read "
                f"it (last read version {old}).\n\n{content}"
            )
            self.stale_note_rendered.add(name)
        stamp = updated_at or _utc_now()
        rendered = (
            f"{body}\n\n---\nmemory: {name} · version: {version} · "
            f"last_updated: {stamp}"
        )
        self.served[name] = version
        self.last_shown_as[name] = "stale" if status == "stale_modified" else "content"
        if agents_md:
            self.agents_md_on_read.add(name)
        return rendered

    def render_gone(self, name: str) -> str:
        self.stale_note_rendered.add(name)
        self.last_shown_as[name] = "stale"
        return (
            f"[stale: {STALE_GONE}] {name} was removed since it was last read."
        )

    # -- writes --------------------------------------------------------------

    def check_write(
        self,
        name: str,
        *,
        if_version: str | None,
        exists: bool,
        current_content: str | None,
    ) -> str | None:
        """Validate ``if_version``; return an error string or None when ok."""
        current_version = (
            version_of_text(current_content) if exists and current_content is not None else None
        )
        if if_version is None or not str(if_version).strip():
            return (
                "Error: if_version is required for write/append; pass "
                f'"{IF_VERSION_NEW}" to create a new memory or the version '
                "from your last read."
            )
        token = str(if_version).strip()
        if token == IF_VERSION_NEW:
            if not exists:
                return None
            return self._conflict(
                ERR_IF_VERSION_NOT_SERVED,
                name,
                current_version,
                current_content,
                hint='you passed "new" but the memory already exists',
            )
        if name not in self.served:
            return self._conflict(
                ERR_IF_VERSION_NOT_HELD,
                name,
                current_version,
                current_content,
                hint="this session was never served a version for this memory",
            )
        if not exists or current_version is None:
            return self._conflict(
                ERR_IF_VERSION_NOT_HELD,
                name,
                None,
                None,
                hint="the memory no longer exists on disk",
            )
        if token != current_version:
            return self._conflict(
                ERR_IF_VERSION_NOT_SERVED,
                name,
                current_version,
                current_content,
                hint=f"the memory changed since version {token} was served",
            )
        return None

    def _conflict(
        self,
        code: str,
        name: str,
        current_version: str | None,
        current_content: str | None,
        *,
        hint: str,
    ) -> str:
        self.conflict_retries[name] = self.conflict_retries.get(name, 0) + 1
        version_label = current_version or "missing"
        lines = [
            f"Error: {code}: {name}: {hint} (current version {version_label}).",
            f'Re-read the memory and retry with its version ({STALE_FIRST_TRY_TOKEN}).',
        ]
        if current_content is not None:
            lines.append(f"Current content (version {current_version}):")
            lines.append(current_content)
        return "\n".join(lines)

    def record_write(self, name: str, content: str | None) -> str | None:
        """Update the ledger after a successful write (None = deleted).

        A delete keeps the last served version so a later read reports the
        file as ``[stale: gone]`` and a stale ``if_version`` write cannot
        silently recreate it (a recreate must pass ``"new"``).
        """
        if content is None:
            self.last_shown_as[name] = "stale"
            return None
        version = version_of_text(content)
        self.served[name] = version
        self.last_shown_as[name] = "content"
        self.conflict_retries.pop(name, None)
        return version

    # -- listing / updates ---------------------------------------------------

    def render_listing(self, entries: Mapping[str, tuple[str, int]]) -> str:
        if self._last_listing:
            additions = {name for name in entries if name not in self._last_listing}
        else:
            additions = set()
        block = build_memory_listing_blocks(entries, additions=additions or None)
        self._last_listing = {name: version for name, (version, _) in entries.items()}
        for name, (version, _) in entries.items():
            if name not in self.last_shown_as:
                self.last_shown_as[name] = "listing"
        return block

    def snapshot(self, current: Mapping[str, str]) -> None:
        self._last_snapshot = dict(current)
        self._last_listing = dict(current)

    def diff_updates(self, current: Mapping[str, str]) -> str:
        """Diff current ``{name: version}`` against the last snapshot."""
        if self._last_snapshot is None:
            self._last_snapshot = dict(current)
            return ""
        changes: dict[str, dict[str, str]] = {}
        for name, version in current.items():
            previous = self._last_snapshot.get(name)
            if previous is None:
                changes[name] = {"status": "added", "version": version}
            elif previous != version:
                changes[name] = {"status": "modified", "version": version}
        for name in self._last_snapshot:
            if name not in current:
                changes[name] = {"status": "gone"}
        self._last_snapshot = dict(current)
        return build_memory_updates_block(changes)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- CLAUDE.md / AGENTS.md instruction loading ------------------------------


def resolve_instruction_files(
    directory: str | Path,
    *,
    agents_md_mode: str = AGENTS_MD_MODE_DEFAULT,
    instruction_files: str = INSTRUCTION_FILE_BESIDE,
) -> list[Path]:
    """Pick the instruction files for ``directory`` per ``agents_md_mode``.

    Default ``claude-md-and-agents-md``: ``CLAUDE.md`` wins, and ``AGENTS.md``
    is used when no ``CLAUDE.md`` exists. ``instruction_files`` controls what
    happens to a sibling ``AGENTS.md``: ``beside`` loads it, ``left out`` and
    ``dropped`` omit it.
    """
    base = Path(directory)
    claude = base / "CLAUDE.md"
    agents = base / "AGENTS.md"
    has_claude = claude.is_file()
    has_agents = agents.is_file()
    mode = agents_md_mode if agents_md_mode in AGENTS_MD_MODES else AGENTS_MD_MODE_DEFAULT
    if instruction_files not in INSTRUCTION_FILE_MODES:
        instruction_files = INSTRUCTION_FILE_BESIDE
    if not has_claude:
        if has_agents and mode == "claude-md-and-agents-md":
            return [agents]
        return []
    files = [claude]
    if (
        has_agents
        and mode == "claude-md-and-agents-md"
        and instruction_files == INSTRUCTION_FILE_BESIDE
    ):
        files.append(agents)
    return files


@dataclass
class MemoryChangeSet:
    added: dict[str, str] = field(default_factory=dict)
    modified: dict[str, str] = field(default_factory=dict)
    removed: dict[str, str] = field(default_factory=dict)
    error: str | None = None

    @property
    def changed(self) -> bool:
        return bool(self.added or self.modified or self.removed)


class MemoryWatcher:
    """mtime/hash/version poller with graceful degradation on failure."""

    def __init__(self, memory_dir: str | Path) -> None:
        self._dir = Path(memory_dir)
        self._snapshot: dict[str, tuple[int, int, str]] = {}
        self.last_error: str | None = None

    def scan(self) -> dict[str, tuple[int, int, str]]:
        result: dict[str, tuple[int, int, str]] = {}
        if not self._dir.is_dir():
            return result
        for path in sorted(self._dir.iterdir()):
            if not path.is_file() or path.name.startswith("."):
                continue
            try:
                stat = path.stat()
                version = version_of_text(path.read_text(encoding="utf-8", errors="replace"))
            except OSError as exc:
                raise OSError(f"stale-store check failed: {exc}") from exc
            result[path.name] = (stat.st_mtime_ns, stat.st_size, version)
        return result

    def poll(self) -> MemoryChangeSet:
        try:
            current = self.scan()
        except OSError as exc:
            self.last_error = str(exc)
            return MemoryChangeSet(error=self.last_error)
        changes = MemoryChangeSet()
        previous = self._snapshot
        for name, (_mtime, _size, version) in current.items():
            old = previous.get(name)
            if old is None:
                changes.added[name] = version
            elif old[2] != version:
                changes.modified[name] = version
        for name, (_mtime, _size, version) in previous.items():
            if name not in current:
                changes.removed[name] = version
        self._snapshot = current
        self.last_error = None
        return changes


__all__ = [
    "AGENTS_MD_MODE_DEFAULT",
    "AGENTS_MD_MODES",
    "ERR_IF_VERSION_NOT_HELD",
    "ERR_IF_VERSION_NOT_SERVED",
    "IF_VERSION_NEW",
    "INSTRUCTION_FILE_BESIDE",
    "INSTRUCTION_FILE_DROPPED",
    "INSTRUCTION_FILE_LEFT_OUT",
    "INSTRUCTION_FILE_MODES",
    "MEMORY_FRESHNESS_HINT",
    "MEMORY_INDEX_SNAPSHOT_NOTE",
    "MEMORY_LISTING_ADDITIONS_BLOCK",
    "MEMORY_LISTING_BLOCK",
    "MEMORY_UPDATES_BLOCK",
    "MEMORY_UPDATES_NOTE",
    "MemoryChangeSet",
    "MemoryFreshnessTracker",
    "MemoryWatcher",
    "STALE_FIRST_TRY_TOKEN",
    "STALE_MODIFIED",
    "STALE_GONE",
    "build_memory_listing_blocks",
    "build_memory_updates_block",
    "file_version",
    "resolve_instruction_files",
    "size_warning",
    "version_of_text",
]
