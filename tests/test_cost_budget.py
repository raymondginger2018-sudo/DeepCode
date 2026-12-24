"""Hard USD spend fuse (Claude Agent SDK ``max_budget_usd`` borrowings)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agent_runtime.cost_budget import (  # noqa: E402
    BUDGET_USD_ENV,
    STOP_REASON_BUDGET_USD,
    CostBudget,
    resolve_max_budget_usd,
)
from core.agent_runtime.runner import AgentRunner, AgentRunSpec  # noqa: E402
from core.agent_runtime.tools.base import Tool, tool_parameters  # noqa: E402
from core.agent_runtime.tools.registry import ToolRegistry  # noqa: E402
from core.events import AgentSession, TaskComplete, UserInput  # noqa: E402
from core.providers.base import LLMResponse, ToolCallRequest  # noqa: E402
from core.providers.catalog import ModelInfo  # noqa: E402


def _priced(_model: str | None) -> ModelInfo:
    return ModelInfo(
        id="budget-test",
        context_window=128_000,
        max_output_tokens=8_192,
        input_cost_per_1m=1000.0,
        output_cost_per_1m=1000.0,
        source="test",
    )


@tool_parameters({"type": "object", "properties": {"text": {"type": "string"}}})
class EchoTool(Tool):
    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "Echo text."

    async def execute(self, **kwargs: Any) -> Any:
        return f"echo: {kwargs.get('text', '')}"


class UsageProvider:
    """Returns one tool-call response carrying usage worth $1.00."""

    def __init__(self) -> None:
        self.calls = 0

    def get_default_model(self) -> str:
        return "budget-test"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        return LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(id="c1", name="echo", arguments={"text": "x"})
            ],
            finish_reason="tool_calls",
            usage={"prompt_tokens": 1000, "completion_tokens": 0},
        )


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(EchoTool())
    return registry


def _spec(provider: UsageProvider, **overrides: Any) -> AgentRunSpec:
    defaults: dict[str, Any] = {
        "initial_messages": [
            {"role": "system", "content": "You are a test agent."},
            {"role": "user", "content": "go"},
        ],
        "tools": _registry(),
        "model": provider.get_default_model(),
        "max_iterations": 20,
        "max_tool_result_chars": 10_000,
    }
    defaults.update(overrides)
    return AgentRunSpec(**defaults)


def test_cost_budget_prices_usage_and_counts_unpriced_calls() -> None:
    budget = CostBudget(0.5, pricing=_priced)

    delta = budget.charge("budget-test", {"prompt_tokens": 250, "completion_tokens": 50})

    assert delta == pytest.approx(0.3)
    assert budget.exceeded is False
    assert budget.spent_usd == pytest.approx(0.3)
    assert budget.remaining_usd == pytest.approx(0.2)
    assert budget.calls == 1
    assert budget.unpriced_calls == 0

    unpriced = CostBudget(1.0, pricing=lambda _m: ModelInfo("x", 1024, 1024))
    assert unpriced.charge("unknown", {"prompt_tokens": 100, "completion_tokens": 10}) == 0.0
    assert unpriced.unpriced_calls == 1
    assert unpriced.exceeded is False


def test_resolve_max_budget_usd_env_overrides_config(monkeypatch) -> None:
    monkeypatch.delenv(BUDGET_USD_ENV, raising=False)
    assert resolve_max_budget_usd(2.5) == 2.5
    assert resolve_max_budget_usd(None) is None
    assert resolve_max_budget_usd(0) is None
    assert resolve_max_budget_usd(-1) is None

    monkeypatch.setenv(BUDGET_USD_ENV, "0.25")
    assert resolve_max_budget_usd(2.5) == 0.25

    monkeypatch.setenv(BUDGET_USD_ENV, "not-a-number")
    assert resolve_max_budget_usd(2.5) == 2.5


@pytest.mark.asyncio
async def test_runner_stops_after_response_crossing_max_budget_usd() -> None:
    provider = UsageProvider()
    budget = CostBudget(0.5, pricing=_priced)

    result = await AgentRunner(provider).run(_spec(provider, cost_budget=budget))

    # One API call happened (the cap is checked after it), its tool call was
    # not executed, and no second request was issued.
    assert provider.calls == 1
    assert result.stop_reason == STOP_REASON_BUDGET_USD
    assert result.tools_used == []
    assert "max_budget_usd" in (result.final_content or "")
    assert budget.exceeded is True
    assert budget.spent_usd == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_spent_cost_budget_stops_the_next_run_before_any_request() -> None:
    provider = UsageProvider()
    budget = CostBudget(0.5, pricing=_priced)
    budget.charge("budget-test", {"prompt_tokens": 600, "completion_tokens": 0})

    result = await AgentRunner(provider).run(_spec(provider, cost_budget=budget))

    assert provider.calls == 0
    assert result.stop_reason == STOP_REASON_BUDGET_USD
    assert "max_budget_usd" in (result.final_content or "")


@pytest.mark.asyncio
async def test_agent_session_shares_one_budget_across_turns() -> None:
    provider = UsageProvider()
    budget = CostBudget(0.5, pricing=_priced)
    session = AgentSession(
        provider,
        _registry(),
        model="budget-test",
        cost_budget=budget,
    )

    await session.submit(UserInput(text="first"))
    first = [e.msg for e in session.drain_events() if isinstance(e.msg, TaskComplete)]
    assert first[-1].stop_reason == STOP_REASON_BUDGET_USD
    assert provider.calls == 1

    await session.submit(UserInput(text="second"))
    second = [e.msg for e in session.drain_events() if isinstance(e.msg, TaskComplete)]
    assert second[-1].stop_reason == STOP_REASON_BUDGET_USD
    # The accumulated spend ended the second turn before another request.
    assert provider.calls == 1
