"""Tests for memory freshness (versions, stale marks, update blocks)."""

from __future__ import annotations

import asyncio

from core.harness.memory import MemoryTool
from core.harness.memory_freshness import (
    ERR_IF_VERSION_NOT_HELD,
    ERR_IF_VERSION_NOT_SERVED,
    IF_VERSION_NEW,
    MEMORY_FRESHNESS_HINT,
    MEMORY_INDEX_SNAPSHOT_NOTE,
    MEMORY_UPDATES_NOTE,
    MemoryFreshnessTracker,
    MemoryWatcher,
    STALE_FIRST_TRY_TOKEN,
    STALE_GONE,
    STALE_MODIFIED,
    build_memory_updates_block,
    resolve_instruction_files,
    size_warning,
    version_of_text,
)


def _run(tool: MemoryTool, **kwargs):
    return asyncio.run(tool.execute(**kwargs))


def test_render_read_includes_version_and_timestamp():
    tracker = MemoryFreshnessTracker()
    out = tracker.render_read("a.md", "hello world", updated_at="2026-12-20T00:00:00Z")
    version = version_of_text("hello world")
    assert "hello world" in out
    assert f"version: {version}" in out
    assert "last_updated: 2026-12-20T00:00:00Z" in out
    assert tracker.served["a.md"] == version
    assert tracker.last_shown_as["a.md"] == "content"


def test_stale_modified_and_gone_marks():
    tracker = MemoryFreshnessTracker()
    tracker.render_read("a.md", "v1")
    tracker.render_read("a.md", "v1")
    assert "a.md" not in tracker.stale_note_rendered
    out = tracker.render_read("a.md", "v2")
    assert f"[stale: {STALE_MODIFIED}]" in out
    assert "a.md" in tracker.stale_note_rendered
    assert tracker.last_shown_as["a.md"] == "stale"
    gone = tracker.render_gone("a.md")
    assert f"[stale: {STALE_GONE}]" in gone
    assert "removed since it was last read" in gone


def test_agents_md_on_read_tracking():
    tracker = MemoryFreshnessTracker()
    tracker.render_read("AGENTS.md", "rules", agents_md=True)
    assert "AGENTS.md" in tracker.agents_md_on_read
    assert tracker.count_towards_metadata_reappend is True


def test_check_write_requires_if_version():
    tracker = MemoryFreshnessTracker()
    err = tracker.check_write("a.md", if_version=None, exists=False, current_content=None)
    assert err is not None and "if_version is required" in err
    assert tracker.check_write("a.md", if_version="  ", exists=False, current_content=None)


def test_if_version_new_create_and_conflict():
    tracker = MemoryFreshnessTracker()
    assert tracker.check_write("a.md", if_version=IF_VERSION_NEW, exists=False, current_content=None) is None
    err = tracker.check_write("a.md", if_version=IF_VERSION_NEW, exists=True, current_content="cur")
    assert err is not None
    assert ERR_IF_VERSION_NOT_SERVED in err
    assert "cur" in err
    assert STALE_FIRST_TRY_TOKEN in err
    assert tracker.conflict_retries["a.md"] == 1


def test_if_version_not_held_when_session_never_read():
    tracker = MemoryFreshnessTracker()
    err = tracker.check_write("a.md", if_version="deadbeef1234", exists=True, current_content="cur")
    assert err is not None and ERR_IF_VERSION_NOT_HELD in err
    assert "cur" in err


def test_if_version_conflict_after_external_change_then_retry():
    tracker = MemoryFreshnessTracker()
    tracker.render_read("a.md", "v1")
    v1 = tracker.served["a.md"]
    assert tracker.check_write("a.md", if_version=v1, exists=True, current_content="v1") is None
    err = tracker.check_write("a.md", if_version=v1, exists=True, current_content="v2")
    assert err is not None and ERR_IF_VERSION_NOT_SERVED in err
    assert "v2" in err and v1 in err
    # Re-read then retry with the fresh version succeeds.
    tracker.render_read("a.md", "v2")
    assert tracker.check_write("a.md", if_version=tracker.served["a.md"], exists=True, current_content="v2") is None
    tracker.record_write("a.md", "v3")
    assert tracker.served["a.md"] == version_of_text("v3")


def test_listing_additions_and_updates_blocks():
    tracker = MemoryFreshnessTracker()
    listing = tracker.render_listing({"a.md": ("v1", 10)})
    assert "<memory_listing>" in listing
    assert "<memory_listing_additions>" not in listing
    listing2 = tracker.render_listing({"a.md": ("v1", 10), "b.md": ("v2", 20)})
    assert "<memory_listing_additions>" in listing2
    additions = listing2.split("<memory_listing_additions>")[1]
    assert "b.md" in additions
    assert "a.md" not in additions
    tracker.snapshot({"a.md": "v1", "b.md": "v2"})
    block = tracker.diff_updates({"a.md": "v1x", "b.md": "v2", "c.md": "v3"})
    assert "<memory_updates>" in block
    assert "a.md: modified" in block
    assert "c.md: added" in block
    assert MEMORY_UPDATES_NOTE in block
    removed_block = tracker.diff_updates({"a.md": "v1x"})
    assert "b.md: gone" in removed_block and "c.md: gone" in removed_block
    assert build_memory_updates_block({}) == ""


def test_prompt_notes_present():
    assert "memory snapshot" in MEMORY_INDEX_SNAPSHOT_NOTE
    assert "not a set of binding instructions" in MEMORY_INDEX_SNAPSHOT_NOTE
    assert "if_version" in MEMORY_FRESHNESS_HINT


def test_size_warning_floor_and_scaling():
    assert size_warning("a.md", "x" * 39_999) is None
    assert "40,000" in (size_warning("a.md", "x" * 40_001) or "")
    big = size_warning("a.md", "x" * 200_001, context_window_tokens=1_000_000)
    assert big is not None and "200,000" in big
    assert size_warning("a.md", "x" * 150_000, context_window_tokens=1_000_000) is None


def test_instruction_files_agents_md_mode(tmp_path):
    assert resolve_instruction_files(tmp_path) == []
    (tmp_path / "AGENTS.md").write_text("agents", encoding="utf-8")
    files = resolve_instruction_files(tmp_path)
    assert [p.name for p in files] == ["AGENTS.md"]
    assert resolve_instruction_files(tmp_path, agents_md_mode="claude-md-only") == []
    (tmp_path / "CLAUDE.md").write_text("claude", encoding="utf-8")
    names = [p.name for p in resolve_instruction_files(tmp_path)]
    assert names == ["CLAUDE.md", "AGENTS.md"]
    names = [p.name for p in resolve_instruction_files(tmp_path, instruction_files="left out")]
    assert names == ["CLAUDE.md"]
    names = [p.name for p in resolve_instruction_files(tmp_path, instruction_files="dropped")]
    assert names == ["CLAUDE.md"]
    names = [p.name for p in resolve_instruction_files(tmp_path, agents_md_mode="claude-md-only")]
    assert names == ["CLAUDE.md"]


def test_watcher_tracks_added_modified_removed(tmp_path):
    watcher = MemoryWatcher(tmp_path)
    first = watcher.poll()
    assert not first.changed
    (tmp_path / "a.md").write_text("one", encoding="utf-8")
    added = watcher.poll()
    assert set(added.added) == {"a.md"}
    (tmp_path / "a.md").write_text("two", encoding="utf-8")
    modified = watcher.poll()
    assert set(modified.modified) == {"a.md"}
    (tmp_path / "a.md").unlink()
    removed = watcher.poll()
    assert set(removed.removed) == {"a.md"}


def test_watcher_degrades_gracefully_on_error(tmp_path, monkeypatch):
    watcher = MemoryWatcher(tmp_path)

    def boom():
        raise OSError("stale-store check failed: access denied")

    monkeypatch.setattr(watcher, "scan", boom)
    change = watcher.poll()
    assert change.error is not None
    assert "stale-store check failed" in change.error
    assert change.changed is False
    assert watcher.last_error == change.error


def test_memory_tool_freshness_round_trip(tmp_path):
    tool = MemoryTool(str(tmp_path), freshness=True)
    # Missing if_version is rejected.
    r = _run(tool, action="write", name="a.md", content="one")
    assert "if_version is required" in r
    # Create with "new".
    r = _run(tool, action="write", name="a.md", content="one", if_version=IF_VERSION_NEW)
    assert "Saved memory" in r and "version:" in r
    # Listing includes version and chars.
    listing = _run(tool, action="list")
    assert "a.md" in listing and "version " in listing and "chars" in listing
    # Duplicate "new" write conflicts with current content.
    r = _run(tool, action="write", name="a.md", content="two", if_version=IF_VERSION_NEW)
    assert ERR_IF_VERSION_NOT_SERVED in r and "one" in r
    # Read returns version + timestamp.
    read1 = _run(tool, action="read", name="a.md")
    assert read1.startswith("one")
    assert "version:" in read1 and "last_updated:" in read1
    v1 = version_of_text("one")
    # Wrong version conflicts.
    r = _run(tool, action="write", name="a.md", content="two", if_version="badbadbadbad")
    assert ERR_IF_VERSION_NOT_SERVED in r
    # Correct version succeeds.
    r = _run(tool, action="write", name="a.md", content="two", if_version=v1)
    assert "Saved memory" in r
    v2 = version_of_text("two")
    # Append with current version.
    r = _run(tool, action="append", name="a.md", content="three", if_version=v2)
    assert "Saved memory" in r
    combined = "two\nthree"
    read2 = _run(tool, action="read", name="a.md")
    assert read2.startswith(combined)
    # External modification then read → stale mark.
    (tmp_path / ".deepcode" / "memory" / "a.md").write_text("changed", encoding="utf-8")
    read3 = _run(tool, action="read", name="a.md")
    assert f"[stale: {STALE_MODIFIED}]" in read3
    # Delete requires matching version; after delete a read reports gone.
    r = _run(tool, action="delete", name="a.md")
    assert "if_version is required" in r
    current = version_of_text("changed")
    r = _run(tool, action="delete", name="a.md", if_version=current)
    assert "Deleted memory" in r
    gone = _run(tool, action="read", name="a.md")
    assert f"[stale: {STALE_GONE}]" in gone
