"""Output-limit handling follows Claude Code's two rules.

1. The generation budget defaults to the model's published maximum (an
   explicit ``agents.*.max_tokens`` or ``DEEPCODE_MAX_OUTPUT_TOKENS`` still
   pins it) instead of a fixed 8K cap that cuts large writes in half.
2. A tool call truncated by that limit is NEVER repaired into something
   runnable: the arguments become ``{}`` and the runner's length-recovery
   path asks the model to split the work.
"""

from __future__ import annotations

import pytest

from core.providers.catalog import resolve_generation_max_tokens
from core.providers.openai_compat import (
    OpenAICompatProvider,
    _loads_tool_arguments,
)

_TRUNCATED = '{"path": "a.txt", "content": "line one\\nline two'


def test_truncated_arguments_are_never_repaired() -> None:
    args, repaired = _loads_tool_arguments(
        _TRUNCATED, tool_name="write", truncated=True
    )
    assert args == {}
    assert repaired is False


def test_malformed_arguments_without_truncation_are_rejected() -> None:
    """Claude Code never repairs tool arguments; the call is marked malformed
    so the runner can tombstone it and ask for a retry instead of executing a
    guessed object."""
    args, malformed = _loads_tool_arguments('{"path": "a.txt"', tool_name="write")
    assert malformed is True
    assert args == {}


def test_json_arguments_that_are_not_an_object_are_rejected() -> None:
    args, malformed = _loads_tool_arguments('["a", "b"]', tool_name="write")
    assert malformed is True
    assert args == {}


def test_parse_keeps_finish_reason_length_and_drops_partial_arguments() -> None:
    provider = object.__new__(OpenAICompatProvider)
    provider._spec = None
    provider._malformed_tool_calls = 0
    response = provider._parse(
        {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "write",
                                    "arguments": _TRUNCATED,
                                },
                            }
                        ],
                    },
                }
            ],
            "usage": {},
        }
    )
    # The runner keys truncation detection on finish_reason + a tool call
    # being present, so the call object stays — only its arguments are junk.
    assert response.finish_reason == "length"
    assert response.has_tool_calls
    assert response.tool_calls[0].arguments == {}
    # Truncation is the runner's length-recovery path, not a malformed call.
    assert response.tool_calls[0].arguments_error is None
    assert provider._malformed_tool_calls == 0


def test_parse_marks_unparseable_arguments_as_malformed() -> None:
    provider = object.__new__(OpenAICompatProvider)
    provider._spec = None
    provider._malformed_tool_calls = 0
    response = provider._parse(
        {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": "writing",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "write",
                                    "arguments": '{"path": "a.txt"',
                                },
                            }
                        ],
                    },
                }
            ],
            "usage": {},
        }
    )
    assert response.finish_reason == "tool_calls"
    assert response.has_tool_calls
    assert response.tool_calls[0].arguments == {}
    assert response.tool_calls[0].arguments_error
    assert provider._malformed_tool_calls == 1


def test_budget_defaults_to_model_max(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPCODE_MAX_OUTPUT_TOKENS", raising=False)
    assert resolve_generation_max_tokens(None, "deepseek-flash") == 384_000


def test_explicit_budget_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPCODE_MAX_OUTPUT_TOKENS", raising=False)
    assert resolve_generation_max_tokens(8192, "deepseek-flash") == 8192


def test_environment_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPCODE_MAX_OUTPUT_TOKENS", "16000")
    assert resolve_generation_max_tokens(8192, "deepseek-flash") == 16000


def test_unknown_model_keeps_the_conservative_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEEPCODE_MAX_OUTPUT_TOKENS", raising=False)
    assert resolve_generation_max_tokens(None, "totally-unknown-model") == 8192
