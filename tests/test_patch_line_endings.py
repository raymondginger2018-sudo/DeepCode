"""apply_patch preserves each line's ending and supports End of File (P1-1)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from core.harness.tools.patch import ApplyPatchTool, parse_patch


async def _no_diagnostics(_path: str) -> list:
    return []


def _tool(tmp_path: Path) -> ApplyPatchTool:
    return ApplyPatchTool(str(tmp_path), diagnostics=_no_diagnostics)


def _apply(tool: ApplyPatchTool, patch: str) -> str:
    return asyncio.run(tool.execute(patch=patch))


def test_untouched_crlf_lines_keep_their_ending(tmp_path):
    target = tmp_path / "x.txt"
    target.write_bytes(b"a\r\nb\r\nc\r\n")

    result = _apply(
        _tool(tmp_path),
        "*** Begin Patch\n"
        "*** Update File: x.txt\n"
        "@@\n"
        " a\n"
        "-b\n"
        "+B\n"
        " c\n"
        "*** End Patch\n",
    )

    assert "Applied patch" in result
    assert target.read_bytes() == b"a\r\nB\r\nc\r\n"


def test_mixed_endings_are_preserved_per_line(tmp_path):
    target = tmp_path / "mixed.txt"
    target.write_bytes(b"a\r\nb\nc\rd")

    result = _apply(
        _tool(tmp_path),
        "*** Begin Patch\n"
        "*** Update File: mixed.txt\n"
        "@@\n"
        "-b\n"
        "+B\n"
        "*** End Patch\n",
    )

    assert "Applied patch" in result
    assert target.read_bytes() == b"a\r\nB\nc\rd"


def test_end_of_file_hunk_appends_at_the_end(tmp_path):
    target = tmp_path / "eof.txt"
    target.write_bytes(b"a\nb\n")

    result = _apply(
        _tool(tmp_path),
        "*** Begin Patch\n"
        "*** Update File: eof.txt\n"
        "@@\n"
        " b\n"
        "+c\n"
        "*** End of File\n"
        "*** End Patch\n",
    )

    assert "Applied patch" in result
    assert target.read_bytes() == b"a\nb\nc\n"


def test_end_of_file_hunk_rejects_a_context_that_is_not_at_eof(tmp_path):
    target = tmp_path / "not-eof.txt"
    original = b"a\nb\nc\n"
    target.write_bytes(original)

    result = _apply(
        _tool(tmp_path),
        "*** Begin Patch\n"
        "*** Update File: not-eof.txt\n"
        "@@\n"
        " b\n"
        "+x\n"
        "*** End of File\n"
        "*** End Patch\n",
    )

    assert "Error:" in result
    assert "End of File" in result
    assert target.read_bytes() == original


def test_update_inserts_a_ending_after_a_line_without_trailing_newline(tmp_path):
    target = tmp_path / "no-eol.txt"
    target.write_bytes(b"a\nb")

    result = _apply(
        _tool(tmp_path),
        "*** Begin Patch\n"
        "*** Update File: no-eol.txt\n"
        "@@\n"
        "-b\n"
        "+b\n"
        "+c\n"
        "*** End Patch\n",
    )

    assert "Applied patch" in result
    assert target.read_bytes() == b"a\nb\nc"


def test_update_keeps_a_trailing_newline_when_adding_lines(tmp_path):
    target = tmp_path / "eol.txt"
    target.write_bytes(b"a\nb\n")

    result = _apply(
        _tool(tmp_path),
        "*** Begin Patch\n"
        "*** Update File: eol.txt\n"
        "@@\n"
        "-b\n"
        "+b\n"
        "+c\n"
        "*** End Patch\n",
    )

    assert "Applied patch" in result
    assert target.read_bytes() == b"a\nb\nc\n"


def test_end_of_file_hunk_rejects_a_suffix_without_a_line_boundary(tmp_path):
    target = tmp_path / "suffix.txt"
    original = b"foo\nxbar\n"
    target.write_bytes(original)

    result = _apply(
        _tool(tmp_path),
        "*** Begin Patch\n"
        "*** Update File: suffix.txt\n"
        "@@\n"
        "-bar\n"
        "+BAR\n"
        "*** End of File\n"
        "*** End Patch\n",
    )

    assert "Error:" in result
    assert target.read_bytes() == original


def test_end_of_file_hunk_on_a_file_without_trailing_newline(tmp_path):
    target = tmp_path / "eof-no-eol.txt"
    target.write_bytes(b"a\nb")

    result = _apply(
        _tool(tmp_path),
        "*** Begin Patch\n"
        "*** Update File: eof-no-eol.txt\n"
        "@@\n"
        " b\n"
        "+c\n"
        "*** End of File\n"
        "*** End Patch\n",
    )

    assert "Applied patch" in result
    assert target.read_bytes() == b"a\nb\nc"


def test_parse_marks_only_the_last_hunk_at_eof():
    ops = parse_patch(
        "*** Begin Patch\n"
        "*** Update File: x.txt\n"
        "@@\n"
        "-a\n"
        "+b\n"
        "@@\n"
        "-c\n"
        "+d\n"
        "*** End of File\n"
        "*** End Patch\n"
    )
    assert [h.at_eof for h in ops[0].hunks] == [False, True]


def test_parse_rejects_a_hunk_after_end_of_file():
    try:
        parse_patch(
            "*** Begin Patch\n"
            "*** Update File: x.txt\n"
            "@@\n"
            "-a\n"
            "+b\n"
            "*** End of File\n"
            "@@\n"
            "-c\n"
            "+d\n"
            "*** End Patch\n"
        )
    except Exception as exc:
        assert "End of File" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected a parse error")
