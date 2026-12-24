"""Record once, replay deterministically (P2)."""

from __future__ import annotations

import asyncio
from typing import Any

from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.tools.base import Tool, tool_parameters
from core.agent_runtime.tools.registry import ToolRegistry
from core.providers.base import LLMResponse, ToolCallRequest
from tests.e2e.replay_model import RecordingProvider, ReplayProvider


@tool_parameters(
    {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    }
)
class EchoTool(Tool):
    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "Echo the given text back."

    async def execute(self, **kwargs: Any) -> Any:
        return f"echo: {kwargs.get('text', '')}"


class _Scripted:
    def __init__(self) -> None:
        self.calls = 0

    def get_default_model(self) -> str:
        return "scripted-model"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallRequest(
                        id="call-1", name="echo", arguments={"text": "hello"}
                    )
                ],
                finish_reason="tool_calls",
                usage={"prompt_tokens": 7, "completion_tokens": 2},
            )
        return LLMResponse(
            content="done",
            finish_reason="stop",
            usage={"prompt_tokens": 9, "completion_tokens": 1},
        )


def _run(provider, tmp_path) -> str:
    registry = ToolRegistry()
    registry.register(EchoTool())
    spec = AgentRunSpec(
        initial_messages=[
            {"role": "system", "content": "You are a test agent."},
            {"role": "user", "content": "do not record this prompt"},
        ],
        tools=registry,
        model=provider.get_default_model(),
        max_iterations=4,
        max_tool_result_chars=10_000,
        workspace=tmp_path,
    )
    return asyncio.run(AgentRunner(provider).run(spec)).final_content or ""


def test_record_then_replay_twice_without_network(tmp_path):
    recording = tmp_path / "responses.jsonl"
    recorded_provider = RecordingProvider(_Scripted(), recording)

    assert _run(recorded_provider, tmp_path) == "done"
    lines = recording.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert "do not record this prompt" not in recording.read_text(encoding="utf-8")

    for _ in range(2):
        replay = ReplayProvider(recording)
        assert _run(replay, tmp_path) == "done"
        assert replay.remaining == 0
