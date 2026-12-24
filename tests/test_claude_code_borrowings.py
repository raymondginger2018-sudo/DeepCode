"""Regression tests for the Claude Code architecture borrowings.

Each test names the invariant it protects:

* read-only tools may start during streaming, writes may not;
* a shell failure cancels only its own batch, and the cancelled calls still
  get a ``tool_result``;
* a cancelled run reports a complete assistant→tool pairing;
* compaction stops after repeated summarization failures;
* the idle arm clears stale results even below the pressure line;
* deferred schemas stay out of the prompt until ``tool_search`` loads them;
* memory selection accepts only real filenames;
* ``sleep`` waits without a subprocess and is cancellable.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agent_runtime.hook import AgentHook
from core.agent_runtime.microcompact import MicrocompactPolicy
from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.tools.base import Tool, tool_parameters
from core.agent_runtime.tools.registry import ToolRegistry
from core.harness.tools.sleep import SleepTool
from core.harness.tools.tool_search import ToolSearchTool
from core.loop.memory_selector import (
    MemoryHeader,
    build_memory_context,
    scan_memory_headers,
    select_relevant_memories,
)
from core.providers.base import LLMResponse, ToolCallRequest


class _StreamingHook(AgentHook):
    def wants_streaming(self) -> bool:
        return True


@tool_parameters({"type": "object", "properties": {"x": {"type": "integer"}}})
class SlowReadTool(Tool):
    def __init__(self, delay: float = 0.15) -> None:
        self.delay = delay
        self.starts = 0
        self.finishes = 0
        self.response_was_back = None
        self.provider: Any = None

    @property
    def name(self) -> str:
        return "slow_read"

    @property
    def description(self) -> str:
        return "Read something slowly."

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> Any:
        self.starts += 1
        self.response_was_back = bool(getattr(self.provider, "returned", False))
        await asyncio.sleep(self.delay)
        self.finishes += 1
        return "read-ok"


@tool_parameters({"type": "object", "properties": {"x": {"type": "integer"}}})
class SlowSendMessageTool(SlowReadTool):
    @property
    def name(self) -> str:
        return "send_message"


@tool_parameters({"type": "object", "properties": {"x": {"type": "integer"}}})
class SlowWriteTool(Tool):
    def __init__(self) -> None:
        self.starts = 0

    @property
    def name(self) -> str:
        return "slow_write"

    @property
    def description(self) -> str:
        return "Write something slowly."

    async def execute(self, **kwargs: Any) -> Any:
        self.starts += 1
        return "write-ok"


@tool_parameters({"type": "object", "properties": {"x": {"type": "integer"}}})
class FailFastTool(Tool):
    def __init__(self, *, abort_siblings: bool) -> None:
        self._abort = abort_siblings

    @property
    def name(self) -> str:
        return "fail_fast"

    @property
    def description(self) -> str:
        return "Fail immediately."

    @property
    def read_only(self) -> bool:
        return True

    @property
    def cancels_siblings_on_error(self) -> bool:
        return self._abort

    async def execute(self, **kwargs: Any) -> Any:
        await asyncio.sleep(0.01)
        return "Error: boom"


@tool_parameters({"type": "object", "properties": {"x": {"type": "integer"}}})
class SlowSiblingTool(Tool):
    def __init__(self) -> None:
        self.finished = False

    @property
    def name(self) -> str:
        return "slow_sibling"

    @property
    def description(self) -> str:
        return "Finish later."

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> Any:
        await asyncio.sleep(0.5)
        self.finished = True
        return "finished"


class _PrefetchProvider:
    """Streams a read-only call before returning the response."""

    def __init__(self, call: ToolCallRequest, *, delay: float = 0.02) -> None:
        self.call = call
        self.delay = delay
        self.calls = 0
        self.returned = False

    def get_default_model(self) -> str:
        return "fake-model"

    async def chat_stream_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        if self.calls == 1:
            ready = kwargs.get("on_tool_call_ready")
            if ready is not None:
                await ready(self.call)
            await asyncio.sleep(self.delay)
            self.returned = True
            return LLMResponse(
                content="",
                tool_calls=[self.call],
                finish_reason="tool_calls",
            )
        self.returned = True
        return LLMResponse(content="done", finish_reason="stop")

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        return await self.chat_stream_with_retry(**kwargs)


def _spec(provider: Any, registry: ToolRegistry, **overrides: Any) -> AgentRunSpec:
    defaults: dict[str, Any] = {
        "initial_messages": [
            {"role": "system", "content": "You are a test agent."},
            {"role": "user", "content": "go"},
        ],
        "tools": registry,
        "model": provider.get_default_model(),
        "max_iterations": 4,
        "max_tool_result_chars": 10_000,
        "hook": _StreamingHook(),
        "concurrent_tools": True,
        "streaming_tool_prefetch": True,
    }
    defaults.update(overrides)
    return AgentRunSpec(**defaults)


@pytest.mark.asyncio
async def test_read_only_tool_starts_before_response_returns() -> None:
    registry = ToolRegistry()
    tool = SlowReadTool(delay=0.15)
    registry.register(tool)
    call = ToolCallRequest(id="c1", name="slow_read", arguments={"x": 1})
    provider = _PrefetchProvider(call, delay=0.02)
    tool.provider = provider

    result = await AgentRunner(provider).run(_spec(provider, registry))

    assert result.final_content == "done"
    assert tool.starts == 1  # prefetch + dispatch must not double-run
    assert tool.finishes == 1
    assert tool.response_was_back is False


@pytest.mark.asyncio
async def test_write_tool_is_not_prefetched() -> None:
    registry = ToolRegistry()
    tool = SlowWriteTool()
    registry.register(tool)
    call = ToolCallRequest(id="c1", name="slow_write", arguments={"x": 1})
    provider = _PrefetchProvider(call, delay=0.02)

    await AgentRunner(provider).run(_spec(provider, registry))

    assert tool.starts == 1


@pytest.mark.asyncio
async def test_send_message_is_never_prefetched() -> None:
    registry = ToolRegistry()
    tool = SlowSendMessageTool(delay=0.15)
    assert tool.concurrency_safe is True
    assert tool.prefetchable is False
    registry.register(tool)
    call = ToolCallRequest(id="c1", name="send_message", arguments={"x": 1})
    provider = _PrefetchProvider(call, delay=0.02)
    tool.provider = provider

    await AgentRunner(provider).run(_spec(provider, registry))

    assert tool.starts == 1
    assert tool.response_was_back is True


@pytest.mark.asyncio
async def test_shell_failure_cancels_siblings_with_tool_results() -> None:
    registry = ToolRegistry()
    fail = FailFastTool(abort_siblings=True)
    slow = SlowSiblingTool()
    registry.register(fail)
    registry.register(slow)
    calls = [
        ToolCallRequest(id="a", name="fail_fast", arguments={}),
        ToolCallRequest(id="b", name="slow_sibling", arguments={}),
    ]

    class Provider:
        def get_default_model(self) -> str:
            return "fake-model"

        async def chat_stream_with_retry(self, **kwargs: Any) -> LLMResponse:
            if kwargs.get("on_tool_call_ready"):
                # no prefetch here: the failing tool is first
                pass
            if not hasattr(self, "first"):
                self.first = True
                return LLMResponse(
                    content="", tool_calls=calls, finish_reason="tool_calls"
                )
            return LLMResponse(content="done", finish_reason="stop")

        async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
            return await self.chat_stream_with_retry(**kwargs)

    started = time.monotonic()
    provider = Provider()
    result = await AgentRunner(provider).run(
        _spec(provider, registry, streaming_tool_prefetch=False)
    )
    elapsed = time.monotonic() - started

    assert elapsed < 0.4
    assert slow.finished is False
    assert any("cancelled" in str(message.get("content", "")) for message in result.messages)


@pytest.mark.asyncio
async def test_non_shell_failure_does_not_cancel_siblings() -> None:
    registry = ToolRegistry()
    fail = FailFastTool(abort_siblings=False)
    slow = SlowSiblingTool()
    registry.register(fail)
    registry.register(slow)
    calls = [
        ToolCallRequest(id="a", name="fail_fast", arguments={}),
        ToolCallRequest(id="b", name="slow_sibling", arguments={}),
    ]

    class Provider:
        def get_default_model(self) -> str:
            return "fake-model"

        async def chat_stream_with_retry(self, **kwargs: Any) -> LLMResponse:
            if not hasattr(self, "first"):
                self.first = True
                return LLMResponse(
                    content="", tool_calls=calls, finish_reason="tool_calls"
                )
            return LLMResponse(content="done", finish_reason="stop")

        async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
            return await self.chat_stream_with_retry(**kwargs)

    provider = Provider()
    result = await AgentRunner(provider).run(
        _spec(provider, registry, streaming_tool_prefetch=False)
    )

    assert slow.finished is True
    assert any("finished" in str(message.get("content", "")) for message in result.messages)


@pytest.mark.asyncio
async def test_cancelled_run_reports_backfilled_tool_result() -> None:
    registry = ToolRegistry()
    tool = SlowSiblingTool()
    registry.register(tool)
    call = ToolCallRequest(id="hang", name="slow_sibling", arguments={})
    seen: list[list[dict[str, Any]]] = []

    class Provider:
        def get_default_model(self) -> str:
            return "fake-model"

        async def chat_stream_with_retry(self, **kwargs: Any) -> LLMResponse:
            return LLMResponse(
                content="", tool_calls=[call], finish_reason="tool_calls"
            )

        async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
            return await self.chat_stream_with_retry(**kwargs)

    def history_sink(messages: list[dict[str, Any]]) -> None:
        seen.append([dict(message) for message in messages])

    spec = _spec(
        Provider(),
        registry,
        streaming_tool_prefetch=False,
        history_sink=history_sink,
    )
    run = asyncio.create_task(AgentRunner(Provider()).run(spec))
    await asyncio.sleep(0.05)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    assert seen, "history must be reported after cancellation"
    last = seen[-1]
    tool_messages = [m for m in last if m.get("role") == "tool"]
    assert any(m.get("tool_call_id") == "hang" for m in tool_messages)


@pytest.mark.asyncio
async def test_compaction_circuit_breaker_stops_after_three_failures() -> None:
    registry = ToolRegistry()
    provider = _PrefetchProvider(
        ToolCallRequest(id="c", name="slow_read", arguments={})
    )
    runner = AgentRunner(provider)
    spec = _spec(
        provider,
        registry,
        context_window_tokens=1000,
        context_block_limit=100,
        max_tokens=50,
        max_iterations=1,
    )
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    calls = 0

    async def no_summary(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1

    runner._estimate_prompt = lambda spec, msgs: 1000  # type: ignore[assignment]
    runner._summarize = no_summary  # type: ignore[assignment]

    for index in range(4):
        messages.append({"role": "user", "content": f"next {index}"})
        await runner._maybe_compact(spec, messages)

    assert calls == 3


def test_idle_microcompact_clears_below_pressure() -> None:
    provider = _PrefetchProvider(ToolCallRequest(id="c", name="slow_read", arguments={}))
    runner = AgentRunner(provider)
    spec = _spec(
        provider,
        ToolRegistry(),
        microcompact=MicrocompactPolicy(
            keep_recent_tool_results=0, idle_timeout_s=10.0, min_savings_tokens=1
        ),
    )
    messages = [
        {"role": "system", "content": "s"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "old",
                    "type": "function",
                    "function": {"name": "read", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "old", "name": "read", "content": "x" * 4000},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "new",
                    "type": "function",
                    "function": {"name": "read", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "new", "name": "read", "content": "fresh"},
    ]

    runner._maybe_idle_microcompact(spec, messages, idle_seconds=1.0)
    assert messages[2]["content"] == "x" * 4000

    runner._maybe_idle_microcompact(spec, messages, idle_seconds=20.0)
    assert messages[2]["content"] == "[Old tool result content cleared]"
    assert messages[4]["content"] == "fresh"


@tool_parameters({"type": "object", "properties": {"q": {"type": "string"}}})
class _DeferredTool(Tool):
    @property
    def name(self) -> str:
        return "mcp_server_search"

    @property
    def description(self) -> str:
        return "Search a remote service."

    @property
    def deferred(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> Any:
        return "found"


def test_deferred_schema_requires_tool_search() -> None:
    registry = ToolRegistry()
    deferred = _DeferredTool()
    registry.register(deferred)
    registry.register(ToolSearchTool(registry))
    spec = _spec(
        _PrefetchProvider(ToolCallRequest(id="c", name="slow_read", arguments={})),
        registry,
    )

    visible = {registry._schema_name(schema) for schema in spec.tool_definitions()}
    assert "mcp_server_search" not in visible

    notice = spec.deferred_tool_notice()
    assert notice is not None and "mcp_server_search" in notice

    result = asyncio.run(
        registry.get("tool_search").execute(query="select:mcp_server_search")
    )
    assert "<functions>" in result
    assert "mcp_server_search" in result

    visible = {registry._schema_name(schema) for schema in spec.tool_definitions()}
    assert "mcp_server_search" in visible


def test_deferred_tool_allowlist_auto_includes_tool_search() -> None:
    registry = ToolRegistry()
    registry.register(_DeferredTool())
    registry.register(ToolSearchTool(registry))
    spec = _spec(
        _PrefetchProvider(ToolCallRequest(id="c", name="slow_read", arguments={})),
        registry,
        tool_filter=lambda: ("mcp_server_search",),
    )

    allowed = spec.allowed_tool_names()
    assert allowed is not None
    assert "mcp_server_search" in allowed
    assert "tool_search" in allowed

    visible = {registry._schema_name(schema) for schema in spec.tool_definitions()}
    assert "tool_search" in visible
    assert "mcp_server_search" not in visible


def test_system_note_preserves_block_list_cache_hints() -> None:
    blocks = [
        {"type": "text", "text": "stable prompt", "cacheHint": "stable"},
        {"type": "text", "text": "dynamic tail", "cacheHint": "dynamic"},
    ]
    view = [{"role": "system", "content": blocks}, {"role": "user", "content": "hi"}]
    noted = AgentRunner._append_system_note(
        view, "<deferred-tools>names</deferred-tools>"
    )
    content = noted[0]["content"]
    assert isinstance(content, list)
    assert content[:2] == blocks
    assert "cacheHint" not in content[2]
    assert "deferred-tools" in content[2]["text"]


def test_memory_selector_keeps_only_real_filenames(tmp_path: Path) -> None:
    (tmp_path / "alpha.md").write_text("# Alpha\nUseful fact about builds", encoding="utf-8")
    (tmp_path / "beta.md").write_text("# Beta\nAnother fact", encoding="utf-8")
    headers = scan_memory_headers(tmp_path)
    assert {header.name for header in headers} == {"alpha.md", "beta.md"}

    async def side_query(system: str, user: str) -> str:
        assert "Available memories" in user
        return json.dumps(
            {"selected_memories": ["alpha.md", "made-up.md"]}
        )

    selected = asyncio.run(
        select_relevant_memories("build question", headers, side_query)
    )
    assert [header.name for header in selected] == ["alpha.md"]

    async def failing(system: str, user: str) -> str:
        raise RuntimeError("no side model")

    block = asyncio.run(
        build_memory_context("q", tmp_path, failing)
    )
    assert block is None


def test_memory_selector_failure_is_not_fatal() -> None:
    async def side_query(system: str, user: str) -> str:
        return "not json"

    headers = [
        MemoryHeader(name="a.md", path=Path("a.md"), description="d", mtime=0.0)
    ]
    selected = asyncio.run(
        select_relevant_memories("q", headers, side_query)
    )
    assert selected == []


def test_read_only_calls_batch_and_write_isolated() -> None:
    """A read-only run batches; a write splits the batch around itself."""
    provider = _PrefetchProvider(
        ToolCallRequest(id="c", name="slow_read", arguments={})
    )
    registry = ToolRegistry()
    registry.register(SlowReadTool())
    registry.register(SlowWriteTool())
    runner = AgentRunner(provider)
    spec = _spec(provider, registry)

    calls = [
        ToolCallRequest(id="1", name="slow_read", arguments={}),
        ToolCallRequest(id="2", name="slow_read", arguments={}),
        ToolCallRequest(id="3", name="slow_write", arguments={}),
        ToolCallRequest(id="4", name="slow_read", arguments={}),
        ToolCallRequest(id="5", name="slow_read", arguments={}),
    ]
    batches = runner._partition_tool_batches(spec, calls)

    assert [[call.id for call in batch] for batch in batches] == [
        ["1", "2"],
        ["3"],
        ["4", "5"],
    ]


@pytest.mark.asyncio
async def test_tool_calls_with_stop_finish_reason_still_execute() -> None:
    """The continue signal is the observed call, not the protocol's label."""
    registry = ToolRegistry()
    tool = SlowReadTool(delay=0)
    registry.register(tool)
    call = ToolCallRequest(id="c1", name="slow_read", arguments={})

    class Provider:
        def get_default_model(self) -> str:
            return "fake-model"

        async def chat_stream_with_retry(self, **kwargs: Any) -> LLMResponse:
            if not hasattr(self, "first"):
                self.first = True
                # Deliberately "stop": some providers do not set tool_calls.
                return LLMResponse(
                    content="", tool_calls=[call], finish_reason="stop"
                )
            return LLMResponse(content="done", finish_reason="stop")

        async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
            return await self.chat_stream_with_retry(**kwargs)

    provider = Provider()
    result = await AgentRunner(provider).run(
        _spec(provider, registry, streaming_tool_prefetch=False)
    )

    assert tool.starts == 1
    assert result.final_content == "done"


@pytest.mark.asyncio
async def test_sleep_tool_waits_and_cancels() -> None:
    tool = SleepTool()
    assert await tool.execute(duration_s=0.01) == "Slept 0.01s."

    task = asyncio.create_task(tool.execute(duration_s=10, reason="testing"))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
