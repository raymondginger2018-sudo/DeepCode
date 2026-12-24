"""Memory write-side lifecycle: dedupe, TTL, soft disable, usage (P2)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from core.harness.memory import MemoryTool, memory_dir
from core.harness.memory_lifecycle import (
    USAGE_FILE,
    is_active,
    parse_meta,
    render_frontmatter,
    split_frontmatter,
    stale_candidates,
    usage_for,
)


def _run(tool: MemoryTool, **kwargs):
    return asyncio.run(tool.execute(**kwargs))


def test_frontmatter_round_trip_keeps_the_body():
    body = "the fact\nsecond line"
    fields, parsed = split_frontmatter(f"---\nttl_days: 30\n---\n{body}")
    assert fields == {"ttl_days": "30"}
    assert parsed == body


def test_ttl_expiry_uses_updated_at():
    text = render_frontmatter(
        {"ttl_days": 7, "updated_at": time.time() - 8 * 86400}, "old fact"
    )
    active, reason = is_active(parse_meta(text))
    assert active is False
    assert reason == "expired"


def test_same_fact_under_two_names_is_one_file(tmp_path):
    tool = MemoryTool(str(tmp_path))
    _run(tool, action="write", name="first.md", content="the same fact")
    _run(tool, action="write", name="second.md", content="The   same FACT")

    names = sorted(p.name for p in memory_dir(tmp_path).iterdir() if not p.name.startswith("."))
    assert names == ["first.md"]


def test_expired_note_is_not_readable(tmp_path):
    root = memory_dir(tmp_path)
    root.mkdir(parents=True)
    (root / "old.md").write_text(
        render_frontmatter({"ttl_days": 1, "updated_at": time.time() - 2 * 86400}, "old"),
        encoding="utf-8",
    )
    tool = MemoryTool(str(tmp_path))
    result = _run(tool, action="read", name="old.md")
    assert result.startswith("Error:") and "expired" in result


def test_disable_keeps_the_file_and_blocks_reads(tmp_path):
    tool = MemoryTool(str(tmp_path))
    _run(tool, action="write", name="note.md", content="keep me")
    assert "Disabled" in _run(tool, action="disable", name="note.md")

    assert (memory_dir(tmp_path) / "note.md").is_file()
    assert _run(tool, action="list") == "note.md"
    assert "disabled" in _run(tool, action="read", name="note.md")


def test_read_records_usage(tmp_path):
    tool = MemoryTool(str(tmp_path))
    _run(tool, action="write", name="note.md", content="fact")
    _run(tool, action="read", name="note.md")
    _run(tool, action="read", name="note.md")

    usage = usage_for(memory_dir(tmp_path), "note.md")
    assert usage["use_count"] == 2
    assert (memory_dir(tmp_path) / USAGE_FILE).is_file()


def test_tool_schema_advertises_disable_and_purge(tmp_path):
    tool = MemoryTool(str(tmp_path))
    action = tool.parameters["properties"]["action"]
    assert "disable" in action["enum"]
    assert "purge" in action["enum"]


def test_duplicate_write_preserves_frontmatter_metadata(tmp_path):
    tool = MemoryTool(str(tmp_path))
    root = memory_dir(tmp_path)
    root.mkdir(parents=True)
    original_body = "the same fact"
    fields = {"ttl_days": "30", "importance": "3", "updated_at": "1234567890"}
    (root / "first.md").write_text(
        render_frontmatter(fields, original_body), encoding="utf-8"
    )

    result = _run(tool, action="write", name="second.md", content="The   SAME fact")
    assert "first.md" in result
    assert not (root / "second.md").exists()

    stored_fields, stored_body = split_frontmatter(
        (root / "first.md").read_text(encoding="utf-8")
    )
    assert stored_fields == fields
    assert stored_body == original_body


def test_record_use_uses_unique_temps_under_concurrency(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from core.harness.memory_lifecycle import record_use

    root = tmp_path / "mem"
    root.mkdir()
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: record_use(root, "note.md"), range(20)))

    assert not list(root.glob("*.tmp"))
    usage = usage_for(root, "note.md")
    assert usage["use_count"] >= 1


def test_stale_candidates_are_review_only(tmp_path):
    root = memory_dir(tmp_path)
    root.mkdir(parents=True)
    path = root / "old.md"
    path.write_text("an old low-value note", encoding="utf-8")
    old = time.time() - 90 * 86400
    path.touch()
    import os

    os.utime(path, (old, old))

    candidates = stale_candidates(root)
    assert path in candidates
    assert path.is_file()
