"""Kernel-level tests for the shared AgentRunSpec seams.

The runner has no default semantic limit on task length. It ends when the
model finishes, the caller cancels, or an explicit diagnostic limit is set:

- ``should_stop_callback`` — external stop conditions checked at the top of
  every sampling step.
- accepted input always reaches another model sample, including at an explicit
  max-iteration boundary.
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

from core.agent_runtime.context import EnvironmentContext
from core.agent_runtime.hook import AgentHook, AgentHookContext
from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.tools.base import Tool, ToolResult, tool_parameters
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
        return "Echo the given text back."

    async def execute(self, **kwargs: Any) -> Any:
        return f"echo: {kwargs.get('text', '')}"


@tool_parameters({"type": "object", "properties": {}})
class StructuredFailureTool(Tool):
    @property
    def name(self) -> str:
        return "structured_failure"

    @property
    def description(self) -> str:
        return "Return a model-visible structured failure."

    async def execute(self, **kwargs: Any) -> ToolResult:
        return ToolResult(
            "[exit 7]\nverification failed",
            is_error=True,
            metadata={"exit_code": 7},
        )


class ScriptedProvider:
    """Provider returning a fixed sequence of responses (then repeating last)."""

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


class StreamingHook(AgentHook):
    def __init__(self) -> None:
        super().__init__()
        self.deltas: list[str] = []

    def wants_streaming(self) -> bool:
        return True

    async def on_stream(self, context: AgentHookContext, delta: str) -> None:
        self.deltas.append(delta)


class UsageRecordingHook(AgentHook):
    def __init__(self) -> None:
        super().__init__()
        self.responses: list[tuple[int, dict[str, int]]] = []

    async def on_model_response(self, context: AgentHookContext) -> None:
        self.responses.append((context.response_ordinal, dict(context.usage)))


class DelayedStreamingProvider:
    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s
        self.calls = 0

    def get_default_model(self) -> str:
        return "streaming-model"

    async def chat_stream_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        await asyncio.sleep(self.delay_s)
        callback = kwargs.get("on_content_delta")
        if callback is not None:
            await callback("done")
        return LLMResponse(content="done", finish_reason="stop")

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        await asyncio.sleep(self.delay_s)
        return LLMResponse(content="done", finish_reason="stop")


def _tool_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(EchoTool())
    return registry


def _spec(provider: ScriptedProvider, **overrides: Any) -> AgentRunSpec:
    defaults: dict[str, Any] = {
        "initial_messages": [
            {"role": "system", "content": "You are a test agent."},
            {"role": "user", "content": "go"},
        ],
        "tools": _tool_registry(),
        "model": provider.get_default_model(),
        "max_iterations": 20,
        "max_tool_result_chars": 10_000,
    }
    defaults.update(overrides)
    return AgentRunSpec(**defaults)


def test_transient_context_preserves_priority_and_latest_user_order() -> None:
    messages = [
        {"role": "system", "content": "base system"},
        {"role": "system", "content": "hook context"},
        {"role": "user", "content": "previous question"},
        {"role": "assistant", "content": "previous answer"},
        {"role": "user", "content": "current task"},
    ]
    context = (
        {"role": "developer", "content": "skill catalog"},
        {"role": "user", "content": "environment facts"},
        {"role": "user", "content": "selected skill"},
    )

    composed = AgentRunner._with_transient_context(messages, context)

    assert [message["role"] for message in composed] == [
        "system",
        "user",
        "assistant",
        "user",
        "user",
        "user",
    ]
    assert all(
        marker in composed[0]["content"]
        for marker in ("base system", "hook context", "skill catalog")
    )
    assert [message["content"] for message in composed[-3:]] == [
        "environment facts",
        "selected skill",
        "current task",
    ]
    assert all(message["role"] != "developer" for message in composed)


@pytest.mark.parametrize(
    ("system", "login_shell", "described"),
    [
        ("Darwin", {"SHELL": "/bin/zsh"}, "bash"),
        ("Linux", {"SHELL": "/usr/bin/fish"}, "bash"),
        (
            "Windows",
            {"COMSPEC": "C:\\Windows\\system32\\cmd.exe"},
            "bash (Git for Windows)",
        ),
    ],
)
def test_environment_context_names_the_shell_the_bash_tool_runs(
    tmp_path: Path, monkeypatch, system, login_shell, described
) -> None:
    """The model writes for the shell it is told about; the bash tool runs
    bash, not the user's login shell or cmd.exe."""

    monkeypatch.setattr("platform.system", lambda: system)
    for name, value in login_shell.items():
        monkeypatch.setenv(name, value)
    assert EnvironmentContext.for_workspace(tmp_path).shell == described


def test_environment_context_is_resolved_and_xml_safe(tmp_path: Path) -> None:
    workspace = tmp_path / "project & sources"
    context = EnvironmentContext.for_workspace(workspace)

    rendered = context.render()

    assert context.cwd == str(workspace.resolve())
    assert (
        f"<cwd>{workspace.resolve().as_posix().replace('&', '&amp;')}</cwd>" in rendered
    )
    assert "<shell>" in rendered
    assert "<current_date>" in rendered
    assert "<timezone>" in rendered
    # The slot carries an explicit marker: the durable environment message is
    # recognised by that key, never by sniffing its content, so a user message
    # that merely quotes the block is not mistaken for the slot and overwritten.
    assert context.message() == {
        "role": "user",
        "content": rendered,
        "env_context": True,
    }


@pytest.mark.asyncio
async def test_tool_call_roundtrip_feeds_result_back():
    provider = ScriptedProvider(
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
    result = await AgentRunner(provider).run(_spec(provider))

    assert result.final_content == "done"
    assert result.stop_reason == "completed"
    assert result.tools_used == ["echo"]
    tool_messages = [m for m in result.messages if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    content = tool_messages[0]["content"]
    assert content.startswith("<<<BEGIN_TOOL_RESULT>>> [echo]")
    assert "echo: hi" in content
    assert content.endswith("<<<END_TOOL_RESULT>>>")
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_structured_tool_failure_remains_model_visible_and_marks_event_error():
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="c1",
                        name="structured_failure",
                        arguments={},
                    )
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="handled failure", finish_reason="stop"),
        ]
    )
    tools = ToolRegistry()
    tools.register(StructuredFailureTool())

    result = await AgentRunner(provider).run(_spec(provider, tools=tools))

    tool_message = next(
        message for message in result.messages if message.get("role") == "tool"
    )
    assert tool_message["content"].startswith(
        "<<<BEGIN_TOOL_RESULT>>> [structured_failure]"
    )
    assert "[exit 7]" in tool_message["content"]
    assert "verification failed" in tool_message["content"]
    assert tool_message["content"].endswith("<<<END_TOOL_RESULT>>>")
    assert result.tool_events == [
        {
            "name": "structured_failure",
            "status": "error",
            "detail": "[exit 7] verification failed",
        }
    ]
    assert result.final_content == "handled failure"


@pytest.mark.asyncio
async def test_each_provider_response_reports_incremental_usage_before_settlement():
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="echo", arguments={"text": "hi"})
                ],
                finish_reason="tool_calls",
                usage={
                    "prompt_tokens": 10,
                    "completion_tokens": 3,
                    "total_tokens": 13,
                },
            ),
            LLMResponse(
                content="done",
                finish_reason="stop",
                usage={
                    "prompt_tokens": 20,
                    "completion_tokens": 4,
                    "total_tokens": 24,
                },
            ),
        ]
    )
    hook = UsageRecordingHook()

    result = await AgentRunner(provider).run(_spec(provider, hook=hook))

    assert hook.responses == [
        (
            1,
            {
                "prompt_tokens": 10,
                "completion_tokens": 3,
                "total_tokens": 13,
            },
        ),
        (
            2,
            {
                "prompt_tokens": 20,
                "completion_tokens": 4,
                "total_tokens": 24,
            },
        ),
    ]
    assert result.usage == {
        "prompt_tokens": 30,
        "completion_tokens": 7,
        "total_tokens": 37,
    }


@pytest.mark.asyncio
async def test_unbounded_run_can_exceed_legacy_sampling_defaults() -> None:
    responses = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id=f"c{index}",
                    name="echo",
                    arguments={"text": str(index)},
                )
            ],
            finish_reason="tool_calls",
        )
        for index in range(60)
    ]
    responses.append(
        LLMResponse(content="done after sixty tools", finish_reason="stop")
    )
    provider = ScriptedProvider(responses)

    result = await AgentRunner(provider).run(_spec(provider, max_iterations=None))

    assert result.stop_reason == "completed"
    assert result.final_content == "done after sixty tools"
    assert provider.calls == 61
    assert len(result.tools_used) == 60


@pytest.mark.asyncio
async def test_explicit_sampling_limit_remains_available_for_diagnostics() -> None:
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id=f"c{index}{suffix}",
                        name="echo",
                        arguments={"text": f"{index}{suffix}"},
                    )
                    for suffix in ("a", "b")
                ],
                finish_reason="tool_calls",
            )
            for index in range(4)
        ]
    )

    result = await AgentRunner(provider).run(_spec(provider, max_iterations=3))

    assert result.stop_reason == "max_iterations"
    assert provider.calls == 3
    assert "maximum number of tool call iterations (3)" in (result.final_content or "")
    # The ceiling ends the *sampling*, not the work. Two tool calls per iteration
    # across three iterations is what actually ran, and that is the number the
    # message reports — deliberately distinct from the iteration limit, so this
    # assertion cannot pass by echoing the limit back.
    assert len(result.tools_used) == 6
    assert "6 tool calls" in (result.final_content or "")
    # And it must not assert an outcome it never inspected: a truncated run may
    # already have done the work (cancelled runs whose patch passes the tests are
    # a documented SWE-bench outcome), so claiming otherwise is a false report.
    assert "without completing the task" not in (result.final_content or "")


@pytest.mark.asyncio
async def test_streaming_request_is_not_cut_off_by_regular_request_timeout(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("DEEPCODE_LLM_TIMEOUT_S", "0.01")
    monkeypatch.delenv("DEEPCODE_LLM_STREAM_MAX_RUNTIME_S", raising=False)
    provider = DelayedStreamingProvider(0.03)
    hook = StreamingHook()

    result = await AgentRunner(provider).run(_spec(provider, hook=hook))

    assert result.stop_reason == "completed"
    assert result.final_content == "done"
    assert hook.deltas == ["done"]


@pytest.mark.asyncio
async def test_streaming_request_respects_explicit_safety_cap(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("DEEPCODE_LLM_STREAM_MAX_RUNTIME_S", "0.01")
    provider = DelayedStreamingProvider(0.03)

    result = await AgentRunner(provider).run(_spec(provider, hook=StreamingHook()))

    assert result.stop_reason == "error"
    assert result.final_content == (
        "Error calling LLM: stream exceeded the configured maximum runtime of 0.01s"
    )


@pytest.mark.asyncio
async def test_finalization_retry_sends_transient_context_once():
    provider = ScriptedProvider(
        [
            LLMResponse(content="", finish_reason="stop"),
            LLMResponse(content="", finish_reason="stop"),
            LLMResponse(content="recovered answer", finish_reason="stop"),
        ]
    )
    context = (
        {"role": "developer", "content": "skill catalog"},
        {"role": "user", "content": "environment facts"},
    )

    result = await AgentRunner(provider).run(
        _spec(provider, transient_context_messages=context)
    )

    assert result.final_content == "recovered answer"
    assert provider.calls == 3
    # The retry is the request the model just answered plus one instruction.
    retry = provider.requests[-1]["messages"]
    assert retry[:-1] == provider.requests[-2]["messages"]
    assert [m["content"] for m in retry].count("environment facts") == 1
    assert str(retry[0]["content"]).count("skill catalog") == 1


@pytest.mark.asyncio
async def test_should_stop_callback_stops_before_model_call():
    provider = ScriptedProvider([LLMResponse(content="never", finish_reason="stop")])

    async def stop_now() -> str:
        return "budget exhausted"

    result = await AgentRunner(provider).run(
        _spec(provider, should_stop_callback=stop_now)
    )

    assert result.stop_reason == "callback_stop"
    assert result.final_content is None
    assert provider.calls == 0


@pytest.mark.asyncio
async def test_should_stop_callback_checked_each_iteration():
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="echo", arguments={"text": "x"})
                ],
                finish_reason="tool_calls",
            ),
        ]
    )
    seen: list[int] = []

    async def stop_after_two() -> str | None:
        seen.append(len(seen))
        if len(seen) >= 3:
            return "enough iterations"
        return None

    result = await AgentRunner(provider).run(
        _spec(provider, should_stop_callback=stop_after_two)
    )

    assert result.stop_reason == "callback_stop"
    # Two model calls happened (iterations 0 and 1); the third check stopped.
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_bounded_callback_batch_is_not_truncated_by_runner():
    provider = ScriptedProvider([LLMResponse(content="final", finish_reason="stop")])
    pending = [{"role": "user", "content": f"follow-up-{index}"} for index in range(64)]

    async def drain_all() -> list[dict[str, Any]]:
        values = list(pending)
        pending.clear()
        return values

    result = await AgentRunner(provider).run(
        _spec(provider, injection_callback=drain_all)
    )

    assert provider.calls == 1
    request_text = str(provider.requests[0]["messages"])
    assert "follow-up-0" in request_text
    assert "follow-up-63" in request_text
    assert result.had_injections is True


@pytest.mark.asyncio
async def test_denied_tool_becomes_error_result_not_crash():
    """A permission denial must feed back as an errors-as-data tool result
    and let the loop continue — never raise, never abort the run."""
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="echo", arguments={"text": "secret"})
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="ok, backing off", finish_reason="stop"),
        ]
    )

    def deny_all(tool_name, arguments):
        return ("deny", "blocked by test policy")

    result = await AgentRunner(provider).run(
        _spec(provider, permission_checker=deny_all)
    )

    assert result.stop_reason == "completed"
    assert result.final_content == "ok, backing off"
    tool_messages = [m for m in result.messages if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    assert "permission denied" in tool_messages[0]["content"]
    assert "blocked by test policy" in tool_messages[0]["content"]


@pytest.mark.asyncio
async def test_misspelled_tool_under_a_filter_is_reported_as_unknown():
    """A name no tool has is a typo, not a policy decision: the model is told
    it does not exist and offered only the tools it may call."""
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="ecoh", arguments={"text": "hi"})
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="done", finish_reason="stop"),
        ]
    )
    registry = _tool_registry()
    registry.register(StructuredFailureTool())

    result = await AgentRunner(provider).run(
        _spec(provider, tools=registry, tool_filter=lambda: ("echo",))
    )

    content = next(m["content"] for m in result.messages if m.get("role") == "tool")
    assert "Skill policy" not in content
    assert "Tool 'ecoh' not found. Did you mean one of: echo?" in content
    # Hidden tools stay hidden: the hint never offers what this turn can't call.
    assert "Available: echo\n" in content
    assert "structured_failure" not in content


@pytest.mark.asyncio
async def test_a_hidden_tool_is_reported_as_unavailable_not_as_skill_policy():
    """A Skill, a Goal or an agent definition may have narrowed the tools;
    the filter doesn't say which, so the message must not guess."""
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="structured_failure", arguments={})
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="done", finish_reason="stop"),
        ]
    )
    registry = _tool_registry()
    registry.register(StructuredFailureTool())

    result = await AgentRunner(provider).run(
        _spec(provider, tools=registry, tool_filter=lambda: ("echo",))
    )

    content = next(m["content"] for m in result.messages if m.get("role") == "tool")
    assert "Skill policy" not in content
    assert content.startswith("<<<BEGIN_TOOL_RESULT>>> [structured_failure]")
    assert (
        "Error: tool 'structured_failure' is not available in this turn; "
        in content
    )
    assert "Available: echo\n" in content
    assert content.endswith("<<<END_TOOL_RESULT>>>")


@pytest.mark.asyncio
async def test_ask_without_approver_is_denied():
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="echo", arguments={"text": "x"})
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="done", finish_reason="stop"),
        ]
    )

    def ask_always(tool_name, arguments):
        return ("ask", "needs confirmation")

    result = await AgentRunner(provider).run(
        _spec(provider, permission_checker=ask_always)
    )
    tool_messages = [m for m in result.messages if m.get("role") == "tool"]
    assert "permission denied" in tool_messages[0]["content"]
    assert "no approver" in tool_messages[0]["content"]


@pytest.mark.asyncio
async def test_ask_with_approver_allows():
    provider = ScriptedProvider(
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
    approvals: list[str] = []

    def ask_always(tool_name, arguments):
        return ("ask", "needs confirmation")

    async def approve(tool_name, arguments, reason):
        approvals.append(tool_name)
        return True

    result = await AgentRunner(provider).run(
        _spec(provider, permission_checker=ask_always, approval_callback=approve)
    )
    tool_messages = [m for m in result.messages if m.get("role") == "tool"]
    content = tool_messages[0]["content"]
    assert content.startswith("<<<BEGIN_TOOL_RESULT>>> [echo]")
    assert "echo: hi" in content
    assert content.endswith("<<<END_TOOL_RESULT>>>")
    assert approvals == ["echo"]


@pytest.mark.asyncio
async def test_injections_have_no_fixed_cycle_cap():
    provider = ScriptedProvider([LLMResponse(content="final", finish_reason="stop")])
    injections_left = {"count": 8}

    async def inject_eight_times() -> list[dict[str, Any]]:
        if injections_left["count"] <= 0:
            return []
        injections_left["count"] -= 1
        return [{"role": "user", "content": "keep going"}]

    result = await AgentRunner(provider).run(
        _spec(provider, injection_callback=inject_eight_times)
    )

    # The first injection is present on the first request, avoiding an empty
    # probe call; seven later continuations consume the remaining messages.
    assert provider.calls == 8
    assert result.stop_reason == "completed"
    assert result.final_content == "final"


@pytest.mark.asyncio
async def test_input_at_max_iteration_boundary_gets_another_model_sample():
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="c1", name="echo", arguments={"text": "x"})
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="handled correction", finish_reason="stop"),
        ]
    )
    drains = 0

    async def inject_after_tool() -> list[dict[str, Any]]:
        nonlocal drains
        drains += 1
        if drains == 2:
            return [{"role": "user", "content": "correct the result"}]
        return []

    result = await AgentRunner(provider).run(
        _spec(
            provider,
            injection_callback=inject_after_tool,
            max_iterations=1,
        )
    )

    assert provider.calls == 2
    assert result.final_content == "handled correction"
    assert result.stop_reason == "completed"


@pytest.mark.asyncio
async def test_injection_callback_failure_is_observable():
    provider = ScriptedProvider([LLMResponse(content="unused", finish_reason="stop")])

    async def broken_callback() -> list[dict[str, Any]]:
        raise RuntimeError("mailbox unavailable")

    with pytest.raises(RuntimeError, match="mailbox unavailable"):
        await AgentRunner(provider).run(
            _spec(provider, injection_callback=broken_callback)
        )
    assert provider.calls == 0


@pytest.mark.asyncio
async def test_stale_plan_gets_a_progress_reminder_before_the_next_sample() -> None:
    """The user sees update_plan live; a model that batches all step updates
    until the end gets one short nudge after four tool calls."""

    from core.agent_runtime.helpers import CONTEXT_NOTE_KEY
    from core.harness.tools.plan import UpdatePlanTool

    plan = [
        {"step": "Read the file", "status": "in_progress"},
        {"step": "Patch the adapter", "status": "pending"},
        {"step": "Run the tests", "status": "pending"},
        {"step": "Rebuild INK", "status": "pending"},
        {"step": "Report back", "status": "pending"},
    ]
    responses = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(id="p1", name="update_plan", arguments={"plan": plan})
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id=f"e{index}", name="echo", arguments={"text": str(index)}
                )
                for index in range(5)
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(content="done", finish_reason="stop"),
    ]
    provider = ScriptedProvider(responses)
    tools = ToolRegistry()
    tools.register(UpdatePlanTool())
    tools.register(EchoTool())

    result = await AgentRunner(provider).run(_spec(provider, tools=tools))

    assert result.stop_reason == "completed"
    assert provider.calls == 4
    notes = [
        message
        for message in provider.requests[-1]["messages"]
        if message.get(CONTEXT_NOTE_KEY) == "plan_progress"
    ]
    checkpoints = [note for note in notes if "Plan checkpoint" in note["content"]]
    assert len(checkpoints) == 1
    assert "Read the file" in checkpoints[0]["content"]
    assert "update_plan" in checkpoints[0]["content"]
    # The unanswered final answer also earns the closing reminder.
    assert sum("Plan not closed" in note["content"] for note in notes) == 1


@pytest.mark.asyncio
async def test_failed_update_plan_does_not_arm_the_progress_tracker() -> None:
    """A rejected plan call is an ordinary tool call, not a plan update."""
    from core.agent_runtime.helpers import CONTEXT_NOTE_KEY
    from core.harness.tools.plan import UpdatePlanTool

    invalid_plan = [
        {"step": "a", "status": "in_progress"},
        {"step": "b", "status": "in_progress"},
    ]
    responses = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id="p1", name="update_plan", arguments={"plan": invalid_plan}
                )
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id=f"e{index}", name="echo", arguments={"text": str(index)}
                )
                for index in range(4)
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(content="done", finish_reason="stop"),
    ]
    provider = ScriptedProvider(responses)
    tools = ToolRegistry()
    tools.register(UpdatePlanTool())
    tools.register(EchoTool())

    result = await AgentRunner(provider).run(_spec(provider, tools=tools))

    assert result.stop_reason == "completed"
    notes = [
        message
        for message in provider.requests[-1]["messages"]
        if message.get(CONTEXT_NOTE_KEY) == "plan_progress"
    ]
    assert len(notes) == 1
    assert "No plan yet" in notes[0]["content"]


@pytest.mark.asyncio
async def test_failed_update_plan_still_counts_toward_the_stale_clock() -> None:
    """A rejected plan update must not reset the calls-since-plan counter."""
    from core.agent_runtime.helpers import CONTEXT_NOTE_KEY
    from core.harness.tools.plan import UpdatePlanTool

    plan = [
        {"step": "Read the file", "status": "in_progress"},
        {"step": "Patch the adapter", "status": "pending"},
    ]
    invalid_plan = [
        {"step": "a", "status": "in_progress"},
        {"step": "b", "status": "in_progress"},
    ]
    responses = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(id="p1", name="update_plan", arguments={"plan": plan})
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id="p2", name="update_plan", arguments={"plan": invalid_plan}
                ),
                *(
                    ToolCallRequest(
                        id=f"e{index}", name="echo", arguments={"text": str(index)}
                    )
                    for index in range(3)
                ),
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(content="done", finish_reason="stop"),
    ]
    provider = ScriptedProvider(responses)
    tools = ToolRegistry()
    tools.register(UpdatePlanTool())
    tools.register(EchoTool())

    result = await AgentRunner(provider).run(_spec(provider, tools=tools))

    assert result.stop_reason == "completed"
    notes = [
        message
        for message in provider.requests[-1]["messages"]
        if message.get(CONTEXT_NOTE_KEY) == "plan_progress"
    ]
    checkpoints = [note for note in notes if "Plan checkpoint" in note["content"]]
    assert len(checkpoints) == 1
    # The plan stayed open at the final answer, so the closing reminder fires.
    assert sum("Plan not closed" in note["content"] for note in notes) == 1


@pytest.mark.asyncio
async def test_long_run_without_any_plan_gets_one_unplanned_reminder() -> None:
    """A model that never calls update_plan must not silently bypass the
    planning nudge: after four tool calls it gets one reminder to plan."""

    from core.agent_runtime.helpers import CONTEXT_NOTE_KEY
    from core.harness.tools.plan import UpdatePlanTool

    responses = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id=f"e{index}", name="echo", arguments={"text": str(index)}
                )
                for index in range(8)
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(content="done", finish_reason="stop"),
    ]
    provider = ScriptedProvider(responses)
    tools = ToolRegistry()
    tools.register(UpdatePlanTool())
    tools.register(EchoTool())

    result = await AgentRunner(provider).run(_spec(provider, tools=tools))

    assert result.stop_reason == "completed"
    notes = [
        message
        for message in provider.requests[-1]["messages"]
        if message.get(CONTEXT_NOTE_KEY) == "plan_progress"
    ]
    assert len(notes) == 1
    assert "update_plan" in notes[0]["content"]
    assert "run_steps" in notes[0]["content"]


@pytest.mark.asyncio
async def test_multiple_bash_calls_in_one_message_get_a_run_steps_reminder() -> None:
    """Several bash calls in one message earn one reminder to fuse them."""

    from core.agent_runtime.helpers import CONTEXT_NOTE_KEY

    class FakeShellTool(Tool):
        def __init__(self, tool_name: str) -> None:
            self._tool_name = tool_name

        @property
        def name(self) -> str:
            return self._tool_name

        @property
        def description(self) -> str:
            return f"Fake {self._tool_name} tool for the runner test."

        @property
        def parameters(self) -> dict[str, Any]:
            return {"type": "object", "properties": {}}

        async def execute(self, **kwargs: Any) -> Any:
            return f"{self._tool_name}:ok"

    tools = ToolRegistry()
    tools.register(FakeShellTool("bash"))
    tools.register(FakeShellTool("run_steps"))
    responses = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id="b1", name="bash", arguments={"command": "echo 1"}
                ),
                ToolCallRequest(
                    id="b2", name="bash", arguments={"command": "echo 2"}
                ),
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(content="done", finish_reason="stop"),
    ]
    provider = ScriptedProvider(responses)

    result = await AgentRunner(provider).run(_spec(provider, tools=tools))

    assert result.stop_reason == "completed"
    notes = [
        message
        for message in provider.requests[-1]["messages"]
        if message.get(CONTEXT_NOTE_KEY) == "run_steps"
    ]
    assert len(notes) == 1
    assert "2 bash calls" in notes[0]["content"]
    assert "run_steps" in notes[0]["content"]


@pytest.mark.asyncio
async def test_final_answer_with_an_open_plan_gets_one_closing_reminder() -> None:
    """A final reply that leaves this turn's plan open gets one reminder to
    close it with update_plan instead of ending the turn at 2/3."""

    from core.agent_runtime.helpers import CONTEXT_NOTE_KEY
    from core.harness.tools.plan import UpdatePlanTool

    open_plan = [
        {"step": "Write the notes", "status": "completed"},
        {"step": "Summarise in the reply", "status": "in_progress"},
    ]
    closed_plan = [
        {"step": "Write the notes", "status": "completed"},
        {"step": "Summarise in the reply", "status": "completed"},
    ]
    responses = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id="p1", name="update_plan", arguments={"plan": open_plan}
                )
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(content="summary", finish_reason="stop"),
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id="p2", name="update_plan", arguments={"plan": closed_plan}
                )
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(content="summary", finish_reason="stop"),
    ]
    provider = ScriptedProvider(responses)
    tools = ToolRegistry()
    plan_tool = UpdatePlanTool()
    tools.register(plan_tool)

    result = await AgentRunner(provider).run(_spec(provider, tools=tools))

    assert result.stop_reason == "completed"
    assert provider.calls == 4
    assert result.final_content == "summary"
    notes = [
        message
        for message in provider.requests[-1]["messages"]
        if message.get(CONTEXT_NOTE_KEY) == "plan_progress"
    ]
    assert len(notes) == 1
    assert "Plan not closed" in notes[0]["content"]
    assert "Summarise in the reply" in notes[0]["content"]
    assert all(step["status"] == "completed" for step in plan_tool.plan)


@pytest.mark.asyncio
async def test_ignoring_the_closing_reminder_still_ends_the_turn() -> None:
    """The closing reminder is bounded: a model that repeats its final
    answer is not kept looping on the same open plan."""

    from core.agent_runtime.helpers import CONTEXT_NOTE_KEY
    from core.harness.tools.plan import UpdatePlanTool

    open_plan = [
        {"step": "Write the notes", "status": "completed"},
        {"step": "Summarise in the reply", "status": "in_progress"},
    ]
    responses = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id="p1", name="update_plan", arguments={"plan": open_plan}
                )
            ],
            finish_reason="tool_calls",
        ),
        LLMResponse(content="summary", finish_reason="stop"),
        LLMResponse(content="summary again", finish_reason="stop"),
    ]
    provider = ScriptedProvider(responses)
    tools = ToolRegistry()
    tools.register(UpdatePlanTool())

    result = await AgentRunner(provider).run(_spec(provider, tools=tools))

    assert result.stop_reason == "completed"
    assert provider.calls == 3
    assert result.final_content == "summary again"
    notes = [
        message
        for message in provider.requests[-1]["messages"]
        if message.get(CONTEXT_NOTE_KEY) == "plan_progress"
    ]
    assert len(notes) == 1


@pytest.mark.asyncio
async def test_stale_plan_from_an_earlier_turn_is_not_closed_by_reminder() -> None:
    """A plan left in the tool by a previous turn is not this run's work."""

    from core.agent_runtime.helpers import CONTEXT_NOTE_KEY
    from core.events.protocol import PlanStep, PlanStepStatus
    from core.harness.tools.plan import UpdatePlanTool

    plan_tool = UpdatePlanTool()
    plan_tool.restore_plan(
        [PlanStep(step="Yesterday's step", status=PlanStepStatus.IN_PROGRESS)]
    )
    provider = ScriptedProvider(
        [LLMResponse(content="answer", finish_reason="stop")]
    )
    tools = ToolRegistry()
    tools.register(plan_tool)

    result = await AgentRunner(provider).run(_spec(provider, tools=tools))

    assert result.stop_reason == "completed"
    assert provider.calls == 1
    notes = [
        message
        for message in provider.requests[-1]["messages"]
        if message.get(CONTEXT_NOTE_KEY) == "plan_progress"
    ]
    assert notes == []
