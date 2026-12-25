"""Tests for the efficiency routing defaults.

Covers:
* task-aware automatic reasoning effort (low/medium/high + ladder fallback);
* bounded read/grep defaults and the smaller tool-result window;
* compact skill catalog descriptions;
* compact read-only ``explore`` sub-agent definition;
* cache-stable system prompt prefix across workspaces.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.config import AgentDefaults
from core.harness.agents.definitions import resolve_definition
from core.harness.tools.files import ReadTool
from core.harness.tools.search import GrepTool
from core.providers.effort_router import (
    auto_effort_enabled,
    choose_supported_effort,
    classify_task_effort,
    route_task_effort,
)
from core.providers.reasoning import ModelReasoningCapabilities
from core.skills.prompting import _DESCRIPTION_LIMITS


def test_classify_task_effort_tiers() -> None:
    assert (
        classify_task_effort("Read hello.txt and reply with exactly its text.") == "low"
    )
    assert (
        classify_task_effort("Find the ERROR in logs/app.log and explain it.") == "low"
    )
    assert classify_task_effort("Fix the bug in calc.py so the tests pass.") == "medium"
    assert (
        classify_task_effort("Implement reading_time_minutes in src/textstats.py.")
        == "medium"
    )
    assert classify_task_effort("Design a migration architecture for auth.") == "high"
    assert classify_task_effort("审计这个模块的安全设计") == "high"
    assert classify_task_effort("") == "medium"


def test_choose_supported_effort_respects_the_model_ladder() -> None:
    deepseek = ModelReasoningCapabilities(
        supported_efforts=("low", "high", "max"), default_effort="high"
    )
    assert choose_supported_effort("low", deepseek) == "low"
    assert choose_supported_effort("high", deepseek) == "high"
    # DeepSeek has no medium: fall back to a real level (biased downward).
    assert choose_supported_effort("medium", deepseek) == "low"

    glm = ModelReasoningCapabilities(supported_efforts=("high", "max"))
    assert choose_supported_effort("low", glm) == "high"
    assert choose_supported_effort("high", glm) == "high"

    # No advertised ladder (Auto/Off surface): leave the provider default.
    assert choose_supported_effort("high", ModelReasoningCapabilities()) is None
    assert choose_supported_effort("high", None) is None


def test_route_task_effort_only_overrides_auto_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEEPCODE_MODEL", raising=False)
    assert (
        route_task_effort(
            "Read hello.txt and reply.",
            requested="high",
            model_id="deepseek-v4-flash",
            enabled=True,
        )
        is None
    )
    assert (
        route_task_effort(
            "Read hello.txt and reply.",
            requested=None,
            model_id="deepseek-v4-flash",
            enabled=False,
        )
        is None
    )
    assert (
        route_task_effort(
            "Read hello.txt and reply.",
            requested=None,
            model_id="deepseek-v4-flash",
            enabled=True,
        )
        == "low"
    )
    assert (
        route_task_effort(
            "Fix the bug in calc.py so the tests pass.",
            requested="auto",
            model_id="deepseek-v4-flash",
            enabled=True,
        )
        == "low"
    )
    assert (
        route_task_effort(
            "Design the architecture for the migration.",
            requested=None,
            model_id="deepseek-v4-flash",
            enabled=True,
        )
        == "high"
    )
    # Unknown model: provider default stays.
    assert (
        route_task_effort(
            "Fix the bug.", requested=None, model_id="unseen-local-model", enabled=True
        )
        is None
    )


def test_route_task_effort_ignores_env_model_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEEPCODE_MODEL", raising=False)
    assert (
        route_task_effort("Read the file.", requested=None, model_id=None, enabled=True)
        is None
    )


def test_auto_effort_env_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPCODE_AUTO_EFFORT", raising=False)
    assert auto_effort_enabled() is True
    monkeypatch.setenv("DEEPCODE_AUTO_EFFORT", "0")
    assert auto_effort_enabled() is False


def test_bounded_read_default_window(tmp_path: Path) -> None:
    lines = [f"line{i:04d}" for i in range(1, 601)]
    (tmp_path / "big.txt").write_text("\n".join(lines) + "\n")
    out = asyncio.run(ReadTool(str(tmp_path)).execute(file_path="big.txt"))
    assert "400: line0400" in out
    assert "401: line0401" not in out
    assert "use offset=401 to continue" in out


def test_bounded_grep_default_matches(tmp_path: Path) -> None:
    (tmp_path / "matches.txt").write_text(
        "\n".join(f"needle {i}" for i in range(250)) + "\n"
    )
    out = asyncio.run(GrepTool(str(tmp_path)).execute(pattern="needle"))
    assert "matches.txt:200:needle 199" in out
    assert "needle 249" not in out
    assert "50 more matches" in out


def test_tool_result_window_default_is_smaller() -> None:
    assert AgentDefaults().max_tool_result_chars == 16_000


def test_skill_catalog_descriptions_stay_compact() -> None:
    assert _DESCRIPTION_LIMITS[0] <= 200
    assert _DESCRIPTION_LIMITS == tuple(sorted(_DESCRIPTION_LIMITS, reverse=True))


def test_explore_role_is_low_effort_and_compact(tmp_path: Path) -> None:
    import shutil

    from core.harness.agents.definitions import BUILTIN_ROOT

    workspace = tmp_path / "ws"
    workspace.mkdir()
    # resolve_definition expects the project root layout; use a temp copy.
    (workspace / ".deepcode" / "agents").mkdir(parents=True)
    for name in ("explore.md",):
        shutil.copy(BUILTIN_ROOT / name, workspace / ".deepcode" / "agents" / name)
    # Built-ins resolve without a project copy; call with the stock roots.
    definition = resolve_definition(str(workspace), "explore", project_trusted=False)
    assert definition.effort == "low"
    assert definition.max_turns == 12
    assert "25 lines" in definition.system_prompt
    assert set(definition.tools or ()) <= {
        "read",
        "grep",
        "glob",
        "lsp",
        "recall_tool_result",
    }


@pytest.mark.asyncio
async def test_stable_prompt_prefix_is_workspace_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache-stable system block must not carry workspace-specific text."""

    from core import agent_setup

    llm_profile = type("Profile", (), {"model": "test-model"})()
    monkeypatch.setattr(
        agent_setup,
        "get_workflow_provider",
        lambda **_kwargs: (object(), llm_profile),
    )
    monkeypatch.setattr(
        agent_setup,
        "get_runtime",
        lambda: type("Runtime", (), {"config": object()})(),
    )

    from core.agent_runtime.tools.base import Tool, tool_parameters

    @tool_parameters({"type": "object", "properties": {}})
    class _ExtraTool(Tool):
        @property
        def name(self) -> str:
            return "extra_probe_tool"

        @property
        def description(self) -> str:
            return "Probe tool used to verify the cached prefix is tool-independent."

        async def execute(self, **kwargs: Any) -> Any:
            return "ok"

    stable_texts = []
    for name, extra in (("ws_one", ()), ("ws_two", (_ExtraTool(),))):
        ws = tmp_path / name
        ws.mkdir()
        session, _model, _engine = agent_setup.build_agent_session(
            workspace=str(ws),
            read_only_workspace=True,
            extra_tools=extra,
        )
        prompt = session._system_prompt
        if isinstance(prompt, list):
            stable = [
                str(block.get("text", ""))
                for block in prompt
                if isinstance(block, dict) and block.get("cacheHint") == "stable"
            ]
            assert stable
            stable_texts.append("".join(stable))
        else:
            stable_texts.append(prompt)
    assert stable_texts[0] == stable_texts[1]
    assert "ws_one" not in stable_texts[0]
