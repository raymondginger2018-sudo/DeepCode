"""Two MCP entries must agree on which transports exist.

Why this file exists
--------------------
DEEPCODE has two MCP stacks on purpose:

* ``core.mcp`` -- the live stack. ``McpConnection._open_transport`` is the
  single "South" adapter (stdio / sse / streamableHttp).
* ``core.agent_runtime.tools.mcp`` -- the legacy path kept alive by
  ``core.compat``, which is a drop-in replacement for ``mcp_agent``. It
  carries its own copy of the same three-way dispatch.

The duplication is deliberate: a compat shim is allowed to evolve on its own
side of the seam, and collapsing it into ``core.mcp`` would mean translating
``MCPServerConfig`` into ``ResolvedMcpServer`` just to delete duplicate lines.
What is *not* allowed is the two sides disagreeing about the vocabulary -- that
is how a config silently stops working on one path and not the other.

So the contract locked here is:

    the set of names the legacy dispatcher opens == the set the model allows

``McpServerDefinition.type`` is the single source of truth. If a fourth
transport is ever added, add it to ``core.mcp.connection._open_transport``
first, then teach the legacy path, then extend ``EXPECTED`` here. Adding it to
only one side fails this file.

See also ``_archive/2026-11-21_mcp-server-transport-legacy/`` -- 920 lines of
an earlier "pluggable transport" abstraction that had the shape of this seam
and zero adapters. One adapter is a hypothetical seam; two adapters is a real
one; three names in one place beats a framework in three places.
"""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core.agent_runtime.tools.mcp import MCPServerConfig, connect_mcp_servers
from core.agent_runtime.tools.registry import ToolRegistry
from core.mcp.models import McpServerDefinition

# The one set both sides must agree on. Mirrors
# ``McpServerDefinition.type`` -- test_the_model_exposes_exactly_these_names
# fails loudly if the model drifts, so this literal cannot rot silently.
EXPECTED_TRANSPORTS = frozenset({"stdio", "sse", "streamableHttp"})


def _definition(transport: str) -> McpServerDefinition:
    """A minimal valid definition for ``transport``."""
    transport_fields = (
        {"command": sys.executable}
        if transport == "stdio"
        else {"url": "http://127.0.0.1:9/mcp"}
    )
    return McpServerDefinition.model_validate({"type": transport, **transport_fields})


def test_the_model_exposes_exactly_these_names() -> None:
    """``McpServerDefinition.type`` is the vocabulary's single source of truth."""
    annotation = McpServerDefinition.model_fields["type"].annotation
    accepted = frozenset(getattr(annotation, "__args__", ()))
    assert accepted == EXPECTED_TRANSPORTS


@pytest.mark.parametrize("transport", sorted(EXPECTED_TRANSPORTS))
def test_each_allowed_transport_builds_a_definition(transport: str) -> None:
    assert _definition(transport).type == transport


def test_a_fourth_transport_is_rejected_by_the_model() -> None:
    """A name outside the vocabulary never reaches a dispatcher."""
    with pytest.raises(ValidationError):
        _definition("websocket")


class _FakeSession:
    """Just enough of ``mcp.ClientSession`` to finish a connect."""

    def __init__(self, read, write) -> None:
        self.read = read
        self.write = write

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc_info) -> bool:
        return False

    async def initialize(self) -> None:
        return None

    async def list_tools(self):
        return SimpleNamespace(tools=[])

    async def list_resources(self):
        return SimpleNamespace(resources=[])

    async def list_prompts(self):
        return SimpleNamespace(prompts=[])


def _spy(label: str, calls: list[str], arity: int):
    """A stand-in client that records which transport was opened."""

    @asynccontextmanager
    async def _client(*args, **kwargs):
        calls.append(label)
        yield ("read", "write") if arity == 2 else ("read", "write", "session")

    return _client


@pytest.fixture
def patched_sdk(monkeypatch):
    """Replace the three SDK clients so no socket or process is opened."""
    calls: list[str] = []
    for target, label, arity in (
        ("mcp.client.stdio.stdio_client", "stdio", 2),
        ("mcp.client.sse.sse_client", "sse", 2),
        ("mcp.client.streamable_http.streamablehttp_client", "streamableHttp", 3),
    ):
        monkeypatch.setattr(target, _spy(label, calls, arity))
    monkeypatch.setattr("mcp.ClientSession", _FakeSession)
    # Keep the test off the filesystem: the stderr log is not under test.
    monkeypatch.setattr(
        "core.agent_runtime.tools.mcp._open_mcp_stderr_log",
        lambda *args, **kwargs: None,
    )
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", sorted(EXPECTED_TRANSPORTS))
async def test_legacy_path_opens_every_transport_the_model_allows(
    transport: str, patched_sdk: list[str]
) -> None:
    """Each allowed name reaches its own client -- none falls through."""
    cfg = MCPServerConfig(
        name="contract",
        type=transport,
        command=sys.executable if transport == "stdio" else None,
        url=None if transport == "stdio" else "http://127.0.0.1:9/mcp",
    )
    registry = ToolRegistry()

    stacks = await connect_mcp_servers({"contract": cfg}, registry)
    try:
        assert patched_sdk == [transport]
        assert "contract" in stacks, "a connecting server must yield its stack"
    finally:
        await registry.aclose()


@pytest.mark.asyncio
async def test_legacy_path_skips_a_transport_the_model_rejects() -> None:
    """An unknown name is skipped, not silently routed to a real transport."""
    registry = ToolRegistry()
    stacks = await connect_mcp_servers(
        {
            "bogus": MCPServerConfig(
                name="bogus",
                type="websocket",
                url="http://127.0.0.1:9/mcp",
            )
        },
        registry,
    )
    try:
        assert dict(stacks) == {}
        assert list(registry.tool_names) == []
    finally:
        await registry.aclose()


FIXTURE_SERVER = Path(__file__).parent / "fixtures" / "mcp_runtime_server.py"


@pytest.mark.asyncio
async def test_the_legacy_fixture_still_serves_a_real_stdio_session() -> None:
    """stdio is a real child process, not just a patched constructor.

    A regression in ``normalize_stdio_command`` or the stdio branch shows up
    here even when the spied-SDK tests above still pass.
    """
    registry = ToolRegistry()
    stacks = await connect_mcp_servers(
        {
            "fixture": MCPServerConfig(
                name="fixture",
                type="stdio",
                command=sys.executable,
                args=[str(FIXTURE_SERVER)],
            )
        },
        registry,
    )
    try:
        assert "fixture" in stacks
        assert "mcp_fixture_read_value" in list(registry.tool_names)
    finally:
        await registry.aclose()
