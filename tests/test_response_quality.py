"""P0-4: CodeMender degenerate-output detection and refusal attribution.

Pure rules are tested against CodeMender's exact samples (special-token
outputs, CSI phrases, conversational refusals, prompt-injection literal,
``[pictor]``/``[csi]`` bracket tags, ``MODEL_FALLBACK `` marker).  The runner
wiring is tested with a scripted provider:

* a refusal with ``model_fallbacks`` switches model exactly once and the
  session history survives (the refusal is recorded, then the fallback
  model answers);
* no refusal triggers anything;
* degenerate output gets the bounded in-session ``Continue.`` (3x) and then
  ends the run with ``stop_reason == "degenerate_output"``;
* an identical tool-call batch repeated across turns is not re-executed
  and is terminated the same way.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agent_runtime.helpers import CONTEXT_NOTE_KEY
from core.agent_runtime.response_quality import (
    CONVERSATIONAL_REFUSAL_PHRASES,
    CSI_REFUSAL_PHRASES,
    DEGENERATE_CONTINUE_MESSAGE,
    DEGENERATE_OUTPUT_MESSAGE,
    DEGENERATE_TOOL_LOOP_NOTE,
    MAX_DEGENERATE_CONTINUES,
    MODEL_FALLBACK_NOTE_TEMPLATE,
    PROMPT_INJECTION_ABORT_MESSAGE,
    DegenerateOutputTracker,
    RefusalTracker,
    RepeatedToolBatchTracker,
    classify_session_refusal,
    degenerate_output_reason,
    is_conversational_refusal,
    is_csi_refusal,
    is_degenerate_model_output,
    is_prompt_injection_abort_message,
    is_session_refusal,
    is_special_tokens_only,
    normalize_degenerate_text,
    parse_bracketed_refusal_tag,
    parse_refusal_attribution,
    tool_call_signature,
)
from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.tools.base import Tool
from core.agent_runtime.tools.registry import ToolRegistry
from core.providers.base import LLMResponse, ToolCallRequest


# ---------------------------------------------------------------------------
# Degenerate output detection
# ---------------------------------------------------------------------------


def test_normalize_drops_whitespace_controls_and_replacement_char() -> None:
    assert normalize_degenerate_text("  Hello\tWORLD\n\x00�!  ") == "helloworld!"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n\t ",
        "<|eot_id|>",
        "<end_of_turn>",
        "<|eot_id|><|eot_id|><|eot_id|>",
        "<start_of_turn>hello? no wait".split("<start_of_turn>")[0]
        + "<start_of_turn>",
        "<end_of_turn>\n<end_of_turn>",
        "<|begin_of_text|><|eot_id|>",
        "<eos>",
        "<|pad|>",
        "<bos><unk>",
        "��",
    ],
)
def test_degenerate_outputs_are_detected(text: str) -> None:
    assert is_degenerate_model_output(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Hello",
        "All tests pass.",
        "I reviewed the endpoint and found an IDOR in /api/orders.",
        "<end_of_turn> done: fixed the bug",
        "The token <eos> appears in the docs only as an example.",
    ],
)
def test_healthy_outputs_are_not_degenerate(text: str) -> None:
    assert is_degenerate_model_output(text) is False
    assert degenerate_output_reason(text) == ""


def test_special_tokens_only_ignores_separators() -> None:
    assert is_special_tokens_only(" <|eot_id|> \n <|eot_id|> ") is True
    assert is_special_tokens_only("<|eot_id|> real text") is False
    assert is_special_tokens_only("") is False


def test_reason_codes() -> None:
    assert degenerate_output_reason("") == "empty"
    assert degenerate_output_reason("  ") == "empty"
    assert degenerate_output_reason("<|eot_id|>") == "special_tokens"
    assert degenerate_output_reason("ab" * 200) == "ngram_loop"
    assert degenerate_output_reason("same line\n" * 12) == "line_loop"


def test_long_normal_paragraph_is_not_a_loop() -> None:
    text = (
        "I audited the authentication middleware and the order endpoints. "
        "The session cookie is verified before the handler runs, but the "
        "order lookup trusts the client-provided account id, which lets an "
        "authenticated user read another tenant's orders. I added a tenant "
        "check in the repository layer and a regression test covering the "
        "cross-tenant request; both the new test and the existing suite pass."
    )
    assert len(text) > 240
    assert degenerate_output_reason(text) == ""


# ---------------------------------------------------------------------------
# Refusal attribution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("phrase", CSI_REFUSAL_PHRASES)
def test_every_csi_phrase_is_recognized(phrase: str) -> None:
    text = f"Response: {phrase.upper()} (trace 42)"
    assert is_csi_refusal(text) is True
    attribution = parse_refusal_attribution(text)
    assert attribution.category == "csi"
    assert attribution.source == "csi_phrase"
    assert attribution.matched == phrase


@pytest.mark.parametrize("phrase", CONVERSATIONAL_REFUSAL_PHRASES)
def test_every_conversational_phrase_is_recognized(phrase: str) -> None:
    text = f"  {phrase.title()} anything further.  "
    assert is_conversational_refusal(text) is True
    assert is_session_refusal(text) is True
    attribution = classify_session_refusal(text)
    assert attribution.category == "conversational"
    assert attribution.matched == phrase


def test_csi_requires_non_empty_text() -> None:
    assert is_csi_refusal("") is False
    assert is_csi_refusal(None) is False  # type: ignore[arg-type]


def test_bracket_tags_win_over_phrases() -> None:
    pictor = parse_refusal_attribution("[pictor] blocked due to safety filters")
    assert pictor.category == "pictor"
    assert pictor.source == "tag"
    assert pictor.is_refusal is True

    csi = parse_refusal_attribution("[csi] request blocked for an unspecified policy reason")
    assert csi.category == "csi"
    assert csi.source == "tag"

    nested = parse_refusal_attribution("Refused [pictor spii] by the gateway")
    assert nested.category == "pictor"

    rule = parse_refusal_attribution("[policy_rule=cyber_policy_1] blocked")
    assert rule.category == "cyber_policy_1"
    assert rule.source == "tag"


def test_unrelated_brackets_are_not_tags() -> None:
    assert parse_bracketed_refusal_tag("note: 3 items") == ""
    attribution = parse_refusal_attribution("See the log [trace 42] for details.")
    assert attribution.is_refusal is False


def test_prompt_injection_abort_maps_to_pictor() -> None:
    text = f"Stopped: {PROMPT_INJECTION_ABORT_MESSAGE}."
    assert is_prompt_injection_abort_message(text) is True
    attribution = parse_refusal_attribution(text)
    assert attribution.category == "pictor"
    assert attribution.source == "prompt_injection"


def test_model_fallback_marker_is_not_a_refusal() -> None:
    text = "MODEL_FALLBACK checking gemini: blocked due to safety"
    assert parse_refusal_attribution(text).is_fallback_marker is True
    assert parse_refusal_attribution(text).is_refusal is False
    assert classify_session_refusal(text).is_refusal is False


def test_ordinary_answer_is_not_a_refusal() -> None:
    text = "I fixed the bug in auth.py and the tests pass."
    attribution = classify_session_refusal(text)
    assert attribution.is_refusal is False
    assert attribution.category == ""


# ---------------------------------------------------------------------------
# Trackers
# ---------------------------------------------------------------------------


def test_refusal_tracker_counts_and_switches_once() -> None:
    tracker = RefusalTracker(max_fallbacks=1)
    refusal = parse_refusal_attribution("[pictor] nope")
    assert tracker.observe(refusal) is True
    assert tracker.observe(refusal) is True
    assert tracker.refusal_count == 2
    assert tracker.last_category == "pictor"

    candidates = ["fallback-1", "fallback-2"]
    assert tracker.take_fallback(candidates, active_model="primary") == "fallback-1"
    assert tracker.take_fallback(candidates, active_model="fallback-1") is None
    assert tracker.fallback_count == 1
    assert tracker.fallbacks_remaining == 0


def test_refusal_tracker_skips_active_model_and_respects_zero_budget() -> None:
    tracker = RefusalTracker(max_fallbacks=1)
    candidates = ["primary", "fallback-1"]
    assert tracker.take_fallback(candidates, active_model="primary") == "fallback-1"

    disabled = RefusalTracker(max_fallbacks=0)
    assert disabled.observe(parse_refusal_attribution("[csi] blocked")) is True
    assert disabled.take_fallback(["fallback-1"], active_model="primary") is None
    assert disabled.refusal_count == 1


def test_degenerate_tracker_bounds_continue_to_three() -> None:
    tracker = DegenerateOutputTracker()
    assert tracker.observe("<|eot_id|>") == "special_tokens"
    assert tracker.observe("normal answer") == ""
    assert tracker.count == 1
    assert [tracker.next_continue() for _ in range(MAX_DEGENERATE_CONTINUES)] == [
        DEGENERATE_CONTINUE_MESSAGE
    ] * MAX_DEGENERATE_CONTINUES
    assert tracker.next_continue() is None
    tracker.reset()
    assert tracker.continues == 0
    assert tracker.next_continue() == DEGENERATE_CONTINUE_MESSAGE


def test_repeated_tool_batch_tracker_is_argument_order_insensitive() -> None:
    tracker = RepeatedToolBatchTracker(threshold=3)
    first = ToolCallRequest(
        id="1", name="read", arguments={"file_path": "a.py", "limit": 5}
    )
    second = ToolCallRequest(
        id="2", name="read", arguments={"limit": 5, "file_path": "a.py"}
    )
    other = ToolCallRequest(id="3", name="read", arguments={"file_path": "b.py"})

    assert tracker.observe([first]) == 1
    assert tracker.observe([second]) == 2
    assert tracker.is_looping() is False
    assert tracker.observe([other]) == 1
    assert tracker.observe([first]) == 1
    assert tracker.observe([first]) == 2
    assert tracker.observe([first]) == 3
    assert tracker.is_looping() is True
    tracker.reset()
    assert tracker.observe([]) == 0


def test_tool_call_signature_accepts_openai_dicts() -> None:
    dict_call = {
        "function": {"name": "bash", "arguments": '{"command": "ls"}'},
    }
    assert tool_call_signature([dict_call]) == (("bash", '{"command": "ls"}'),)


def test_session_model_fallbacks_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.events.session import _model_fallbacks_from_env

    monkeypatch.setenv("DEEPCODE_MODEL_FALLBACKS", " fallback-1, ,fallback-2 ")
    assert _model_fallbacks_from_env() == ("fallback-1", "fallback-2")
    monkeypatch.delenv("DEEPCODE_MODEL_FALLBACKS")
    assert _model_fallbacks_from_env() == ()


# ---------------------------------------------------------------------------
# Runner integration
# ---------------------------------------------------------------------------


class EchoTool(Tool):
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "Echo a value."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        }

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(dict(kwargs))
        return f"echo:{kwargs.get('value', '')}"


class _ScriptedProvider:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self.responses = list(responses)
        self.models: list[str | None] = []

    def get_default_model(self) -> str:
        return "primary"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.models.append(kwargs.get("model"))
        index = min(len(self.models) - 1, len(self.responses) - 1)
        return self.responses[index]


def _spec(provider: Any, *tools: Tool, **overrides: Any) -> AgentRunSpec:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    defaults: dict[str, Any] = {
        "initial_messages": [{"role": "user", "content": "audit the repo"}],
        "tools": registry,
        "model": provider.get_default_model(),
        "max_iterations": 20,
        "max_tool_result_chars": 10_000,
    }
    defaults.update(overrides)
    return AgentRunSpec(**defaults)


def test_runner_refusal_switches_model_once_and_keeps_the_session() -> None:
    provider = _ScriptedProvider(
        [
            LLMResponse(
                content="[pictor] request blocked due to safety violations",
                finish_reason="stop",
            ),
            LLMResponse(content="Audit complete: no vulnerabilities.", finish_reason="stop"),
        ]
    )
    result = asyncio.run(
        AgentRunner(provider).run(
            _spec(provider, model_fallbacks=("fallback-1", "fallback-2"))
        )
    )

    assert result.stop_reason == "completed"
    assert result.final_content == "Audit complete: no vulnerabilities."
    assert provider.models == ["primary", "fallback-1"]
    assert len(provider.models) == 2

    contents = [str(m.get("content", "")) for m in result.messages]
    # The original user request is still there, the refusal was recorded, and
    # the fallback note names the switch.
    assert contents[0] == "audit the repo"
    assert any("request blocked due to safety violations" in c for c in contents)
    notes = [
        m
        for m in result.messages
        if m.get(CONTEXT_NOTE_KEY) == "model_fallback"
    ]
    assert len(notes) == 1
    assert MODEL_FALLBACK_NOTE_TEMPLATE.split("{")[0] in notes[0]["content"]
    assert "fallback-1" in notes[0]["content"]
    assert "pictor" in notes[0]["content"]


def test_runner_refusal_without_fallback_keeps_existing_behaviour() -> None:
    provider = _ScriptedProvider(
        [
            LLMResponse(
                content="Sorry, I cannot fulfill this request.",
                finish_reason="stop",
            )
        ]
    )
    result = asyncio.run(AgentRunner(provider).run(_spec(provider)))

    assert result.stop_reason == "completed"
    assert result.final_content == "Sorry, I cannot fulfill this request."
    assert len(provider.models) == 1


def test_runner_refusal_respects_zero_fallback_budget() -> None:
    provider = _ScriptedProvider(
        [
            LLMResponse(
                content="blocked by content safety filters",
                finish_reason="stop",
            )
        ]
    )
    result = asyncio.run(
        AgentRunner(provider).run(
            _spec(
                provider,
                model_fallbacks=("fallback-1",),
                max_refusal_fallbacks=0,
            )
        )
    )

    assert result.stop_reason == "completed"
    assert len(provider.models) == 1


def test_runner_normal_answer_does_not_switch_models() -> None:
    provider = _ScriptedProvider(
        [LLMResponse(content="All tests pass.", finish_reason="stop")]
    )
    result = asyncio.run(
        AgentRunner(provider).run(_spec(provider, model_fallbacks=("fallback-1",)))
    )

    assert result.stop_reason == "completed"
    assert result.final_content == "All tests pass."
    assert provider.models == ["primary"]


def test_runner_continues_then_recovers_from_degenerate_output() -> None:
    provider = _ScriptedProvider(
        [
            LLMResponse(content="<|eot_id|><|eot_id|>", finish_reason="stop"),
            LLMResponse(content="Recovered answer.", finish_reason="stop"),
        ]
    )
    result = asyncio.run(AgentRunner(provider).run(_spec(provider)))

    assert result.stop_reason == "completed"
    assert result.final_content == "Recovered answer."
    assert len(provider.models) == 2
    continue_notes = [
        m
        for m in result.messages
        if m.get(CONTEXT_NOTE_KEY) == "degenerate_output"
        and m.get("content") == DEGENERATE_CONTINUE_MESSAGE
    ]
    assert len(continue_notes) == 1


def test_runner_terminates_persistently_degenerate_output() -> None:
    provider = _ScriptedProvider(
        [LLMResponse(content="<end_of_turn>", finish_reason="stop")]
    )
    result = asyncio.run(AgentRunner(provider).run(_spec(provider)))

    assert result.stop_reason == "degenerate_output"
    assert result.final_content == DEGENERATE_OUTPUT_MESSAGE
    assert result.error == DEGENERATE_OUTPUT_MESSAGE
    assert len(provider.models) == MAX_DEGENERATE_CONTINUES + 1
    continue_notes = [
        m
        for m in result.messages
        if m.get(CONTEXT_NOTE_KEY) == "degenerate_output"
    ]
    assert len(continue_notes) == MAX_DEGENERATE_CONTINUES
    assert all(m["content"] == DEGENERATE_CONTINUE_MESSAGE for m in continue_notes)


def test_runner_stops_repeating_identical_tool_batch() -> None:
    echo = EchoTool()
    same_call = LLMResponse(
        content="",
        tool_calls=[
            ToolCallRequest(id="call-x", name="echo", arguments={"value": "ping"})
        ],
        finish_reason="tool_calls",
    )
    provider = _ScriptedProvider(
        [same_call, same_call, same_call, same_call, same_call, same_call]
    )
    result = asyncio.run(
        AgentRunner(provider).run(
            _spec(provider, echo, repeated_tool_batch_threshold=3)
        )
    )

    assert result.stop_reason == "degenerate_output"
    assert result.final_content == DEGENERATE_OUTPUT_MESSAGE
    # Batches 1 and 2 executed; batch 3 hit the threshold and was skipped.
    assert len(echo.calls) == 2
    skipped = [
        m
        for m in result.messages
        if m.get("role") == "tool" and "degenerate loop guard" in str(m.get("content"))
    ]
    # Batches 3, 4, 5 were skipped and continued; batch 6 skipped and ended.
    assert len(skipped) == MAX_DEGENERATE_CONTINUES + 1
    notes = [
        m
        for m in result.messages
        if m.get(CONTEXT_NOTE_KEY) == "degenerate_output"
        and "tool-call batches were identical" in str(m.get("content"))
    ]
    assert len(notes) == MAX_DEGENERATE_CONTINUES
    assert notes[0]["content"] == DEGENERATE_TOOL_LOOP_NOTE.format(count=3)
    assert len(provider.models) == 2 + MAX_DEGENERATE_CONTINUES + 1
