"""One-shot MCP prompt/resource invocation helpers."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from core.mcp import invoke
from core.mcp.models import McpServerDefinition, ResolvedMcpServer


def _server() -> ResolvedMcpServer:
    return ResolvedMcpServer(
        server_id="srv_1",
        name="demo",
        source="user",
        definition=McpServerDefinition(type="stdio", command="demo"),
        config_dir=Path.cwd() / ".deepcode",
        workspace=Path.cwd(),
    )


class _PromptArgument:
    def __init__(self, name, description=None, required=False):
        self.name = name
        self.description = description
        self.required = required


class _Prompt:
    def __init__(self, name):
        self.name = name
        self.description = f"{name} description"
        self.arguments = [_PromptArgument("topic", "what to write", True)]


class _Resource:
    def __init__(self, uri):
        self.uri = uri
        self.name = uri.rsplit("/", 1)[-1]
        self.mimeType = "text/plain"
        self.description = "demo resource"


class _TextContent:
    type = "text"

    def __init__(self, text):
        self.text = text


class _PromptMessage:
    def __init__(self, role, text):
        self.role = role
        self.content = _TextContent(text)


class _PromptResult:
    description = "rendered"
    messages = [
        _PromptMessage("user", "Write about Python"),
        _PromptMessage("assistant", "Sure"),
    ]


class _ResourceContent:
    def __init__(self, uri, text):
        self.uri = uri
        self.text = text
        self.mimeType = "text/plain"


class _ReadResult:
    def __init__(self, uri):
        self.contents = [_ResourceContent(uri, "hello")]


class _FakeConnection:
    prompt_count = 1
    resources_supported = True

    def __init__(self, server, **kwargs):
        self.server = server
        self.closed = False

    async def start(self):
        return ()

    async def list_prompts(self):
        return (_Prompt("summarize"),)

    async def list_resources(self):
        return (_Resource("file:///notes.txt"),)

    async def get_prompt(self, name, arguments=None):
        assert name == "summarize"
        assert arguments == {"topic": "rust"}
        return _PromptResult()

    async def read_resource(self, uri):
        return _ReadResult(uri)

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def fake_connection(monkeypatch):
    monkeypatch.setattr(invoke, "McpConnection", _FakeConnection)


def test_describe_lists_prompts_and_resources():
    result = asyncio.run(invoke.describe_mcp_server(_server()))
    assert result.ok is True
    assert [prompt.name for prompt in result.prompts] == ["summarize"]
    assert result.prompts[0].arguments[0].required is True
    assert [resource.uri for resource in result.resources] == ["file:///notes.txt"]
    assert result.truncated is False


def test_get_prompt_serializes_messages():
    result = asyncio.run(
        invoke.get_mcp_prompt(_server(), "summarize", {"topic": "rust"})
    )
    assert result.ok is True
    assert result.description == "rendered"
    assert list(result.messages) == [
        {"role": "user", "content": {"type": "text", "text": "Write about Python"}},
        {"role": "assistant", "content": {"type": "text", "text": "Sure"}},
    ]


def test_read_resource_serializes_text():
    result = asyncio.run(invoke.read_mcp_resource(_server(), "file:///notes.txt"))
    assert result.ok is True
    assert list(result.contents) == [
        {
            "type": "text",
            "text": "hello",
        }
    ]


def test_failure_is_reported_not_raised(monkeypatch):
    class _Broken(_FakeConnection):
        async def start(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(invoke, "McpConnection", _Broken)
    result = asyncio.run(invoke.describe_mcp_server(_server()))
    assert result.ok is False
    assert "boom" in (result.error or "")
