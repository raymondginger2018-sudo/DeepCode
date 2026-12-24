"""P0-2: CodeMender runtime cutoff messages, sleep/poll hint, missing toolchain.

Ported from CodeMender's runtime texts (``prompts/polling.turnBudgetCutoffMessage``,
``budgetCutoffMessage``, ``execution-stalled``, ``missing-toolchain``,
``EXECUTION HINT``).  The module-level texts are pure and tested verbatim; the
runner wiring is tested with a scripted provider so the contract is:

* three consecutive sleep/poll shell calls inject ONE execution hint as a
  user message (never a tool turn), and the model can recover from it;
* a shell error saying a required binary is missing ends the run with the
  cutoff text as both the nudge and the final content;
* ordinary shell output never triggers either path.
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

from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.tools.base import Tool, ToolResult, tool_parameters
from core.agent_runtime.tools.registry import ToolRegistry
from core.budget_grace import (
    EXECUTION_HINT_SLEEP_POLL,
    BudgetController,
    BudgetLimits,
    SleepPollNudge,
    StallDetector,
    audit_turn_budget_message,
    budget_exceeded_message,
    detect_missing_toolchain,
    detect_missing_toolchain_in_steps,
    environment_runtimes_message,
    is_optional_toolchain_reference,
    execution_hint_sleep_poll,
    execution_stopped_message,
    is_sleep_poll_command,
    missing_toolchain_message,
    stall_cutoff_message,
    verify_turn_budget_message,
)
from core.harness.tools.run_steps import RunStepsTool
from core.providers.base import LLMResponse, ToolCallRequest


# ---------------------------------------------------------------------------
# Verbatim CodeMender runtime texts
# ---------------------------------------------------------------------------


def test_sleep_poll_hint_retains_the_codemender_literal() -> None:
    assert EXECUTION_HINT_SLEEP_POLL == (
        "[EXECUTION HINT: You have run 3 consecutive sleep/poll commands "
        "waiting for a background process. Pass timeout_seconds (up to 300s) "
        "to run_command instead of repeated sleep polling loops; if the "
        "process is hung or failing to start, inspect the error, kill the "
        "background process, and move on or call finish.]"
    )


def test_localized_sleep_poll_hint_names_the_deepcode_shell_tool() -> None:
    hint = execution_hint_sleep_poll(3)

    assert "You have run 3 consecutive sleep/poll commands" in hint
    assert "Pass timeout (up to 300s) to bash" in hint
    assert "run_command" not in hint
    assert "timeout_seconds" not in hint
    assert hint.endswith("move on or call finish.]")


def test_turn_budget_cutoff_texts() -> None:
    assert audit_turn_budget_message(12, 20) == (
        "Turn budget (12/20 tool turns) reached for this single-file audit. "
        "Do not call any more search or read tools; immediately call "
        "report_finding only for confirmed vulnerabilities in the target file "
        "(do NOT report unverified flows where an external helper or config "
        "value was not inspected) and then call finish."
    )
    assert verify_turn_budget_message(3, 10) == (
        "Turn budget (3/10 tool turns) reached for this verification session. "
        "Do not call any more client tools; immediately call report_finding if "
        "you have verified the vulnerability and then call finish."
    )


def test_stall_missing_toolchain_and_budget_texts() -> None:
    assert stall_cutoff_message(7) == (
        "Execution stalled without progress after 7 tool steps."
    )
    assert stall_cutoff_message(7, "last tool: bash") == (
        "Execution stalled without progress after 7 tool steps. last tool: bash"
    )
    assert missing_toolchain_message(5, "cargo") == (
        "Execution stopped after 5 tool steps: required toolchain cargo is not "
        "installed in $PATH. Do NOT search the filesystem for missing binaries."
    )
    assert missing_toolchain_message(5, "cargo", "install it first") == (
        "Execution stopped after 5 tool steps: required toolchain cargo is not "
        "installed in $PATH. Do NOT search the filesystem for missing binaries. "
        "install it first"
    )
    assert budget_exceeded_message("steps", 500, "max_steps=500") == (
        "Execution budget reached (steps) after 500 tool steps (max_steps=500)"
    )
    assert execution_stopped_message("wall_clock", "15m") == (
        "Execution stopped: wall_clock limit reached (15m)."
    )
    assert environment_runtimes_message(["python", "git"], ["cargo"]) == (
        "Environment runtimes on $PATH: available=[python,git], missing=[cargo] "
        "(do NOT search the filesystem with find/whereis/which for missing "
        "runtimes)."
    )


# ---------------------------------------------------------------------------
# Sleep/poll detection and nudge
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "sleep 5",
        "sleep 0.5",
        "  sleep 30",
        "while true; do sleep 1; done",
        "while kill -0 $PID; do sleep 2; done",
        "timeout 10 sleep 20",
    ],
)
def test_sleep_poll_commands_are_recognized(command: str) -> None:
    assert is_sleep_poll_command(command) is True


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q",
        "echo sleep 3",
        "ls -la",
        "",
        "sleepytime",
    ],
)
def test_ordinary_commands_are_not_sleep_polls(command: str) -> None:
    assert is_sleep_poll_command(command) is False


def _call(name: str, **arguments: Any) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(name=name, arguments=arguments)


def test_sleep_poll_nudge_fires_on_the_third_consecutive_poll() -> None:
    nudge = SleepPollNudge()

    assert nudge.observe([_call("bash", command="sleep 1")]) is None
    assert nudge.observe([_call("bash", command="sleep 2")]) is None
    hint = nudge.observe([_call("bash", command="sleep 3")])

    assert hint is not None
    assert "You have run 3 consecutive sleep/poll commands" in hint
    assert "Pass timeout (up to 300s) to bash" in hint
    assert hint.endswith("move on or call finish.]")


def test_sleep_poll_streak_resets_on_an_ordinary_shell_command() -> None:
    nudge = SleepPollNudge()

    assert nudge.observe([_call("bash", command="sleep 1")]) is None
    assert nudge.observe([_call("bash", command="sleep 2")]) is None
    assert nudge.observe([_call("bash", command="pytest -q")]) is None
    assert nudge.observe([_call("bash", command="sleep 1")]) is None
    assert nudge.observe([_call("bash", command="sleep 2")]) is None
    assert nudge.observe([_call("bash", command="sleep 3")]) is not None


def test_sleep_poll_streak_resets_on_run_steps() -> None:
    nudge = SleepPollNudge()

    nudge.observe([_call("bash", command="sleep 1")])
    nudge.observe([_call("bash", command="sleep 2")])
    assert nudge.observe([_call("run_steps")]) is None
    assert nudge.observe([_call("bash", command="sleep 1")]) is None
    assert nudge.observe([_call("bash", command="sleep 2")]) is None
    assert nudge.observe([_call("bash", command="sleep 3")]) is not None


def test_non_shell_tools_do_not_break_the_poll_streak() -> None:
    nudge = SleepPollNudge()

    assert nudge.observe([_call("bash", command="sleep 1")]) is None
    assert nudge.observe([_call("read", file_path="x.py")]) is None
    assert nudge.observe([_call("bash", command="sleep 2")]) is None
    assert nudge.observe([_call("bash", command="sleep 3")]) is not None


def test_sleep_poll_nudge_fires_once_per_batch_and_is_capped() -> None:
    nudge = SleepPollNudge(threshold=2, max_nudges=1)

    assert nudge.observe(
        [_call("bash", command="sleep 1"), _call("bash", command="sleep 2")]
    ) is not None
    assert nudge.observe(
        [_call("bash", command="sleep 3"), _call("bash", command="sleep 4")]
    ) is None
    assert nudge.observe(
        [_call("bash", command="sleep 5"), _call("bash", command="sleep 6")]
    ) is None


# ---------------------------------------------------------------------------
# Missing toolchain detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("bash: line 1: cargo: command not found\n", "cargo"),
        ("bash: command not found: cargo", "cargo"),
        ("zsh: command not found: go", "go"),
        ("sh: 1: semgrep: not found", "semgrep"),
        ("dash: 2: foo-bar: not found", "foo-bar"),
        (
            "'codex' is not recognized as an internal or external command,\n"
            "operable program or batch file.",
            "codex",
        ),
        (
            "The term 'rustc' is not recognized as the name of a cmdlet, "
            "function, script file, or operable program.",
            "rustc",
        ),
        (
            "<<<BEGIN_TOOL_RESULT>>> [bash]\n"
            "bash: line 1: cargo: command not found\n"
            "<<<END_TOOL_RESULT>>>",
            "cargo",
        ),
    ],
)
def test_missing_toolchain_patterns(output: str, expected: str) -> None:
    assert detect_missing_toolchain(output) == expected


@pytest.mark.parametrize(
    "output",
    [
        "",
        "FileNotFoundError: [WinError 2] The system cannot find the file specified",
        "5 passed, 1 skipped in 0.42s",
        "ok",
    ],
)
def test_ordinary_output_is_not_a_missing_toolchain(output: str) -> None:
    assert detect_missing_toolchain(output) is None


# ---------------------------------------------------------------------------
# Budget / stall controller messages
# ---------------------------------------------------------------------------


def test_budget_controller_exposes_cutoff_and_stopped_texts() -> None:
    controller = BudgetController(BudgetLimits(max_steps=2))
    controller.settle(steps=2)

    assert controller.exceeded_reason() == "steps"
    assert controller.cutoff_message(detail="max_steps=2") == (
        "Execution budget reached (steps) after 2 tool steps (max_steps=2)"
    )
    assert controller.stopped_message(detail="2 steps") == (
        "Execution stopped: steps limit reached (2 steps)."
    )


def test_stall_detector_cutoff_message_counts_total_steps() -> None:
    detector = StallDetector(threshold=3)

    assert detector.record(progress=True) is False
    assert detector.record(progress=False) is False
    assert detector.record(progress=False) is False
    assert detector.record(progress=False) is True

    assert detector.cutoff_message() == (
        "Execution stalled without progress after 4 tool steps."
    )
    assert detector.cutoff_message(detail="last tool: bash") == (
        "Execution stalled without progress after 4 tool steps. last tool: bash"
    )


# ---------------------------------------------------------------------------
# Runner integration
# ---------------------------------------------------------------------------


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
class BashTool(Tool):
    def __init__(self, responder: Any = None) -> None:
        self.commands: list[str] = []
        self._responder = responder or (lambda command: "ok")

    @property
    def name(self) -> str:
        return "bash"

    @property
    def description(self) -> str:
        return "Run a shell command."

    async def execute(self, **kwargs: Any) -> Any:
        command = str(kwargs.get("command", ""))
        self.commands.append(command)
        return self._responder(command)


class _Provider:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self.responses = list(responses)
        self.calls = 0

    def get_default_model(self) -> str:
        return "fake-model"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return self.responses[index]


class _SleepLooper:
    """Polls with distinct sleep commands until it sees the EXECUTION HINT."""

    def __init__(self) -> None:
        self.calls = 0
        self.saw_hint_at: int | None = None

    def get_default_model(self) -> str:
        return "fake-model"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        messages = kwargs.get("messages") or []
        if any(
            m.get("role") == "user"
            and "[EXECUTION HINT:" in str(m.get("content"))
            for m in messages
        ):
            self.saw_hint_at = self.calls
            return LLMResponse(content="stopping polling", finish_reason="stop")
        return LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(
                    id=f"call-{self.calls}",
                    name="bash",
                    arguments={"command": f"sleep {self.calls}"},
                )
            ],
            finish_reason="tool_calls",
        )


def _spec(provider: Any, bash: BashTool, **overrides: Any) -> AgentRunSpec:
    registry = ToolRegistry()
    registry.register(bash)
    defaults: dict[str, Any] = {
        "initial_messages": [{"role": "user", "content": "go"}],
        "tools": registry,
        "model": provider.get_default_model(),
        "max_iterations": 10,
        "max_tool_result_chars": 10_000,
    }
    defaults.update(overrides)
    return AgentRunSpec(**defaults)


def test_runner_injects_the_sleep_poll_hint_once_without_counting_a_turn() -> None:
    provider = _SleepLooper()
    bash = BashTool()
    result = asyncio.run(AgentRunner(provider).run(_spec(provider, bash)))

    assert result.final_content == "stopping polling"
    assert provider.saw_hint_at == 4, "the hint follows the third poll"
    hint_messages = [
        m
        for m in result.messages
        if m.get("role") == "user" and "[EXECUTION HINT:" in str(m.get("content"))
    ]
    assert len(hint_messages) == 1
    assert "3 consecutive sleep/poll commands" in hint_messages[0]["content"]
    assert result.messages[result.messages.index(hint_messages[0]) - 1][
        "role"
    ] == "tool"
    # The hint is a user message, never a tool call.
    assert result.tools_used == ["bash", "bash", "bash"]


def test_runner_stops_when_a_shell_reports_a_missing_toolchain() -> None:
    bash = BashTool(lambda command: "bash: line 1: cargo: command not found")
    provider = _Provider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="call-1",
                        name="bash",
                        arguments={"command": "cargo build"},
                    )
                ],
                finish_reason="tool_calls",
            )
        ]
    )
    result = asyncio.run(AgentRunner(provider).run(_spec(provider, bash)))

    assert result.stop_reason == "missing_toolchain"
    assert provider.calls == 1
    expected = (
        "Execution stopped after 1 tool steps: required toolchain cargo is not "
        "installed in $PATH. Do NOT search the filesystem for missing binaries."
    )
    assert result.final_content == expected
    assert result.messages[-1]["role"] == "assistant"
    assert result.messages[-1]["content"] == expected
    nudges = [
        m
        for m in result.messages
        if m.get("role") == "user"
        and "required toolchain cargo is not installed in $PATH" in str(m.get("content"))
    ]
    assert len(nudges) == 1
    assert result.tools_used == ["bash"]


def test_runner_leaves_ordinary_shell_output_alone() -> None:
    bash = BashTool(lambda command: "5 passed, 1 skipped in 0.42s")
    provider = _Provider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="call-1",
                        name="bash",
                        arguments={"command": "pytest -q"},
                    )
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="call-2",
                        name="bash",
                        arguments={"command": "git status --short"},
                    )
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="all done", finish_reason="stop"),
        ]
    )
    result = asyncio.run(AgentRunner(provider).run(_spec(provider, bash)))

    assert result.stop_reason == "completed"
    assert result.final_content == "all done"
    assert provider.calls == 3
    contents = "\n".join(str(m.get("content", "")) for m in result.messages)
    assert "[EXECUTION HINT:" not in contents
    assert "required toolchain" not in contents

# ---------------------------------------------------------------------------
# Missing-toolchain false-positive fix: probing / guarded / exit-0 commands
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "exit_code", "expected"),
    [
        ("cargo build", 127, "cargo"),
        ("cargo build", None, "cargo"),
        ("mvn clean package && ls", 1, "mvn"),
        ("mvn package; ls", 0, None),
        (
            "cd /c/deepcode && (java -version 2>&1 | head -2); "
            "(mvn -v 2>&1 | head -1 || true); "
            "(gradle -v 2>&1 | head -3 || true); ls bounty/targets/netflix/",
            0,
            None,
        ),
        ("(mvn -v 2>&1 | head -1 || true)", None, None),
        ("mvn --version", 127, None),
        ("mvn -v", None, None),
        ("which mvn || true", 127, None),
        ("command -v mvn", 127, None),
        ("where mvn", 127, None),
    ],
)
def test_detect_missing_toolchain_context_aware(
    command: str, exit_code: int | None, expected: str | None
) -> None:
    output = "openjdk version 21\n/bin/bash: line 1: mvn: command not found\n"
    if expected == "cargo":
        output = "/bin/bash: line 1: cargo: command not found\n"
    assert (
        detect_missing_toolchain(output, command=command, exit_code=exit_code)
        == expected
    )


def test_optional_toolchain_reference_shapes() -> None:
    assert is_optional_toolchain_reference("mvn -v || true", "mvn") is True
    assert is_optional_toolchain_reference("which mvn", "mvn") is True
    assert is_optional_toolchain_reference("mvn package", "mvn") is False
    assert is_optional_toolchain_reference("mvn -v && mvn package", "mvn") is False
    assert is_optional_toolchain_reference("echo hi", "mvn") is False
    assert is_optional_toolchain_reference("", "mvn") is False


def test_detect_missing_toolchain_in_fused_steps_uses_each_step_context() -> None:
    guarded_probe = [
        {"command": "echo ok", "output": "ok\n", "exit_code": 0},
        {
            "command": "(deepcode --version 2>&1 | head -2) || true",
            "output": "/usr/bin/bash: line 1: deepcode: command not found\n",
            "exit_code": 0,
        },
    ]
    assert detect_missing_toolchain_in_steps(guarded_probe) is None

    required = [
        {
            "command": "cargo build",
            "output": "/usr/bin/bash: line 1: cargo: command not found\n",
            "exit_code": 127,
        }
    ]
    assert detect_missing_toolchain_in_steps(required) == "cargo"

    skipped = [
        {
            "command": "cargo build",
            "output": "cargo: command not found\n",
            "exit_code": 127,
            "skipped": True,
        }
    ]
    assert detect_missing_toolchain_in_steps(skipped) is None


@tool_parameters(
    {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    }
)
class _ScriptedBash(Tool):
    """Bash-shaped tool returning a ToolResult with exit_code metadata."""

    def __init__(self, content: str, exit_code: int | None) -> None:
        self._content = content
        self._exit_code = exit_code

    @property
    def name(self) -> str:
        return "bash"

    @property
    def description(self) -> str:
        return "Scripted shell for missing-toolchain tests."

    async def execute(self, **kwargs: Any) -> Any:
        return ToolResult(
            self._content,
            is_error=self._exit_code not in (0, None),
            metadata={"exit_code": self._exit_code},
        )


def test_runner_does_not_stop_on_toolchain_probe_command() -> None:
    output = (
        'openjdk version "21.0.12.1"\n'
        "/usr/bin/bash: line 1: mvn: command not found\n"
        "/usr/bin/bash: line 1: gradle: command not found\n"
    )
    bash = _ScriptedBash(output, exit_code=0)
    command = (
        "cd /c/deepcode && (java -version 2>&1 | head -2); "
        "(mvn -v 2>&1 | head -1 || true); "
        "(gradle -v 2>&1 | head -3 || true); ls bounty/targets/netflix/"
    )
    provider = _Provider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="call-1", name="bash", arguments={"command": command}
                    )
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="continuing after probe", finish_reason="stop"),
        ]
    )
    result = asyncio.run(AgentRunner(provider).run(_spec(provider, bash)))

    assert result.stop_reason == "completed"
    assert result.final_content == "continuing after probe"
    assert provider.calls == 2
    contents = "\n".join(str(m.get("content", "")) for m in result.messages)
    assert "required toolchain" not in contents


def test_runner_still_stops_when_required_command_fails_missing_toolchain() -> None:
    bash = _ScriptedBash(
        "/usr/bin/bash: line 1: cargo: command not found\n", exit_code=127
    )
    provider = _Provider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="call-1",
                        name="bash",
                        arguments={"command": "cargo build"},
                    )
                ],
                finish_reason="tool_calls",
            )
        ]
    )
    result = asyncio.run(AgentRunner(provider).run(_spec(provider, bash)))

    assert result.stop_reason == "missing_toolchain"
    assert provider.calls == 1
    assert "required toolchain cargo is not installed in $PATH" in result.final_content


class _StepBash:
    """Minimal shell for RunStepsTool returning structured step results."""

    def __init__(self, responder: Any) -> None:
        self._responder = responder

    async def execute(self, **kwargs: Any) -> ToolResult:
        return self._responder(str(kwargs.get("command", "")))


def test_runner_does_not_stop_on_guarded_probe_inside_run_steps() -> None:
    def responder(command: str) -> ToolResult:
        if "deepcode --version" in command:
            return ToolResult(
                "/usr/bin/bash: line 1: deepcode: command not found\n",
                metadata={"exit_code": 0},
            )
        return ToolResult("ok\n", metadata={"exit_code": 0})

    run_steps = RunStepsTool(_StepBash(responder))
    provider = _Provider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="call-1",
                        name="run_steps",
                        arguments={
                            "steps": [
                                {"command": "echo ok"},
                                {
                                    "command": (
                                        "cd /c/deepcode && "
                                        "(deepcode --version 2>&1 | head -2) || true"
                                    )
                                },
                            ]
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="continuing after fused probe", finish_reason="stop"),
        ]
    )
    result = asyncio.run(AgentRunner(provider).run(_spec(provider, run_steps)))

    assert result.stop_reason == "completed"
    assert result.final_content == "continuing after fused probe"
    assert provider.calls == 2
    contents = "\n".join(str(m.get("content", "")) for m in result.messages)
    assert "required toolchain" not in contents


def test_runner_still_stops_when_run_steps_required_command_missing() -> None:
    def responder(command: str) -> ToolResult:
        if "cargo build" in command:
            return ToolResult(
                "/usr/bin/bash: line 1: cargo: command not found\n",
                is_error=True,
                metadata={"exit_code": 127},
            )
        return ToolResult("ok\n", metadata={"exit_code": 0})

    run_steps = RunStepsTool(_StepBash(responder))
    provider = _Provider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="call-1",
                        name="run_steps",
                        arguments={"steps": [{"command": "cargo build"}]},
                    )
                ],
                finish_reason="tool_calls",
            )
        ]
    )
    result = asyncio.run(AgentRunner(provider).run(_spec(provider, run_steps)))

    assert result.stop_reason == "missing_toolchain"
    assert provider.calls == 1
    assert "required toolchain cargo is not installed in $PATH" in result.final_content
