"""CompletionRequirement: parsing, definition frontmatter, runner enforcement."""

from __future__ import annotations

from typing import Any

import pytest

from core.agent_runtime.completion_requirement import (
    CompletionRecovery,
    CompletionRequirement,
    parse_completion_requirement,
)
from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.tools.base import Tool, tool_parameters
from core.agent_runtime.tools.registry import ToolRegistry
from core.providers.base import LLMResponse, ToolCallRequest


def test_parse_camel_and_snake_case_and_defaults():
    parsed = parse_completion_requirement(
        {
            "tool": "complete_task",
            "reminder": "Call complete_task first.",
            "recovery": {
                "maxRetries": 2,
                "baseDelayMs": 100,
                "maxDelayMs": 250,
            },
        }
    )
    assert parsed is not None
    assert parsed.tool == "complete_task"
    assert parsed.recovery.max_retries == 2
    assert parsed.recovery.delay_seconds(0) == 0.1
    assert parsed.recovery.delay_seconds(1) == 0.2
    assert parsed.recovery.delay_seconds(5) == 0.25  # capped

    snake = parse_completion_requirement(
        {"tool": "done", "recovery": {"max_retries": 0}}
    )
    assert snake is not None and snake.recovery.max_retries == 0
    assert parse_completion_requirement(None) is None
    assert parse_completion_requirement({}) is None


@pytest.mark.parametrize(
    "raw",
    [
        {"reminder": "missing tool"},
        {"tool": ""},
        {"tool": "x", "reminder": 5},
        {"tool": "x", "recovery": {"maxRetries": -1}},
        {"tool": "x", "recovery": {"baseDelayMs": "soon"}},
        "not a mapping",
    ],
)
def test_parse_rejects_malformed_requirements(raw):
    with pytest.raises((ValueError, TypeError)):
        parse_completion_requirement(raw)


def test_agent_definition_reads_completion_requirement(tmp_path):
    from core.harness.agents.definitions import load_definitions

    agents_dir = tmp_path / ".deepcode" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "worker.md").write_text(
        "---\n"
        "name: worker\n"
        "description: Worker that must signal completion\n"
        "completionRequirement:\n"
        "  tool: complete_task\n"
        "  reminder: You forgot complete_task.\n"
        "  recovery:\n"
        "    maxRetries: 1\n"
        "    baseDelayMs: 0\n"
        "---\n"
        "You are a worker.\n",
        encoding="utf-8",
    )
    roster = load_definitions(tmp_path, project_trusted=True)
    definition = roster["worker"]
    assert definition.broken is None
    assert definition.completion_requirement is not None
    assert definition.completion_requirement.tool == "complete_task"
    assert definition.completion_requirement.recovery.max_retries == 1

    (agents_dir / "broken.md").write_text(
        "---\nname: broken\ndescription: Bad\ncompletionRequirement: {}\n---\nbody\n",
        encoding="utf-8",
    )
    broken = load_definitions(tmp_path, project_trusted=True)["broken"]
    assert broken.broken is None  # empty mapping is tolerated as "no requirement"

    (agents_dir / "bad.md").write_text(
        "---\nname: bad\ndescription: Bad\ncompletionRequirement:\n  reminder: no tool\n---\n",
        encoding="utf-8",
    )
    bad = load_definitions(tmp_path, project_trusted=True)["bad"]
    assert bad.broken and "completionRequirement" in bad.broken


@tool_parameters(
    {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": []}
)
class _CompleteTaskTool(Tool):
    @property
    def name(self) -> str:
        return "complete_task"

    @property
    def description(self) -> str:
        return "Signal that the assigned task is complete."

    async def execute(self, **kwargs: Any) -> Any:
        return "task marked complete"


class _ScriptedProvider:
    def __init__(self, responses: list[LLMResponse]):
        self.responses = list(responses)
        self.calls = 0
        self.requests: list[dict[str, Any]] = []

    def get_default_model(self) -> str:
        return "fake-model"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.requests.append(kwargs)
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return self.responses[index]


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(_CompleteTaskTool())
    return registry


def _spec(provider, requirement, **overrides) -> AgentRunSpec:
    defaults: dict[str, Any] = {
        "initial_messages": [
            {"role": "system", "content": "You are a test agent."},
            {"role": "user", "content": "do the work"},
        ],
        "tools": _registry(),
        "model": provider.get_default_model(),
        "max_iterations": 10,
        "max_tool_result_chars": 10_000,
        "completion_requirement": requirement,
    }
    defaults.update(overrides)
    return AgentRunSpec(**defaults)


@pytest.mark.asyncio
async def test_runner_reminds_until_required_tool_is_called():
    requirement = CompletionRequirement(
        tool="complete_task",
        reminder="Call complete_task before ending the turn.",
        recovery=CompletionRecovery(max_retries=2, base_delay_ms=0, max_delay_ms=0),
    )
    provider = _ScriptedProvider(
        [
            LLMResponse(content="all done", finish_reason="stop"),
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="complete_task", arguments={})
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="finished", finish_reason="stop"),
        ]
    )
    result = await AgentRunner(provider).run(_spec(provider, requirement))
    assert result.final_content == "finished"
    assert result.tools_used == ["complete_task"]
    assert provider.calls == 3
    reminder_messages = [
        m
        for m in result.messages
        if m.get("role") == "user"
        and "Call complete_task before ending the turn." in str(m.get("content"))
    ]
    assert len(reminder_messages) == 1


@pytest.mark.asyncio
async def test_runner_stops_reminding_after_max_retries():
    requirement = CompletionRequirement(
        tool="complete_task",
        reminder="Please call complete_task.",
        recovery=CompletionRecovery(max_retries=2, base_delay_ms=0, max_delay_ms=0),
    )
    provider = _ScriptedProvider([LLMResponse(content="done", finish_reason="stop")])
    result = await AgentRunner(provider).run(_spec(provider, requirement))
    # Initial call + 2 reminders; the turn still ends with the model's text.
    assert provider.calls == 3
    assert result.final_content == "done"


@pytest.mark.asyncio
async def test_no_requirement_leaves_runner_unchanged():
    provider = _ScriptedProvider([LLMResponse(content="done", finish_reason="stop")])
    result = await AgentRunner(provider).run(_spec(provider, None))
    assert provider.calls == 1
    assert result.final_content == "done"
