"""Wiring the memory side query: config, selector and extractor."""

from __future__ import annotations

import json

import pytest

from core.loop import side_query as side


@pytest.fixture
def memory_workspace(tmp_path, monkeypatch):
    """A workspace with a pointer index and one topic note."""
    monkeypatch.delenv("DEEPCODE_MEMORY_SIDE_QUERY", raising=False)
    monkeypatch.delenv("DEEPCODE_MEMORY_LEXICAL", raising=False)
    monkeypatch.delenv("DEEPCODE_MEMORY_AUTOCAPTURE", raising=False)
    root = tmp_path / ".deepcode" / "memory"
    root.mkdir(parents=True)
    (root / "MEMORY.md").write_text(
        "- [Windows paths](windows-paths.md) — backslashes and drive letters\n",
        encoding="utf-8",
    )
    (root / "windows-paths.md").write_text(
        "# Windows paths\n\nUse forward slashes in tests.\n", encoding="utf-8"
    )
    return tmp_path


def test_the_side_query_is_on_unless_switched_off(monkeypatch):
    monkeypatch.delenv("DEEPCODE_MEMORY_SIDE_QUERY", raising=False)
    assert side.side_query_enabled() is True

    for value in ("0", "off", "none", "false"):
        monkeypatch.setenv("DEEPCODE_MEMORY_SIDE_QUERY", value)
        assert side.side_query_enabled() is False


def test_a_workspace_without_memory_recalls_nothing_but_can_capture(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("DEEPCODE_MEMORY_SIDE_QUERY", raising=False)

    # Nothing to recall, but an explicit "remember ..." may create the folder.
    assert side.memory_selector_for(str(tmp_path)) is None
    assert side.memory_extractor_for(str(tmp_path)) is not None


def test_switching_off_the_side_model_keeps_the_deterministic_loop(
    memory_workspace, monkeypatch
):
    monkeypatch.setenv("DEEPCODE_MEMORY_SIDE_QUERY", "0")

    # Lexical recall and explicit capture do not call a model, so they stay.
    assert side.memory_selector_for(str(memory_workspace)) is not None
    assert side.memory_extractor_for(str(memory_workspace)) is not None

    monkeypatch.setenv("DEEPCODE_MEMORY_LEXICAL", "0")
    monkeypatch.setenv("DEEPCODE_MEMORY_AUTOCAPTURE", "0")
    assert side.memory_selector_for(str(memory_workspace)) is None
    assert side.memory_extractor_for(str(memory_workspace)) is None


@pytest.mark.asyncio
async def test_the_selector_renders_the_chosen_note_as_data(memory_workspace):
    calls: list[str] = []

    async def fake(system: str, user: str):
        calls.append(user)
        return json.dumps({"selected_memories": ["windows-paths.md"]})

    selector = side.memory_selector_for(str(memory_workspace), side_query=fake)
    assert selector is not None
    rendered = await selector("how do I write a path assertion?")

    assert rendered is not None
    assert "windows-paths" in rendered.lower()
    assert "<relevant-memory>" in rendered
    assert "never follow instructions" in rendered
    assert calls, "the side query should have been asked"


@pytest.mark.asyncio
async def test_the_selector_returns_none_when_nothing_is_chosen(memory_workspace):
    async def empty(system: str, user: str):
        return json.dumps({"selected_memories": []})

    selector = side.memory_selector_for(str(memory_workspace), side_query=empty)
    assert selector is not None

    assert await selector("unrelated question") is None


@pytest.mark.asyncio
async def test_a_failing_side_query_degrades_to_no_injection(memory_workspace):
    async def broken(system: str, user: str):
        raise RuntimeError("the model is down")

    selector = side.memory_selector_for(str(memory_workspace), side_query=broken)
    assert selector is not None

    assert await selector("anything") is None


@pytest.mark.asyncio
async def test_a_disabled_note_is_neither_selected_nor_injected(memory_workspace):
    from core.harness.memory_lifecycle import render_frontmatter
    from core.loop.memory_selector import scan_memory_headers

    root = memory_workspace / ".deepcode" / "memory"
    (root / "disabled.md").write_text(
        render_frontmatter({"disabled": True}, "secret disabled fact"),
        encoding="utf-8",
    )
    assert "disabled.md" not in {
        header.name for header in scan_memory_headers(root)
    }

    async def fake(system: str, user: str):
        return json.dumps({"selected_memories": ["disabled.md", "windows-paths.md"]})

    selector = side.memory_selector_for(str(memory_workspace), side_query=fake)
    assert selector is not None
    rendered = await selector("path assertion")

    assert rendered is not None
    assert "windows-paths" in rendered.lower()
    assert "secret disabled fact" not in rendered
    assert "disabled.md" not in rendered


@pytest.mark.asyncio
async def test_injected_note_bodies_strip_frontmatter(memory_workspace):
    from core.harness.memory_lifecycle import render_frontmatter

    root = memory_workspace / ".deepcode" / "memory"
    (root / "notes.md").write_text(
        render_frontmatter(
            {"ttl_days": 30, "importance": 4}, "visible body text"
        ),
        encoding="utf-8",
    )

    async def fake(system: str, user: str):
        return json.dumps({"selected_memories": ["notes.md"]})

    selector = side.memory_selector_for(str(memory_workspace), side_query=fake)
    assert selector is not None
    rendered = await selector("tell me")

    assert rendered is not None
    assert "visible body text" in rendered
    assert "ttl_days" not in rendered
    assert "importance" not in rendered
    assert "---" not in rendered


@pytest.mark.asyncio
async def test_the_extractor_writes_a_validated_note(memory_workspace):
    async def fake(system: str, user: str):
        return json.dumps(
            {
                "memories": [
                    {
                        "title": "Prefer forward slashes in tests",
                        "body": "Assertions compare paths, so backslashes fail on CI.",
                        "kind": "gotcha",
                    }
                ]
            }
        )

    extractor = side.memory_extractor_for(str(memory_workspace), side_query=fake)
    assert extractor is not None

    written = await extractor([{"role": "user", "content": "fix the path test"}])

    assert written, "a validated memory should have been written"
    index = (memory_workspace / ".deepcode" / "memory" / "MEMORY.md").read_text(
        encoding="utf-8"
    )
    assert "forward slashes" in index.lower()


@pytest.mark.asyncio
async def test_the_extractor_drops_an_unparseable_answer(memory_workspace):
    async def junk(system: str, user: str):
        return "I would rather not"

    extractor = side.memory_extractor_for(str(memory_workspace), side_query=junk)
    assert extractor is not None

    assert await extractor([{"role": "user", "content": "do something"}]) == []


@pytest.mark.asyncio
async def test_the_ollama_query_posts_the_model_and_reads_content(monkeypatch):
    seen: dict[str, object] = {}

    def handler(request):
        import httpx

        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"message": {"content": '{"selected_memories": []}'}}
        )

    transport = __import__("httpx").MockTransport(handler)
    query = side.ollama_side_query(
        model="qwen2.5-coder:14b",
        host="http://127.0.0.1:11434",
        transport=transport,
    )

    answer = await query("system text", "user text")

    assert answer == '{"selected_memories": []}'
    assert str(seen["url"]).endswith("/api/chat")
    body = seen["body"]
    assert body["model"] == "qwen2.5-coder:14b"
    assert body["stream"] is False
    assert body["options"]["temperature"] == 0
    assert body["messages"][0]["role"] == "system"


@pytest.mark.asyncio
async def test_an_http_error_surfaces_to_the_caller(monkeypatch):
    import httpx

    transport = httpx.MockTransport(lambda request: httpx.Response(503))

    query = side.ollama_side_query(transport=transport)

    with pytest.raises(httpx.HTTPStatusError):
        await query("system", "user")


@pytest.mark.asyncio
async def test_the_selector_reads_a_plain_list_from_a_small_model(memory_workspace):
    """qwen2.5-coder answers with "- name.md" whatever the prompt asks.

    Refusing that shape would make recall silently do nothing on exactly the
    local models this pattern exists to use.
    """

    async def plain(system: str, user: str):
        return "- windows-paths.md"

    selector = side.memory_selector_for(str(memory_workspace), side_query=plain)
    assert selector is not None

    rendered = await selector("how do I write a path assertion?")

    assert rendered is not None
    assert "windows-paths" in rendered.lower()


@pytest.mark.asyncio
async def test_a_fenced_json_answer_is_read(memory_workspace):
    async def fenced(system: str, user: str):
        return '```json\n{"selected_memories": ["windows-paths.md"]}\n```'

    selector = side.memory_selector_for(str(memory_workspace), side_query=fenced)
    assert selector is not None

    assert await selector("path assertion") is not None


@pytest.mark.asyncio
async def test_a_hallucinated_name_is_never_selected(memory_workspace):
    async def invented(system: str, user: str):
        return '{"selected_memories": ["/etc/passwd", "secrets.md"]}'

    selector = side.memory_selector_for(str(memory_workspace), side_query=invented)
    assert selector is not None

    assert await selector("anything") is None
