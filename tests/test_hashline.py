"""Hashline anchor editing: engine contract, read integration, tool wiring."""

from __future__ import annotations

import asyncio

import pytest

from core.harness.tool_kind import ToolKind, resolve_tool_kind
from core.harness.tools.files import ReadTool
from core.harness.tools.hashline import (
    AnchorEdit,
    apply_edits,
    parse_anchor,
    parse_anchored_line,
    render_anchored,
    render_anchors_for_lines,
    split_lines,
    validate_anchor,
)
from core.harness.tools.hashline_edit import HashlineEditTool


def _anchors(content: str) -> list[str]:
    return [line.split("→", 1)[0] for line in render_anchored(content).split("\n")]


def test_render_anchor_format_and_parse_roundtrip():
    content = "alpha\nbeta\ngamma\n"
    rendered = render_anchored(content)
    lines = rendered.split("\n")
    assert lines[0].endswith("→alpha")
    assert lines[1].endswith("→beta")
    assert len(lines) == 4  # trailing newline yields an empty last line
    anchor, text = parse_anchored_line(lines[1])
    assert text == "beta"
    parsed = parse_anchor(anchor)
    assert parsed.line == 2
    assert validate_anchor(parsed, split_lines(content)).ok


def test_apply_edit_replace_insert_delete_atomically():
    content = "one\ntwo\nthree\n"
    anchors = _anchors(content)
    result = apply_edits(
        content,
        [
            AnchorEdit(anchors[0], "ONE"),
            AnchorEdit(anchors[1], "two-a\ntwo-b"),
            AnchorEdit(anchors[2], ""),
        ],
    )
    assert result.ok and result.applied == 3
    assert result.content == "ONE\ntwo-a\ntwo-b\n"


def test_stale_anchor_rejects_whole_batch_and_returns_fresh_anchor():
    original = "a\nb\nc\nd\n"
    anchors = _anchors(original)
    shifted = "inserted\na\nb\nc\nd\n"
    result = apply_edits(
        shifted,
        [AnchorEdit(anchors[2], "C"), AnchorEdit(anchors[0], "A")],
    )
    assert not result.ok
    assert shifted == result.content
    assert result.fresh_anchors  # at least the uniquely shifted anchors
    assert "no edits were applied" in result.error
    # The fresh anchor points at the line's new position.
    fresh_c = parse_anchor(result.fresh_anchors[0])
    assert fresh_c.line == 4


def test_edit_invalidates_only_its_own_chunk():
    lines = [f"line-{index}" for index in range(40)]
    content = "\n".join(lines) + "\n"
    anchors = _anchors(content)
    changed = content.replace("line-1\n", "line-1-changed\n", 1)
    # Same chunk anchor is stale ...
    stale = validate_anchor(parse_anchor(anchors[2]), split_lines(changed))
    assert not stale.ok
    # ... an anchor two chunks away is still valid.
    far = validate_anchor(parse_anchor(anchors[35]), split_lines(changed))
    assert far.ok


def test_duplicate_and_malformed_anchors_are_rejected():
    content = "x\ny\n"
    anchors = _anchors(content)
    result = apply_edits(
        content,
        [AnchorEdit(anchors[0], "X"), AnchorEdit(anchors[0], "Z")],
    )
    assert not result.ok and "duplicate" in result.error
    bad = apply_edits(content, [AnchorEdit("not-an-anchor", "Z")])
    assert not bad.ok and "malformed" in bad.error


def test_render_anchors_for_lines_matches_validation():
    lines = split_lines("p\nq\nr\n")
    anchors = render_anchors_for_lines(lines, 1)
    for index, raw in enumerate(anchors):
        assert validate_anchor(parse_anchor(raw), lines).ok


def test_read_tool_anchors_mode_and_hashline_edit_end_to_end(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("def f():\n    return 1\n", encoding="utf-8")

    read = ReadTool(str(workspace))
    anchored = asyncio.run(read.execute(file_path="app.py", anchors=True))
    first_anchor = anchored.split("\n")[1].split("→", 1)[0]

    tool = HashlineEditTool(str(workspace))
    assert tool.name == "hashline_edit"
    assert resolve_tool_kind(tool.name) is ToolKind.EDIT
    outcome = asyncio.run(
        tool.execute(
            file_path="app.py",
            edits=[{"anchor": first_anchor, "content": "    return 2"}],
        )
    )
    assert outcome.startswith("Edited app.py (1 line(s) by anchor).")
    assert target.read_text(encoding="utf-8") == "def f():\n    return 2\n"


def test_hashline_edit_stale_anchor_error_and_workspace_fence(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    other = tmp_path / "outside.txt"
    other.write_text("secret\n", encoding="utf-8")
    target = workspace / "a.txt"
    target.write_text("hello\n", encoding="utf-8")
    tool = HashlineEditTool(str(workspace))

    stale = asyncio.run(
        tool.execute(
            file_path="a.txt",
            edits=[{"anchor": "1:aaa:bbb", "content": "changed"}],
        )
    )
    assert stale.startswith("Error:") and "stale anchor" in stale
    assert target.read_text(encoding="utf-8") == "hello\n"

    fenced = asyncio.run(
        tool.execute(
            file_path="../outside.txt",
            edits=[{"anchor": "1:aaa:bbb", "content": "pwned"}],
        )
    )
    assert fenced.startswith("Error:") and "outside the workspace" in fenced


def test_default_coding_tools_registers_hashline_edit():
    from core.harness.tools import default_coding_tools

    registry = default_coding_tools(".")
    assert "hashline_edit" in registry
    assert registry.tool_kind("hashline_edit") is ToolKind.EDIT
    read_params = registry.get("read").parameters["properties"]
    assert "anchors" in read_params


def test_permission_accept_edits_allows_hashline_edit():
    from core.harness.permissions import PermissionEngine, PermissionMode

    engine = PermissionEngine(mode=PermissionMode.ACCEPT_EDITS, cwd=".")
    assert engine.is_read_only("hashline_edit") is False


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
