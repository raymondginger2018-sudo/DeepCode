"""Regression tests for the native-tool hardening pass (2026-12-16).

* Heavy native tools declare ``timeout_s`` so the runner's per-call deadline
  is armed (``tests/test_tool_call_timeout.py`` covers enforcement itself).
* ``read`` on a directory caps its listing instead of dumping every entry.
* ``recall_tool_result`` reports the exact total line count but stops reading
  once the page budget fills, and bounds its "Recent spills" scan.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.harness.tools import files
from core.harness.tools import recall as recall_module
from core.harness.tools.files import EditTool, ReadTool, WriteTool
from core.harness.tools.lsp import LSPTool
from core.harness.tools.notebook import NotebookEditTool
from core.harness.tools.patch import ApplyPatchTool
from core.harness.tools.recall import RecallToolResultTool
from core.harness.tools.search import GlobTool, GrepTool
from core.harness.tools.web import WebFetchTool
from core.harness.tools.web_search import WebSearchTool


def _spill(tmp_path: Path, relative: str, text: str) -> Path:
    path = tmp_path / ".deepcode" / "tool-results" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_heavy_native_tools_declare_a_deadline(tmp_path: Path) -> None:
    tools = [
        ReadTool(str(tmp_path)),
        WriteTool(str(tmp_path)),
        EditTool(str(tmp_path)),
        ApplyPatchTool(str(tmp_path)),
        NotebookEditTool(str(tmp_path)),
        RecallToolResultTool(str(tmp_path)),
        GrepTool(str(tmp_path)),
        GlobTool(str(tmp_path)),
        WebFetchTool(),
        WebSearchTool(),
        LSPTool(tmp_path),
    ]
    for tool in tools:
        timeout = tool.timeout_s
        assert timeout is not None and timeout > 0, tool.name


@pytest.mark.asyncio
async def test_read_directory_listing_is_capped(tmp_path: Path) -> None:
    total = files._MAX_DIR_ENTRIES + 25
    for i in range(total):
        (tmp_path / f"f{i:04d}.txt").write_text("x", encoding="utf-8")
    out = await ReadTool(str(tmp_path)).execute(file_path=".")
    assert "f0000.txt" in out
    assert "25 more entries not shown" in out
    assert f"f{total - 1:04d}.txt" not in out


@pytest.mark.asyncio
async def test_read_small_directory_listing_has_no_truncation_note(
    tmp_path: Path,
) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    out = await ReadTool(str(tmp_path)).execute(file_path=".")
    assert out == "Directory .:\na.txt\nsub/"


@pytest.mark.asyncio
async def test_recall_header_counts_all_lines_when_paging_stops_early(
    tmp_path: Path,
) -> None:
    _spill(
        tmp_path,
        "s/big.txt",
        "".join(f"line {i}\n" for i in range(1, 10_001)),
    )
    tool = RecallToolResultTool(str(tmp_path))
    out = await tool.execute(path=".deepcode/tool-results/s/big.txt", offset=1, limit=2)
    assert "Lines 1-2 of 10000" in out
    assert "line 2" in out and "line 3" not in out


@pytest.mark.asyncio
async def test_recall_counts_a_final_line_without_newline(tmp_path: Path) -> None:
    _spill(tmp_path, "s/nonl.txt", "a\nb")
    tool = RecallToolResultTool(str(tmp_path))
    out = await tool.execute(path=".deepcode/tool-results/s/nonl.txt")
    assert "Lines 1-2 of 2" in out


@pytest.mark.asyncio
async def test_recall_offset_past_end_still_reports_total(tmp_path: Path) -> None:
    _spill(tmp_path, "s/three.txt", "a\nb\nc\n")
    tool = RecallToolResultTool(str(tmp_path))
    out = await tool.execute(path=".deepcode/tool-results/s/three.txt", offset=9)
    assert "past the end" in out and "(3 lines)" in out


@pytest.mark.asyncio
async def test_recent_spills_scan_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(30):
        _spill(tmp_path, f"s/{i:02d}.txt", "x")
    monkeypatch.setattr(recall_module, "_RECENT_SCAN_LIMIT", 5)
    monkeypatch.setattr(recall_module, "_RECENT_FILES", 3)
    tool = RecallToolResultTool(str(tmp_path))
    out = await tool.execute(path=".deepcode/tool-results/s/missing.txt")
    assert "Recent spills:" in out
    listed = [line for line in out.splitlines() if line.startswith("  ")]
    assert len(listed) == 3
