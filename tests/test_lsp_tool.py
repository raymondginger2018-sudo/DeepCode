"""LSP tool: diagnostics, hover, definition, references and symbols."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from core.harness.lsp import LSPManager, LSPServer
from core.harness.tools.lsp import LSPTool

_FIXTURE = Path(__file__).parent / "fixtures" / "fake_lsp_server.py"


def _tool(tmp_path: Path) -> LSPTool:
    server = LSPServer(
        "fake",
        (sys.executable, str(_FIXTURE)),
        "python",
        (".py",),
    )
    return LSPTool(tmp_path, LSPManager(tmp_path, servers=[server]))


@pytest.mark.asyncio
async def test_diagnostics_hover_definition_references_and_symbols(tmp_path):
    (tmp_path / "sample.py").write_text("x = 1\ndef main():\n    return x\n")
    tool = _tool(tmp_path)
    try:
        diagnostics = await tool.execute(action="diagnostics", file_path="sample.py")
        assert "undefined name 'x'" in diagnostics
        assert "sample.py:1:1: error" in diagnostics

        hover = await tool.execute(
            action="hover", file_path="sample.py", line=1, character=1
        )
        assert "fake hover" in hover

        definition = await tool.execute(
            action="definition", file_path="sample.py", line=2, character=3
        )
        assert "sample.py:2:3" in definition

        references = await tool.execute(
            action="references", file_path="sample.py", line=2, character=3
        )
        assert "sample.py:3:1" in references
        assert "sample.py:4:1" in references

        symbols = await tool.execute(action="symbols", file_path="sample.py")
        assert "function main (1:5)" in symbols
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_editing_the_file_refreshes_the_document(tmp_path):
    path = tmp_path / "sample.py"
    path.write_text("x = 1\n")
    tool = _tool(tmp_path)
    try:
        first = await tool.execute(action="diagnostics", file_path="sample.py")
        assert "undefined name" in first

        path.write_text("x = 2\n")
        second = await tool.execute(action="diagnostics", file_path="sample.py")
        assert "undefined name" in second
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_errors_are_actionable(tmp_path):
    (tmp_path / "sample.py").write_text("x = 1\n")
    tool = _tool(tmp_path)
    try:
        assert "unknown action" in await tool.execute(
            action="nope", file_path="sample.py"
        )
        assert "no such file" in await tool.execute(
            action="diagnostics", file_path="missing.py"
        )
        assert "inside the workspace" in await tool.execute(
            action="diagnostics", file_path="../outside.py"
        )
        assert "required" in await tool.execute(action="hover", file_path="sample.py")
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_missing_server_reports_the_install_hint(tmp_path):
    (tmp_path / "sample.py").write_text("x = 1\n")
    server = LSPServer(
        "missing",
        ("definitely-not-an-lsp-server",),
        "python",
        (".py",),
    )
    tool = LSPTool(tmp_path, LSPManager(tmp_path, servers=[server]))
    try:
        result = await tool.execute(action="diagnostics", file_path="sample.py")
        assert "not installed" in result
        assert "definitely-not-an-lsp-server" in result
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_an_unknown_extension_reports_no_server(tmp_path):
    (tmp_path / "notes.txt").write_text("hello\n")
    tool = _tool(tmp_path)
    try:
        result = await tool.execute(action="diagnostics", file_path="notes.txt")
        assert "No language server is configured" in result
    finally:
        await tool.aclose()


def test_a_server_beside_the_interpreter_is_found_without_path(monkeypatch, tmp_path):
    from core.harness import lsp

    fake_python = tmp_path / "python.exe"
    fake_python.write_text("", encoding="utf-8")
    server = tmp_path / "pyright-langserver.exe"
    server.write_text("", encoding="utf-8")

    monkeypatch.setattr(lsp.sys, "executable", str(fake_python))
    monkeypatch.setattr(lsp.shutil, "which", lambda name: None)

    assert lsp._which("pyright-langserver") == str(server)
    assert lsp._which("missing-server") is None


def test_uri_keys_agree_on_percent_encoding():
    """We open ``file:///C:/x`` and pyright publishes ``file:///c%3A/x``.

    Keyed by the raw string the two never meet, and every file looks clean.
    The percent-encoding half of that is platform-independent.
    """
    from core.harness.lsp import _uri_key

    opened = "file:///home/u/pkg/mod.py"
    published = "file:///home/u/pkg/m%6Fd.py"

    assert _uri_key(opened) == _uri_key(published)
    assert _uri_key("file:///home/u/pkg/other.py") != _uri_key(opened)


def test_uri_keys_ignore_drive_case_where_the_filesystem_does():
    import os

    from core.harness.lsp import _uri_key

    if os.path.normcase("A") != "a":
        pytest.skip("this filesystem tells names apart by their case")

    opened = "file:///C:/deepcode/pkg/mod.py"
    published = "file:///c%3A/deepcode/pkg/mod.py"

    assert _uri_key(opened) == _uri_key(published)


def test_typescript_options_point_at_the_projects_own_typescript(tmp_path):
    """A project's ``typescript`` is the version its code compiles with."""
    from core.harness.lsp import _typescript_options

    lib = tmp_path / "node_modules" / "typescript" / "lib"
    lib.mkdir(parents=True)
    (lib / "typescript.js").write_text("// stub", encoding="utf-8")
    nested = tmp_path / "packages" / "app"
    nested.mkdir(parents=True)

    # Node resolution walks up, so a nested workspace uses the root's copy.
    assert _typescript_options(nested) == {"tsserver": {"path": str(lib)}}


def test_typescript_options_are_absent_when_no_typescript_is_installed(tmp_path):
    from pathlib import Path

    from core.harness.lsp import _typescript_options

    lonely = tmp_path / "lonely"
    lonely.mkdir()
    # Nothing in the temporary tree; a global install may still be found, so
    # only assert that a *local* miss does not invent a path.
    options = _typescript_options(lonely)
    assert options is None or Path(options["tsserver"]["path"]).is_dir()
