"""A concurrent batch resolves every permission before it executes (P1-3)."""

from __future__ import annotations

import asyncio
from typing import Any

from core.agent_runtime.runner import (
    AgentRunner,
    AgentRunSpec,
    _BatchApprovalGate,
    _Refusal,
)
from core.agent_runtime.tools.base import Tool
from core.agent_runtime.tools.registry import ToolRegistry
from core.providers.base import ToolCallRequest


class _FakeTool(Tool):
    def __init__(self, name: str, executed: list[str]) -> None:
        self._name = name
        self._executed = executed

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "A test tool that records its execution for the barrier test."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs: Any) -> str:
        self._executed.append(self._name)
        return "ok"


def _call(name: str) -> ToolCallRequest:
    return ToolCallRequest(id=f"call-{name}", name=name, arguments={})


def _spec(executed: list[str]) -> AgentRunSpec:
    registry = ToolRegistry()
    registry.register(_FakeTool("allowed", executed))
    registry.register(_FakeTool("ask", executed))
    return AgentRunSpec(
        initial_messages=[],
        tools=registry,
        model="test",
        max_iterations=2,
        max_tool_result_chars=10_000,
        defer_tool_schemas=False,
    )


def test_gate_holds_allowed_call_until_the_batch_decides():
    async def scenario():
        executed: list[str] = []
        runner = AgentRunner(provider=object())
        release = asyncio.Event()

        async def fake_check(spec, tool_call, *, forced_ask=None):
            if tool_call.name == "ask":
                await release.wait()
                return _Refusal("denied by test")
            return None

        runner._check_permission = fake_check
        spec = _spec(executed)
        gate = _BatchApprovalGate(2)

        allowed = asyncio.create_task(
            runner._run_tool(spec, _call("allowed"), {}, approval_gate=gate.token())
        )
        asked = asyncio.create_task(
            runner._run_tool(spec, _call("ask"), {}, approval_gate=gate.token())
        )
        await asyncio.sleep(0.05)
        # The allowed sibling must not run while the other call is pending.
        assert executed == []

        release.set()
        allowed_result = await allowed
        asked_result = await asked

        assert executed == []
        assert allowed_result[1]["status"] == "cancelled"
        assert asked_result[1]["status"] == "denied"

    asyncio.run(scenario())


def test_gate_lets_every_call_run_when_all_are_allowed():
    async def scenario():
        executed: list[str] = []
        runner = AgentRunner(provider=object())

        async def fake_check(spec, tool_call, *, forced_ask=None):
            return None

        runner._check_permission = fake_check
        spec = _spec(executed)
        gate = _BatchApprovalGate(2)

        results = await asyncio.gather(
            runner._run_tool(spec, _call("allowed"), {}, approval_gate=gate.token()),
            runner._run_tool(spec, _call("ask"), {}, approval_gate=gate.token()),
        )

        assert sorted(executed) == ["allowed", "ask"]
        assert all(result[1]["status"] != "cancelled" for result in results)

    asyncio.run(scenario())
