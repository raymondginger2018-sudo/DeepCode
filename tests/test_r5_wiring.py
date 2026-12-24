"""Wiring tests: R5 capabilities in the main loop (runner event annotations,
apply_patch XML block, grep output cap) and the bounty MCP surface."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.tools.base import Tool, tool_parameters
from core.agent_runtime.tools.registry import ToolRegistry
from core.harness.tools.patch import parse_patch
from core.providers.base import LLMResponse, ToolCallRequest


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
        return "Echo text."

    async def execute(self, **kwargs: Any) -> Any:
        return str(kwargs.get("text", ""))


class ScriptedProvider:
    def __init__(self, responses: list[LLMResponse]):
        self.responses = list(responses)
        self.calls = 0

    def get_default_model(self) -> str:
        return "fake-model"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return self.responses[index]


def _spec(provider: ScriptedProvider, **overrides: Any) -> AgentRunSpec:
    defaults: dict[str, Any] = {
        "initial_messages": [
            {"role": "system", "content": "You are a test agent."},
            {"role": "user", "content": "go"},
        ],
        "tools": ToolRegistry(),
        "model": provider.get_default_model(),
        "max_iterations": 10,
        "max_tool_result_chars": 10_000,
    }
    defaults.update(overrides)
    return AgentRunSpec(**defaults)


def test_annotate_tool_event_asan_and_exit_status():
    event: dict[str, Any] = {"name": "bash", "status": "ok", "detail": "x"}
    asan = (
        "ERROR: AddressSanitizer: heap-buffer-overflow\n"
        "    #0 0x4f2a1b in copy src/buf.c:42:5\n"
    )
    AgentRunner._annotate_tool_event(asan, event)
    assert event["asan_frames"] == "1"
    assert event["symptom"].startswith("ASAN-")
    assert event["semantic_error"] == "FP_TARGET_CRASH"

    exit_event: dict[str, Any] = {"name": "bash", "status": "ok", "detail": "x"}
    AgentRunner._annotate_tool_event("[exit 124]\ntimed out", exit_event)
    assert exit_event["exit_status"] == "timeout"

    # error events are left untouched (no duplicate exit_status)
    err_event: dict[str, Any] = {"name": "bash", "status": "error", "detail": "x"}
    AgentRunner._annotate_tool_event("[exit 7]\nverification failed", err_event)
    assert "exit_status" not in err_event


@pytest.mark.asyncio
async def test_runner_annotates_asan_tool_result():
    tools = ToolRegistry()
    tools.register(EchoTool())
    asan = "ERROR: AddressSanitizer: stack-buffer-overflow\n    #0 0x1 in f a.c:3\n"
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="echo", arguments={"text": asan})
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="done", finish_reason="stop"),
        ]
    )
    result = await AgentRunner(provider).run(_spec(provider, tools=tools))
    event = result.tool_events[0]
    assert event["asan_frames"] == "1"
    assert "semantic_error" in event


def test_apply_patch_accepts_line_range_xml_block(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    xml = (
        "<original_code>def f():\n    return 1</original_code>"
        "<code_lines_to_replace>a.py:1-2</code_lines_to_replace>"
        "<patched_code>def f():\n    return 2</patched_code>"
    )
    ops = parse_patch(xml)
    assert len(ops) == 1 and ops[0].kind == "update"
    assert ops[0].path == "a.py"
    assert ops[0].hunks[0].after == "def f():\n    return 2"
    with pytest.raises(ValueError):
        parse_patch(
            "<code_lines_to_replace>a.py:1-2</code_lines_to_replace>"
            "<patched_code>x</patched_code>"
        )


def test_grep_output_is_capped_to_40k():
    from core.code_intel_modules import MAX_TOOL_CALL_RESULT_LENGTH
    from core.harness.tools.search import _MAX_MATCHES

    assert MAX_TOOL_CALL_RESULT_LENGTH == 40 * 1024
    assert _MAX_MATCHES == 200


def test_bounty_mcp_r5_tools_registered():
    mcp_dir = str(ROOT / "deepcode_security" / "mcp_servers")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    from deepcode_security.mcp_servers import bounty_mcp as bm

    names = {t.name for t in bm.mcp._tool_manager.list_tools()}
    for expected in (
        "bounty_fuzzing_infra",
        "bounty_patch_platform",
        "bounty_code_intel",
        "bounty_fuzz_agent_loop",
        "bounty_artiphishell",
    ):
        assert expected in names, expected
    tools = {t.name: t for t in bm.mcp._tool_manager.list_tools()}
    out = json.loads(
        tools["bounty_fuzz_agent_loop"].fn(
            "score-trials",
            json.dumps({"trials": [{"compile_ok": True, "coverage": 20.0}]}),
        )
    )
    assert out["ok"] and out["summary"]["compile_rate"] == 1.0
