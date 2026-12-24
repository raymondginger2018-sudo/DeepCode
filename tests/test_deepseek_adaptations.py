"""DeepSeek-specific request hygiene: stale reasoning, prefix-churn telemetry."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agent_runtime.helpers import strip_stale_reasoning_content
from core.agent_runtime.runner import AgentRunSpec, AgentRunner
from core.agent_runtime.tools.registry import ToolRegistry


class _DummyProvider:
    def __init__(self, spec=None) -> None:
        self._spec = spec


def _spec(**overrides):
    return AgentRunSpec(
        initial_messages=[],
        tools=ToolRegistry(),
        model="deepseek-flash",
        max_iterations=1,
        max_tool_result_chars=10_000,
        **overrides,
    )


def test_stale_reasoning_is_cleared_before_the_active_turn():
    messages = [
        {"role": "user", "content": "first"},
        {
            "role": "assistant",
            "content": "old answer",
            "reasoning_content": "old private chain of thought",
        },
        {"role": "user", "content": "second"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read", "arguments": "{}"},
                }
            ],
            "reasoning_content": "active tool-loop chain of thought",
        },
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "name": "read",
            "content": "ok",
        },
    ]

    view = strip_stale_reasoning_content(messages)

    assert view[1]["reasoning_content"] == ""
    assert view[3]["reasoning_content"] == "active tool-loop chain of thought"
    # The stored history keeps the field; only the provider-visible copy changes.
    assert messages[1]["reasoning_content"] == "old private chain of thought"


def test_request_view_hides_stale_reasoning_without_mutating_history():
    messages = [
        {"role": "user", "content": "first"},
        {
            "role": "assistant",
            "content": "old answer",
            "reasoning_content": "old chain of thought",
        },
        {"role": "user", "content": "second"},
        {
            "role": "assistant",
            "content": "new answer",
            "reasoning_content": "new chain of thought",
        },
    ]

    runner = AgentRunner(_DummyProvider())
    view = runner._request_view(_spec(), messages)

    assert view[1]["reasoning_content"] == ""
    assert view[3]["reasoning_content"] == "new chain of thought"
    assert messages[1]["reasoning_content"] == "old chain of thought"


def test_prompt_estimate_ignores_stale_reasoning():
    runner = AgentRunner(_DummyProvider())
    with_reasoning = [
        {"role": "user", "content": "first"},
        {
            "role": "assistant",
            "content": "answer",
            "reasoning_content": "x" * 40_000,
        },
        {"role": "user", "content": "second"},
    ]
    without_reasoning = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "second"},
    ]

    spec = _spec()
    assert runner._estimate_prompt(spec, with_reasoning) == runner._estimate_prompt(
        spec, without_reasoning
    )


def test_prefix_churn_tracker_records_append_and_head_divergence():
    runner = AgentRunner(_DummyProvider())
    spec = _spec(session_key="session-a")
    base = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "hello"},
    ]

    runner._observe_prefix_churn(spec, base, [])
    assert runner._last_prefix_churn is None

    runner._observe_prefix_churn(
        spec, [*base, {"role": "assistant", "content": "hi"}], []
    )
    assert runner._last_prefix_churn["append_only"] is True

    runner._observe_prefix_churn(
        spec,
        [
            {"role": "system", "content": "system prompt changed"},
            *base[1:],
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "next"},
        ],
        [],
    )
    assert runner._last_prefix_churn["head_diverged"] is True
    assert runner._last_prefix_churn["diverged_role"] == "system"


def test_deepseek_uses_cache_read_rate_card_without_write_surcharge():
    runner = AgentRunner(_DummyProvider(spec=SimpleNamespace(name="deepseek")))
    card = runner._prefix_rate_card()
    assert card.cache_write_multiplier == 1.0
    assert card.cache_read_multiplier == 0.1
    assert card.miss_multiplier == 1.0
