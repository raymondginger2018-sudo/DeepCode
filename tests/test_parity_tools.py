"""Tests for the Claude-Code-parity tools.

Covers the grep output modes, ``notebook_edit``, ``web_search``, and the
background shell trio (``bash run_in_background`` / ``bash_output`` /
``bash_kill``).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.approval_scope import session_scope
from core.harness.sandbox import fences_writes
from core.harness.tools.background import (
    BashKillTool,
    BashOutputTool,
    get_background_shells,
)
from core.harness.tools.notebook import NotebookEditTool
from core.harness.tools.search import GrepTool
from core.harness.tools.shell import BashTool
from core.harness.tools import web_search as web_search_module
from core.harness.tools.web_search import WebSearchTool
from core.network.safe_http import SafeHttpError, SafeHttpResponse


# -- grep --------------------------------------------------------------------


@pytest.fixture()
def grep_ws(tmp_path):
    (tmp_path / "a.py").write_text(
        "def alpha():\n    return 1\n\nbeta = 2\n", encoding="utf-8"
    )
    (tmp_path / "b.py").write_text("ALPHA = True\n", encoding="utf-8")
    return tmp_path


@pytest.mark.asyncio
async def test_grep_content_adds_context_lines(grep_ws):
    out = await GrepTool(str(grep_ws)).execute(pattern="def alpha", context=1)
    assert "a.py:1:def alpha():" in out
    assert "a.py-2-    return 1" in out


@pytest.mark.asyncio
async def test_grep_files_with_matches(grep_ws):
    out = await GrepTool(str(grep_ws)).execute(
        pattern="alpha", output_mode="files_with_matches", case_insensitive=True
    )
    assert set(out.splitlines()) == {"a.py", "b.py"}


@pytest.mark.asyncio
async def test_grep_count(grep_ws):
    out = await GrepTool(str(grep_ws)).execute(
        pattern="alpha", output_mode="count", case_insensitive=True
    )
    assert "a.py:1" in out and "b.py:1" in out
    assert "total 2 matches in 2 files" in out


@pytest.mark.asyncio
async def test_grep_case_insensitive_and_head_limit(grep_ws):
    tool = GrepTool(str(grep_ws))
    sensitive = await tool.execute(pattern="alpha")
    assert "b.py" not in sensitive
    limited = await tool.execute(
        pattern="alpha", case_insensitive=True, head_limit=1
    )
    assert "more matches" in limited


@pytest.mark.asyncio
async def test_grep_rejects_invalid_mode_and_regex(grep_ws):
    tool = GrepTool(str(grep_ws))
    assert "output_mode must be" in await tool.execute(
        pattern="x", output_mode="bogus"
    )
    invalid = await tool.execute(pattern="(")
    assert "invalid regular expression" in invalid.lower()


# -- notebook_edit -----------------------------------------------------------


def _notebook(cells):
    return {
        "cells": cells,
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def _code_cell(cell_id, source):
    return {
        "cell_type": "code",
        "id": cell_id,
        "metadata": {},
        "execution_count": None,
        "outputs": [],
        "source": source.splitlines(keepends=True),
    }


@pytest.fixture()
def notebook_ws(tmp_path):
    nb = _notebook([_code_cell("first", "print(1)")])
    (tmp_path / "nb.ipynb").write_text(json.dumps(nb), encoding="utf-8")
    return tmp_path


@pytest.mark.asyncio
async def test_notebook_replace_by_number_and_id(notebook_ws):
    captured: list[str] = []
    tool = NotebookEditTool(str(notebook_ws), checkpoint_capture=captured.append)
    out = await tool.execute(
        notebook_path="nb.ipynb", edit_mode="replace", cell_number=0,
        new_source="print(2)\n", cell_type="markdown",
    )
    assert "Replaced cell 0" in out
    assert captured and captured[0].endswith("nb.ipynb")
    data = json.loads((notebook_ws / "nb.ipynb").read_text(encoding="utf-8"))
    assert data["cells"][0]["cell_type"] == "markdown"
    assert "outputs" not in data["cells"][0]
    out = await tool.execute(
        notebook_path="nb.ipynb", edit_mode="replace", cell_id="first",
        new_source="x = 1", cell_type="code",
    )
    assert "id first" in out
    data = json.loads((notebook_ws / "nb.ipynb").read_text(encoding="utf-8"))
    assert data["cells"][0]["cell_type"] == "code"
    assert data["cells"][0]["outputs"] == []


@pytest.mark.asyncio
async def test_notebook_replace_without_cell_type_keeps_type(notebook_ws):
    """Omitted cell_type on replace means "keep the current type" (not "reset to code").

    Pins the absence convention documented in the tool schema after the
    LeaveItOutBench audit (2026-12-01): omission must not silently convert a
    markdown cell to code.
    """
    nb = _notebook([
        {"cell_type": "markdown", "id": "md", "metadata": {},
         "source": ["# title\n"]},
    ])
    (notebook_ws / "nb.ipynb").write_text(json.dumps(nb), encoding="utf-8")
    out = await NotebookEditTool(str(notebook_ws)).execute(
        notebook_path="nb.ipynb", edit_mode="replace", cell_id="md",
        new_source="# new title\n",
    )
    assert "Replaced cell 0" in out
    data = json.loads((notebook_ws / "nb.ipynb").read_text(encoding="utf-8"))
    assert data["cells"][0]["cell_type"] == "markdown"


@pytest.mark.asyncio
async def test_notebook_insert_and_delete(notebook_ws):
    tool = NotebookEditTool(str(notebook_ws))
    out = await tool.execute(
        notebook_path="nb.ipynb", edit_mode="insert", cell_number=1,
        new_source="## Notes", cell_type="markdown",
    )
    assert "Inserted markdown cell at 1" in out
    data = json.loads((notebook_ws / "nb.ipynb").read_text(encoding="utf-8"))
    assert len(data["cells"]) == 2 and data["cells"][1]["cell_type"] == "markdown"

    out = await tool.execute(
        notebook_path="nb.ipynb", edit_mode="delete", cell_number=0
    )
    assert "Deleted cell 0" in out
    data = json.loads((notebook_ws / "nb.ipynb").read_text(encoding="utf-8"))
    assert [cell["cell_type"] for cell in data["cells"]] == ["markdown"]


@pytest.mark.asyncio
async def test_notebook_insert_respects_old_nbformat(tmp_path):
    nb = _notebook([_code_cell("legacy", "1")])
    nb["nbformat_minor"] = 4
    (tmp_path / "old.ipynb").write_text(json.dumps(nb), encoding="utf-8")
    out = await NotebookEditTool(str(tmp_path)).execute(
        notebook_path="old.ipynb", edit_mode="insert", new_source="2"
    )
    assert "id none" in out
    data = json.loads((tmp_path / "old.ipynb").read_text(encoding="utf-8"))
    assert "id" not in data["cells"][-1]


@pytest.mark.asyncio
async def test_notebook_validation_and_fence(notebook_ws, tmp_path_factory):
    tool = NotebookEditTool(str(notebook_ws))
    assert "not a notebook" in await tool.execute(
        notebook_path="nb.txt", new_source="x"
    )
    assert "not found" in await tool.execute(
        notebook_path="missing.ipynb", new_source="x"
    )
    assert "new_source is required" in await tool.execute(
        notebook_path="nb.ipynb", edit_mode="insert"
    )
    assert "no target cell" in await tool.execute(
        notebook_path="nb.ipynb", new_source="x"
    )
    outside = tmp_path_factory.mktemp("outside") / "o.ipynb"
    outside.write_text(json.dumps(_notebook([])), encoding="utf-8")
    out = await tool.execute(notebook_path=str(outside), new_source="x")
    assert "outside the workspace" in out


def test_notebook_path_is_scoped_as_a_file_edit(notebook_ws):
    inside = session_scope(
        "notebook_edit", {"notebook_path": "nb.ipynb"}, str(notebook_ws)
    )
    assert inside.keys and inside.keys[0].startswith("edits:")
    outside = str(notebook_ws.parent / "other.ipynb")
    scoped = session_scope(
        "notebook_edit", {"notebook_path": outside}, str(notebook_ws)
    )
    assert scoped.keys and scoped.keys[0].startswith("edit:")


# -- web_search --------------------------------------------------------------


class _FakeClient:
    def __init__(self, body: str, *, status: int = 200):
        self.body = body
        self.status = status
        self.calls: list[dict] = []

    async def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return SafeHttpResponse(
            url=url, status=self.status, content_type="text/html",
            body=self.body.encode("utf-8"),
        )


_SEARCH_HTML = """
<html><body>
<div class="result">
  <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa">First result</a>
  <a class="result__snippet" href="#">First snippet</a>
</div>
<div class="result">
  <a class="result__a" href="https://example.org/b">Second result</a>
  <a class="result__snippet">Second snippet</a>
</div>
</body></html>
"""

_BING_HTML = """
<html><body><ol id="b_results">
<li class="b_algo"><h2><a href="https://python.org/"><strong>Python</strong>.org</a></h2>
  <div class="b_caption"><p class="b_lineclamp2">The official home of Python.</p></div></li>
<li class="b_algo"><h2><a href="https://example.net/">Second</a></h2>
  <ul><li>nested</li></ul><p>A second snippet.</p></li>
</ol></body></html>
"""


class _FallbackClient(_FakeClient):
    """DuckDuckGo is unreachable; Bing answers."""

    async def get(self, url, **kwargs):
        if "duckduckgo" in url:
            raise SafeHttpError("web request failed")
        return await super().get(url, **kwargs)


@pytest.mark.asyncio
async def test_web_search_parses_results_and_unwraps_redirects():
    client = _FakeClient(_SEARCH_HTML)
    out = await WebSearchTool(client=client, api_key="").execute(query="example")
    assert "1. First result" in out
    assert "https://example.com/a" in out
    assert "2. Second result" in out and "https://example.org/b" in out
    assert "First snippet" in out
    assert client.calls[0]["params"] == {"q": "example", "kl": "wt-wt"}


@pytest.mark.asyncio
async def test_web_search_limits_and_empty_results():
    out = await WebSearchTool(
        client=_FakeClient(_SEARCH_HTML), api_key=""
    ).execute(query="example", max_results=1)
    assert "First result" in out and "Second result" not in out

    failed = await WebSearchTool(
        client=_FakeClient("<html>no results</html>"), api_key=""
    ).execute(query="example")
    assert failed.is_error and "no results" in failed


@pytest.mark.asyncio
async def test_web_search_falls_back_to_bing(monkeypatch):
    monkeypatch.delenv("DEEPCODE_WEB_SEARCH_URL", raising=False)
    client = _FallbackClient(_BING_HTML)
    out = await WebSearchTool(client=client, api_key="").execute(query="python")
    assert "1. Python.org" in out
    assert "https://python.org/" in out
    assert "The official home of Python." in out
    assert "2. Second" in out and "A second snippet." in out
    assert any("bing.com" in call["url"] for call in client.calls)


@pytest.mark.asyncio
async def test_web_search_requires_a_query():
    out = await WebSearchTool(client=_FakeClient(_SEARCH_HTML), api_key="").execute(
        query="  "
    )
    assert "query is required" in out


class _FakePoster:
    def __init__(self, payload: dict | None = None, *, error: Exception | None = None):
        self.payload = payload or {"results": []}
        self.error = error
        self.calls: list[dict] = []

    async def post_json(self, url, *, headers, body):
        self.calls.append({"url": url, "headers": headers, "body": body})
        if self.error is not None:
            raise self.error
        return self.payload


@pytest.mark.asyncio
async def test_web_search_prefers_the_deepseek_search_api():
    poster = _FakePoster(
        {
            "results": [
                {
                    "title": "DeepSeek result",
                    "url": "https://api.example.com/page",
                    "snippet": "From the\nAPI.",
                }
            ]
        }
    )
    client = _FakeClient(_SEARCH_HTML)
    tool = WebSearchTool(client=client, search_api=poster, api_key="test-key")
    out = await tool.execute(query="x" * 200, max_results=3)
    assert "1. DeepSeek result" in out and "https://api.example.com/page" in out
    assert "From the API." in out
    assert client.calls == []
    call = poster.calls[0]
    assert call["url"] == "https://api.deepseek.com/v1/tools/search"
    assert call["headers"]["Authorization"] == "Bearer test-key"
    assert len(call["body"]["query"]) == 128
    assert call["body"]["count"] == 3
    # The key must never appear in the rendered tool output.
    assert "test-key" not in out


@pytest.mark.asyncio
async def test_web_search_falls_back_when_the_search_api_fails(monkeypatch):
    monkeypatch.delenv("DEEPCODE_WEB_SEARCH_URL", raising=False)
    poster = _FakePoster(error=SafeHttpError("search API returned HTTP 503"))
    client = _FakeClient(_SEARCH_HTML)
    tool = WebSearchTool(client=client, search_api=poster, api_key="test-key")
    out = await tool.execute(query="example")
    assert "1. First result" in out
    assert poster.calls and client.calls


@pytest.mark.asyncio
async def test_web_search_skips_the_search_api_without_a_key():
    poster = _FakePoster({"results": [{"title": "no", "url": "https://example.com"}]})
    client = _FakeClient(_SEARCH_HTML)
    tool = WebSearchTool(client=client, search_api=poster, api_key="")
    out = await tool.execute(query="example")
    assert "First result" in out
    assert poster.calls == []


def test_search_api_key_resolution_honours_the_explicit_override(monkeypatch):
    monkeypatch.setenv("DEEPCODE_WEB_SEARCH_API_KEY", "  explicit-key  ")
    assert web_search_module.resolve_search_api_key() == "explicit-key"
    # An explicitly empty override disables the engine; it does not fall
    # through to whatever the provider connection is configured with.
    monkeypatch.setenv("DEEPCODE_WEB_SEARCH_API_KEY", "")
    assert web_search_module.resolve_search_api_key() is None


# -- background shells -------------------------------------------------------


async def _read_until_exit(shells, shell_id: str, timeout: float = 20) -> str:
    chunks: list[str] = []
    for _ in range(int(timeout * 10)):
        text, _ = await shells.read_output(shells.get(shell_id))
        if text:
            chunks.append(text)
        shell = shells.get(shell_id)
        if shell is not None and not shell.running:
            text, _ = await shells.read_output(shell)
            if text:
                chunks.append(text)
            return "".join(chunks)
        await asyncio.sleep(0.1)
    raise AssertionError("background shell did not exit in time")


@pytest.mark.asyncio
async def test_background_bash_reports_output_and_exit(tmp_path):
    tool = BashTool(str(tmp_path))
    started = await tool.execute(
        command="printf 'alpha\\n'; sleep 0.3; printf 'omega\\n'",
        run_in_background=True,
    )
    shell_id = started.metadata["shell_id"]
    assert f"Started background shell {shell_id}" in started

    shells = get_background_shells(str(tmp_path))
    output_tool = BashOutputTool(shells)
    first = await output_tool.execute(shell_id=shell_id, wait_seconds=10)
    assert "alpha" in first
    assert shell_id in first

    text = await _read_until_exit(shells, shell_id)
    assert "omega" in text
    final = await output_tool.execute(shell_id=shell_id)
    assert "exited (code 0)" in final


@pytest.mark.asyncio
async def test_background_bash_filter_and_kill(tmp_path):
    tool = BashTool(str(tmp_path))
    started = await tool.execute(
        command="printf 'keep\\nskip\\nkeep2\\n'", run_in_background=True
    )
    shell_id = started.metadata["shell_id"]
    shells = get_background_shells(str(tmp_path))
    out = await BashOutputTool(shells).execute(
        shell_id=shell_id, filter="keep", wait_seconds=10
    )
    assert "keep" in out and "skip" not in out

    sleeper = await tool.execute(command="sleep 30", run_in_background=True)
    sleeper_id = sleeper.metadata["shell_id"]
    await asyncio.sleep(0.3)
    killed = await BashKillTool(shells).execute(shell_id=sleeper_id)
    assert "stopped" in killed
    assert not shells.get(sleeper_id).running


@pytest.mark.asyncio
async def test_background_bash_refused_for_read_only_workspace(tmp_path):
    if not fences_writes():
        pytest.skip("the sandbox cannot fence writes on this host")
    tool = BashTool(str(tmp_path), read_only_workspace=True)
    out = await tool.execute(command="sleep 30", run_in_background=True)
    assert "read-only workspace" in out


@pytest.mark.asyncio
async def test_background_unknown_shell_id(tmp_path):
    shells = get_background_shells(str(tmp_path))
    out = await BashOutputTool(shells).execute(shell_id="bash-999")
    assert "no background shell" in out
    out = await BashKillTool(shells).execute(shell_id="bash-999")
    assert "no background shell" in out
