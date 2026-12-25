"""Wiring tests: R3 capabilities in the main agent loop and the bounty MCP surface.

Runtime:
* attributed truncation for oversized tool results (fence kept closed);
* one bounded nudge when a reply encodes a tool call as prose;
* post-run tool-call audit for narrowed sub-agents.

Bounty MCP:
* the 7 R3 tools registered from ``deepcode_security/mcp_servers/bounty_r3_tools.py``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
_MCP_DIR = str(ROOT / "deepcode_security" / "mcp_servers")
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)

from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.tools.base import Tool, tool_parameters
from core.agent_runtime.tools.registry import ToolRegistry
from core.harness.agents.control import AgentControl, SubAgent
from core.harness.untrusted import TOOL_RESULT_CLOSE, TOOL_RESULT_OPEN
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
        return "Echo the given text back."

    async def execute(self, **kwargs: Any) -> Any:
        return f"echo: {kwargs.get('text', '')}"


@tool_parameters(
    {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    }
)
class BigTool(Tool):
    @property
    def name(self) -> str:
        return "big"

    @property
    def description(self) -> str:
        return "Return a large payload."

    async def execute(self, **kwargs: Any) -> Any:
        return "Z" * 50_000


class ScriptedProvider:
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


def _spec(provider: ScriptedProvider, **overrides: Any) -> AgentRunSpec:
    tools = overrides.pop("tools", None)
    if tools is None:
        tools = ToolRegistry()
        tools.register(EchoTool())
        tools.register(BigTool())
    defaults: dict[str, Any] = {
        "initial_messages": [
            {"role": "system", "content": "You are a test agent."},
            {"role": "user", "content": "go"},
        ],
        "tools": tools,
        "model": provider.get_default_model(),
        "max_iterations": 10,
        "max_tool_result_chars": 10_000,
    }
    defaults.update(overrides)
    return AgentRunSpec(**defaults)


@pytest.mark.asyncio
async def test_oversized_tool_result_is_truncated_with_attribution():
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="big", arguments={"text": "x"})
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="done", finish_reason="stop"),
        ]
    )
    result = await AgentRunner(provider).run(
        _spec(provider, max_tool_result_chars=2_000)
    )
    tool_message = next(m for m in result.messages if m.get("role") == "tool")
    content = tool_message["content"]
    assert len(content) <= 2_000
    assert "[DEEPCODE TRUNCATION:" in content
    assert "not the target's" in content
    assert content.startswith(TOOL_RESULT_OPEN)
    assert content.count(TOOL_RESULT_CLOSE) == 1


def test_normalize_tool_result_unframed_uses_attribution():
    runner = AgentRunner(provider=object())  # type: ignore[arg-type]
    spec = SimpleSpec(workspace=None, max_tool_result_chars=500)
    content = runner._normalize_tool_result(spec, "c1", "big", "Y" * 5_000)
    assert len(content) <= 500
    assert "[DEEPCODE TRUNCATION:" in content
    assert "not the target's" in content


class SimpleSpec:
    def __init__(self, **kw: Any) -> None:
        self.workspace = kw.get("workspace")
        self.session_key = "test"
        self.max_tool_result_chars = kw.get("max_tool_result_chars", 10_000)


@pytest.mark.asyncio
async def test_pseudo_tool_call_text_gets_one_bounded_nudge():
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="I will call:api:read_file{path: 'a.py'} now.",
                finish_reason="stop",
            ),
            LLMResponse(content="All done.", finish_reason="stop"),
        ]
    )
    result = await AgentRunner(provider).run(_spec(provider))
    assert provider.calls == 2
    assert result.final_content == "All done."
    nudges = [
        m
        for m in result.messages
        if m.get("role") == "user"
        and "function-calling interface" in str(m.get("content"))
    ]
    assert len(nudges) == 1
    assert "call:api:read_file" in nudges[0]["content"]


@pytest.mark.asyncio
async def test_pseudo_tool_nudge_is_not_repeated_after_tools_used():
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="echo", arguments={"text": "hi"})
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="<tool_call>echo</tool_call>", finish_reason="stop"),
        ]
    )
    result = await AgentRunner(provider).run(_spec(provider))
    assert provider.calls == 2
    assert result.final_content == "<tool_call>echo</tool_call>"


def test_subagent_tool_call_audit_flags_calls_outside_allowlist():
    sub = SubAgent(
        id="a1",
        task="x",
        tool_names=("read", "grep"),
    )
    history = [
        {
            "role": "assistant",
            "tool_calls": [
                {"function": {"name": "read"}},
                {"function": {"name": "bash"}},
            ],
        }
    ]
    audit = AgentControl._audit_child_tool_calls(sub, history)
    assert "outside the sub-agent's allowlist" in audit
    assert "bash" in audit

    clean = [{"role": "assistant", "tool_calls": [{"function": {"name": "read"}}]}]
    assert AgentControl._audit_child_tool_calls(sub, clean) == ""
    # no narrowing declared -> no audit
    wide = SubAgent(id="a2", task="x")
    assert AgentControl._audit_child_tool_calls(wide, history) == ""
    # disallowed list only
    banned = SubAgent(id="a3", task="x", disallowed_tools=("bash",))
    assert "bash" in AgentControl._audit_child_tool_calls(banned, history)


# -- bounty MCP R3 tools -----------------------------------------------------


def _j(raw: str) -> dict:
    return json.loads(raw)


def test_bounty_mcp_r3_tools_registered_and_functional():
    from deepcode_security.mcp_servers import bounty_mcp as bm

    tools = {t.name: t for t in bm.mcp._tool_manager.list_tools()}
    for expected in (
        "bounty_harness_surface",
        "bounty_challenge_corpus",
        "bounty_dspy_signatures",
        "bounty_invariant_mine",
        "bounty_code_model",
        "bounty_libcrs_check",
        "bounty_quantile_threshold",
    ):
        assert expected in tools, expected

    def call(name: str, *args: Any, **kwargs: Any) -> str:
        return tools[name].fn(*args, **kwargs)

    cost = _j(call("bounty_harness_surface", "cost", json.dumps({"k": 1})))
    assert cost["ok"] and cost["rollouts"] == 4

    wf = {
        "nodes": [
            {
                "id": "planner",
                "type": "agent",
                "system_prompt": "Plan.",
                "tools": ["read"],
            }
        ],
        "edges": [],
    }
    tree = _j(call("bounty_harness_surface", "tree", json.dumps({"workflow": wf})))
    assert tree["ok"] and "prompts/planner.md" in tree["tree"]

    val = _j(
        call(
            "bounty_harness_surface",
            "validate",
            json.dumps(
                {"workflow": wf, "proposed": {"prompts/planner.md": "Plan v2.\n"}}
            ),
        )
    )
    assert val["ok"] is True, val

    rank = _j(
        call(
            "bounty_harness_surface",
            "rank",
            json.dumps(
                {
                    "slices": {"slices": [{"key": "routes", "score": 1.0}]},
                    "ground_truth": {"vulnerable_files": [{"file": "routes/login.ts"}]},
                }
            ),
        )
    )
    assert rank["ok"] and rank["metrics"]["recall"]["recall@1"] == 1.0

    ev = _j(
        call(
            "bounty_harness_surface",
            "score",
            json.dumps(
                {
                    "findings": [
                        {
                            "file": "a.py",
                            "cwe": "CWE-89",
                            "status": "dynamic_confirmed",
                            "severity": "high",
                        }
                    ]
                }
            ),
        )
    )
    assert ev["ok"] and ev["evidence"]["score"] == 3.75

    sel = _j(
        call(
            "bounty_harness_surface",
            "select",
            json.dumps(
                {
                    "candidates": {
                        "a": {
                            "ok": True,
                            "delivered": True,
                            "tokens": 10,
                            "evidence": {"confirmed_keys": ["x"], "score": 2.0},
                        },
                        "b": {
                            "ok": True,
                            "delivered": True,
                            "tokens": 10,
                            "evidence": {"confirmed_keys": ["x"], "score": 1.0},
                        },
                    },
                    "base_runs": [
                        {
                            "ok": True,
                            "delivered": True,
                            "evidence": {"confirmed_keys": ["x"], "score": 1.0},
                        }
                    ],
                }
            ),
        )
    )
    assert sel["ok"] and sel["chosen"] == "a"

    mani = _j(
        call(
            "bounty_challenge_corpus",
            "manifest",
            json.dumps(
                {"challenge": "c1", "split": "final-competition", "scan_mode": "full"}
            ),
        )
    )
    assert mani["ok"] is True

    graph = _j(
        call(
            "bounty_challenge_corpus",
            "graph",
            json.dumps(
                {
                    "nodes": [
                        {
                            "name": "e",
                            "file_path": "a.c",
                            "start_line": 1,
                            "end_line": 2,
                            "content": "int e(){}",
                        }
                    ],
                    "edges": [],
                    "harness_entries": ["e"],
                }
            ),
        )
    )
    assert graph["ok"] is True and graph["problems"]["S1_no_dangling"] == []

    repro = _j(
        call(
            "bounty_challenge_corpus",
            "repro",
            json.dumps(
                {
                    "expected_crash": {"type": "SEGV", "top_frames": ["f"]},
                    "observed_output": "SEGV in f",
                }
            ),
        )
    )
    assert repro["ok"] is True

    sigs = _j(call("bounty_dspy_signatures", "list"))
    assert sigs["ok"] and "patch_bug" in sigs["signatures"]

    inv = _j(
        call(
            "bounty_invariant_mine",
            benign_lines="probe_VP_1 (a.c:1) n=0x1\nprobe_VP_1 (a.c:1) n=0x2\n",
            crash_lines="probe_VP_1 (a.c:1) n=0x0\n",
        )
    )
    assert inv["ok"] and inv["violations"]

    cm = _j(
        call(
            "bounty_code_model",
            "parse-report",
            text="```yaml\nsummary: hello\nactions:\n- act\n```\n",
        )
    )
    assert cm["ok"] and cm["report"]["summary"] == "hello"

    res = _j(
        call(
            "bounty_libcrs_check",
            "resource",
            json.dumps({"cpuset": "0-1", "memory": "1G", "llm_budget": 5}),
        )
    )
    assert res["ok"] and res["cpu_count"] == 2

    envp = _j(
        call(
            "bounty_libcrs_check",
            "env",
            json.dumps(
                {"base": {"OSS_CRS_NAME": "crs"}, "user": {"OSS_CRS_NAME": "hijack"}}
            ),
        )
    )
    assert envp["ok"] and envp["effective"]["OSS_CRS_NAME"] == "crs"

    sup = _j(
        call(
            "bounty_libcrs_check",
            "supported",
            json.dumps(
                {"supported": {"language": ["c"]}, "requested": {"language": "c"}}
            ),
        )
    )
    assert sup["supported"] is True

    q = _j(
        call("bounty_quantile_threshold", json.dumps([0.1, 0.2, 0.3, 0.4, 0.5, 0.9]))
    )
    assert q["ok"] and q["count"] == 6
