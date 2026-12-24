"""A tool call with unparseable arguments follows Claude Code's rule.

The call is never executed (so ``{}`` cannot masquerade as the model's
arguments), the model is asked once to re-emit a valid call, and a second
failure ends the run with the "retry also failed" message.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.runtime import (
    MALFORMED_TOOL_CALL_FAILURE_MESSAGE,
    MALFORMED_TOOL_CALL_RETRY_PROMPT,
)
from core.agent_runtime.tools.base import Tool, tool_parameters
from core.agent_runtime.tools.registry import ToolRegistry
from core.providers.base import LLMResponse, ToolCallRequest


@tool_parameters(
    {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    }
)
class _ProbeTool(Tool):
    def __init__(self) -> None:
        self.executions = 0

    @property
    def name(self) -> str:
        return "probe"

    @property
    def description(self) -> str:
        return "Probe for something."

    async def execute(self, **kwargs: Any) -> Any:
        self.executions += 1
        return "probe ran"


def _malformed_call(call_id: str) -> ToolCallRequest:
    return ToolCallRequest(
        id=call_id,
        name="probe",
        arguments={},
        arguments_error="arguments are not valid JSON",
    )


class _MalformedThenGoodProvider:
    def __init__(self) -> None:
        self.calls = 0
        self.seen_messages: list[list[dict[str, Any]]] = []

    def get_default_model(self) -> str:
        return "fake-model"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        self.seen_messages.append(list(kwargs.get("messages") or []))
        if self.calls == 1:
            return LLMResponse(
                content="writing the file",
                tool_calls=[_malformed_call("call-1")],
                finish_reason="tool_calls",
            )
        return LLMResponse(content="done", finish_reason="stop")


class _AlwaysMalformedProvider:
    def __init__(self) -> None:
        self.calls = 0

    def get_default_model(self) -> str:
        return "fake-model"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        return LLMResponse(
            content="",
            tool_calls=[_malformed_call(f"call-{self.calls}")],
            finish_reason="tool_calls",
        )


def _run(provider: Any, tool: _ProbeTool, notes: list[tuple[str, str]]):
    registry = ToolRegistry()
    registry.register(tool)
    spec = AgentRunSpec(
        initial_messages=[{"role": "user", "content": "write it"}],
        tools=registry,
        model="fake-model",
        max_iterations=10,
        max_tool_result_chars=10_000,
        context_note_sink=lambda content, source: notes.append((source, content)),
    )
    return asyncio.run(AgentRunner(provider).run(spec))


def test_malformed_call_is_not_executed_and_retry_succeeds() -> None:
    provider = _MalformedThenGoodProvider()
    tool = _ProbeTool()
    notes: list[tuple[str, str]] = []

    result = _run(provider, tool, notes)

    assert tool.executions == 0
    assert provider.calls == 2
    assert result.error is None
    assert result.final_content == "done"
    assert notes == [("malformed_tool_call", MALFORMED_TOOL_CALL_RETRY_PROMPT)]
    # The malformed assistant message (and its bogus call) never entered the
    # history the model sees on the retry.
    second = provider.seen_messages[-1]
    assert all(
        "tool_calls" not in message for message in second if isinstance(message, dict)
    )
    assert any(
        message.get("role") == "user"
        and message.get("content") == MALFORMED_TOOL_CALL_RETRY_PROMPT
        for message in second
        if isinstance(message, dict)
    )


def test_retry_also_malformed_ends_the_run_with_the_failure_message() -> None:
    provider = _AlwaysMalformedProvider()
    tool = _ProbeTool()
    notes: list[tuple[str, str]] = []

    result = _run(provider, tool, notes)

    assert tool.executions == 0
    assert provider.calls == 2  # initial reply + the single retry
    assert result.final_content == MALFORMED_TOOL_CALL_FAILURE_MESSAGE
    assert result.stop_reason == "malformed_tool_call"
    assert result.error == MALFORMED_TOOL_CALL_FAILURE_MESSAGE
    assert [source for source, _ in notes] == ["malformed_tool_call"]
