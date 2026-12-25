"""Wiring tests: R4 capabilities in the main agent loop and the bounty MCP surface.

Runtime:
* terminal error -> ``AgentRunResult.failure_class`` via bench_protocol.classify_failure;
* XML tool turn (``<reason>`` + ``<bash>``) -> pseudo-tool nudge via prompt_corpus;
* ``[BB] class:line`` hits and unified diffs annotate tool events via
  java_crs_agents / directed_fuzzing;
* tool-name miss hints consult seed_program_model.fuzzy_rank;
* ``AgentRunSpec.time_budget_s`` uses context_guidance.plan_budget.

Bounty MCP:
* the 6 R4 tools registered from ``deepcode_security/mcp_servers/bounty_r4_tools.py``.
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
from core.agent_runtime.tools import semantic_hint
from core.agent_runtime.tools.base import Tool, tool_parameters
from core.agent_runtime.tools.registry import ToolRegistry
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
        self.requests: list[dict[str, Any]] = []

    def get_default_model(self) -> str:
        return "fake-model"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.requests.append(kwargs)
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


@pytest.mark.asyncio
async def test_terminal_error_gets_failure_class():
    provider = ScriptedProvider(
        [LLMResponse(content="HTTP 429 rate limit exceeded", finish_reason="error")]
    )
    result = await AgentRunner(provider).run(_spec(provider))
    assert result.stop_reason == "error"
    assert result.failure_class == "transient"

    refusal_provider = ScriptedProvider(
        [LLMResponse(content="Request refused: content policy", finish_reason="error")]
    )
    refused = await AgentRunner(refusal_provider).run(_spec(refusal_provider))
    assert refused.stop_reason == "error"
    assert refused.failure_class == "refusal"


@pytest.mark.asyncio
async def test_xml_tool_turn_gets_pseudo_tool_nudge():
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="<reason>list files</reason><bash>ls src</bash>",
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


@pytest.mark.asyncio
async def test_tool_result_bb_hits_and_unified_diff_annotations():
    tools = ToolRegistry()
    tools.register(EchoTool())
    diff = "--- a/src/a.c\n+++ b/src/a.c\n@@ -1,2 +1,3 @@\n int a;\n+int bad;\n int f() {\n"
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="c1",
                        name="echo",
                        arguments={"text": "[BB] com.Foo:12\n[BB] com.Bar:3"},
                    ),
                    ToolCallRequest(id="c2", name="echo", arguments={"text": diff}),
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="done", finish_reason="stop"),
        ]
    )
    result = await AgentRunner(provider).run(_spec(provider, tools=tools))
    events = result.tool_events
    assert len(events) == 2
    bb_event = next(e for e in events if "bb_hits" in e)
    diff_event = next(e for e in events if "diff_lines" in e)
    assert bb_event["bb_hits"] == "2"
    assert diff_event["diff_lines"] == "1" and diff_event["diff_files"] == "1"
    # ordinary results get no new keys
    plain = await AgentRunner(
        ScriptedProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCallRequest(id="c1", name="echo", arguments={"text": "hi"})
                    ],
                    finish_reason="tool_calls",
                ),
                LLMResponse(content="done", finish_reason="stop"),
            ]
        )
    ).run(_spec(provider, tools=tools))
    assert "bb_hits" not in plain.tool_events[0]
    assert "diff_lines" not in plain.tool_events[0]


def test_tool_name_hint_consults_fuzzy_rank(monkeypatch):
    calls: list[str] = []
    real = semantic_hint.fuzzy_rank

    def spy(query: str, names: Any, **kwargs: Any):
        calls.append(query)
        return real(query, names, **kwargs)

    monkeypatch.setattr(semantic_hint, "fuzzy_rank", spy)
    suggestions = semantic_hint.suggest_tools("readfle", ["read_file", "bash"])
    assert "read_file" in suggestions
    assert calls == ["readfle"]


@pytest.mark.asyncio
async def test_time_budget_uses_plan_budget_and_stops_run():
    provider = ScriptedProvider([LLMResponse(content="unused", finish_reason="stop")])
    result = await AgentRunner(provider).run(_spec(provider, time_budget_s=1e-9))
    assert result.stop_reason == "time_budget"
    assert provider.calls == 0


# -- bounty MCP R4 tools -----------------------------------------------------


def _j(raw: str) -> dict:
    return json.loads(raw)


def test_bounty_mcp_r4_tools_registered_and_functional():
    from deepcode_security.mcp_servers import bounty_mcp as bm

    tools = {t.name: t for t in bm.mcp._tool_manager.list_tools()}
    for expected in (
        "bounty_bench_protocol",
        "bounty_context_guidance",
        "bounty_prompt_corpus",
        "bounty_java_crs",
        "bounty_seed_program",
        "bounty_directed_fuzz",
    ):
        assert expected in tools, expected

    def call(name: str, *args: Any) -> str:
        return tools[name].fn(*args)

    # bench_protocol
    h = _j(
        call(
            "bounty_bench_protocol",
            "arm-hash",
            json.dumps({"name": "ci", "spec": {"a": 1}}),
        )
    )
    assert h["ok"] and len(h["hash"]) == 8
    sm = _j(
        call(
            "bounty_bench_protocol",
            "summarise",
            json.dumps(
                {"cells": [{"positive": True, "full": True, "gate": True, "ok": True}]}
            ),
        )
    )
    assert sm["ok"] and sm["summary"]["recall"] == 1.0
    st = _j(
        call(
            "bounty_bench_protocol", "sign-test", json.dumps({"a_only": 1, "b_only": 9})
        )
    )
    assert st["ok"] and st["p"] < 0.05
    mech = _j(
        call(
            "bounty_bench_protocol",
            "mechanical",
            json.dumps(
                {
                    "finding": {"file": "a.py", "line": 12},
                    "truth_locations": [{"file": "a.py", "lines": [10, 10]}],
                }
            ),
        )
    )
    assert mech["ok"] and mech["match"] == "loc"

    # context_guidance
    ident = _j(
        call(
            "bounty_context_guidance",
            "identity",
            json.dumps(
                {
                    "source_commit": "abc",
                    "source_content_sha256": "d" * 64,
                    "harness_text": "x",
                    "sanitizer": "address",
                    "binary_hashes": ["b"],
                    "runtime_bundles": ["r"],
                }
            ),
        )
    )
    assert ident["ok"] and len(ident["identity"]) == 64
    mut = _j(
        call(
            "bounty_context_guidance",
            "mutator-check",
            json.dumps(
                {"source": "def mutate(seed: bytes) -> bytes:\n    return seed\n"}
            ),
        )
    )
    assert mut["ok"] is True
    budget = _j(
        call(
            "bounty_context_guidance",
            "budget",
            json.dumps(
                {"duration_seconds": 1080, "now": 0, "targets": ["t"], "turns": 2}
            ),
        )
    )
    assert budget["ok"] and budget["plan"]["exploration_end"] == 540.0

    # prompt_corpus
    pc_list = _j(call("bounty_prompt_corpus", "list"))
    assert pc_list["ok"] and "priming" in pc_list["templates"]
    rendered = _j(
        call(
            "bounty_prompt_corpus",
            "render",
            json.dumps(
                {
                    "name": "problem",
                    "values": {"PROBLEM_CONTENT": "int f(char* s)"},
                }
            ),
        )
    )
    assert rendered["ok"] and "int f(char* s)" in rendered["text"]
    tt = _j(
        call(
            "bounty_prompt_corpus",
            "tool-turn",
            json.dumps(
                {"text": "<reason>look</reason><bash>ls</bash>", "tool": "bash"}
            ),
        )
    )
    assert tt["ok"] is True and tt["command"] == "ls"

    # java_crs
    bb = _j(
        call("bounty_java_crs", "bb-lines", json.dumps({"text": "[BB] com.Foo:12\n"}))
    )
    assert bb["ok"] and bb["hits"] == [["com.Foo", 12]]
    lit = _j(
        call("bounty_java_crs", "literal-bytes", json.dumps({"output": "b'abc'\n"}))
    )
    assert lit["ok"] and lit["size"] == 3
    sim = _j(
        call(
            "bounty_java_crs",
            "callstack-similar",
            json.dumps({"a": "#0 f\n#1 g", "b": "#0 f\n#1 g"}),
        )
    )
    assert sim["ok"] and sim["similar"]["similar"] is True

    # seed_program
    sel = _j(
        call(
            "bounty_seed_program",
            "select-function",
            json.dumps(
                {
                    "coverage": {
                        "a": {"total_lines": 10, "covered_lines": 0},
                        "b": {"total_lines": 10, "covered_lines": 9},
                    }
                }
            ),
        )
    )
    assert (
        sel["ok"]
        and sel["choice"] in {"a", "b"}
        and sel["probabilities"]["a"] > sel["probabilities"]["b"]
    )
    fr = _j(
        call(
            "bounty_seed_program",
            "fuzzy-rank",
            json.dumps({"query": "foo_bar", "names": ["foo_bar", "zzz"]}),
        )
    )
    assert fr["ok"] and fr["matches"][0][0] == "foo_bar"
    tok = _j(
        call(
            "bounty_seed_program",
            "crash-token",
            json.dumps({"stacktrace": "#0 f\n#1 g"}),
        )
    )
    assert tok["ok"] and len(tok["token"]) == 16

    # directed_fuzz
    sig = _j(
        call(
            "bounty_directed_fuzz",
            "jvm-sig",
            json.dumps(
                {
                    "class_name": "com.foo.Bar",
                    "method": "run",
                    "arg_types": ["int"],
                    "return_type": "void",
                }
            ),
        )
    )
    assert sig["ok"] and sig["signature"] == "com/foo/Bar.run(I)V"
    stats = _j(
        call(
            "bounty_directed_fuzz",
            "fuzzer-stats",
            json.dumps({"text": "execs_done : 5\nedges_found : 1\ntotal_edges : 2\n"}),
        )
    )
    assert stats["ok"] and stats["stats"]["execs_done"] == 5
