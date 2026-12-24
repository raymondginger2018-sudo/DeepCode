"""Per-turn file checkpoints restore the files a turn actually touched."""

from __future__ import annotations

from core.harness import checkpoints


def test_capture_and_restore_existing_and_created_files(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    existing = workspace / "a.txt"
    existing.write_text("before", encoding="utf-8")
    created = workspace / "b.txt"

    capture = checkpoints.capture_for("thr_check", "turn_check")
    capture(str(existing))
    capture(str(created))
    assert checkpoints.has_manifest("thr_check", "turn_check")

    existing.write_text("after", encoding="utf-8")
    created.write_text("made by the turn", encoding="utf-8")

    assert checkpoints.restore("thr_check", "turn_check") == 2
    assert existing.read_text(encoding="utf-8") == "before"
    assert not created.exists()


def test_capture_keeps_the_first_snapshot_per_path(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "a.txt"
    target.write_text("first", encoding="utf-8")

    capture = checkpoints.capture_for("thr_check", "turn_check")
    capture(str(target))
    target.write_text("second", encoding="utf-8")
    capture(str(target))

    target.write_text("third", encoding="utf-8")
    assert checkpoints.restore("thr_check", "turn_check") == 1
    assert target.read_text(encoding="utf-8") == "first"


def test_restore_without_manifest_is_a_noop(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    assert checkpoints.restore("thr_none", "turn_none") == 0


import pytest

from core.harness.tools.files import EditTool, WriteTool


@pytest.mark.asyncio
async def test_write_and_edit_tools_capture_before_mutating(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "a.txt"
    target.write_text("original", encoding="utf-8")

    capture = checkpoints.capture_for("thr_tools", "turn_tools")
    writer = WriteTool(str(workspace), checkpoint_capture=capture)
    await writer.execute(file_path="a.txt", content="written")

    editor = EditTool(str(workspace), checkpoint_capture=capture)
    await editor.execute(file_path="a.txt", old_string="written", new_string="edited")
    assert target.read_text(encoding="utf-8") == "edited"

    assert checkpoints.restore("thr_tools", "turn_tools") == 1
    assert target.read_text(encoding="utf-8") == "original"
