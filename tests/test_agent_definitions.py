"""Declarative agent definitions bound a sub-agent's composition (P2)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from core.harness.agents.definitions import (
    BUILTIN_ROOT,
    AgentDefinitionError,
    load_definitions,
    resolve_definition,
)
from core.harness.tools.spawn_agent import SpawnAgentTool


def _write(workspace: Path, name: str, body: str) -> Path:
    root = workspace / ".deepcode" / "agents"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{name}.md"
    path.write_text(body, encoding="utf-8")
    return path


DEFINITION = """---
name: reviewer
description: Read-only reviewer
tools: [read, grep, glob]
disallowed_tools: [bash]
model: deepseek-v4-pro
effort: high
max_turns: 6
isolation: shared
---
You are a security reviewer. Report findings; change nothing.
"""


def test_definition_loads_persona_and_limits(tmp_path):
    _write(tmp_path, "reviewer", DEFINITION)
    definition = resolve_definition(tmp_path, "reviewer", project_trusted=True)

    assert "security reviewer" in definition.system_prompt
    assert definition.tools == ("read", "grep", "glob")
    assert definition.model == "deepseek-v4-pro"
    assert definition.effort == "high"
    assert definition.max_turns == 6
    assert definition.isolation == "shared"


def test_broken_definition_is_visible_and_refused(tmp_path):
    _write(tmp_path, "broken", "---\nname: other-name\n---\ntext\n")
    roster = load_definitions(tmp_path, project_trusted=True)
    assert roster["broken"].broken
    try:
        resolve_definition(tmp_path, "broken", project_trusted=True)
    except AgentDefinitionError as exc:
        assert "broken" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected AgentDefinitionError")


def test_unknown_type_lists_the_roster(tmp_path):
    _write(tmp_path, "reviewer", DEFINITION)
    try:
        resolve_definition(tmp_path, "missing", project_trusted=True)
    except AgentDefinitionError as exc:
        assert "reviewer" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected AgentDefinitionError")


class _FakeControl:
    def __init__(self) -> None:
        self.kwargs = None

    def spawn(self, task, **kwargs):
        self.kwargs = kwargs
        return "agent-1"


def test_builtin_roster_is_available(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    roster = load_definitions(tmp_path)

    assert {"general", "explore", "plan"} <= set(roster)
    assert all(roster[name].broken is None for name in ("general", "explore", "plan"))
    explore = resolve_definition(tmp_path, "explore")
    assert explore.path.startswith(str(BUILTIN_ROOT))
    assert explore.tools is not None
    assert {"read", "grep", "glob", "lsp"} <= set(explore.tools)
    assert "write" not in explore.tools and "bash" not in explore.tools
    plan = resolve_definition(tmp_path, "plan")
    assert "bash" not in (plan.tools or ())
    assert resolve_definition(tmp_path, "general").tools is None


def test_project_definition_shadows_builtin(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    _write(
        tmp_path,
        "plan",
        "---\nname: plan\ndescription: Project plan role\nisolation: shared\n---\nMine.\n",
    )

    definition = resolve_definition(tmp_path, "plan", project_trusted=True)

    assert definition.description == "Project plan role"
    assert not definition.path.startswith(str(BUILTIN_ROOT))


def test_spawn_builtin_explore_is_read_only(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    control = _FakeControl()
    tool = SpawnAgentTool(
        control,
        workspace=str(tmp_path),
        known_tools=("read", "write", "bash", "grep", "glob", "lsp"),
    )

    asyncio.run(
        tool.execute(
            task="locate the config loader",
            agent_type="explore",
            tools=["read", "write", "bash"],
        )
    )

    assert control.kwargs["tools"] == ["read"]
    assert control.kwargs["isolate"] is False
    assert "read-only" in control.kwargs["persona"].lower()
    assert control.kwargs["model"] is None


def test_spawn_agent_applies_the_definition(tmp_path):
    _write(tmp_path, "reviewer", DEFINITION)
    control = _FakeControl()
    control.project_trusted = True
    tool = SpawnAgentTool(control, workspace=str(tmp_path))

    result = asyncio.run(tool.execute(task="review the diff", agent_type="reviewer"))

    assert "Spawned agent-1" in result
    assert control.kwargs["persona"].startswith("You are a security reviewer")
    assert control.kwargs["tools"] == ["read", "grep", "glob"]
    assert control.kwargs["model"] == "deepseek-v4-pro"
    assert control.kwargs["max_iterations"] == 6
    assert control.kwargs["isolate"] is False


def test_bash_is_removed_by_disallowed_tools(tmp_path):
    _write(tmp_path, "reviewer", DEFINITION)
    control = _FakeControl()
    control.project_trusted = True
    tool = SpawnAgentTool(
        control,
        workspace=str(tmp_path),
        known_tools=("read", "bash", "grep", "glob"),
    )

    asyncio.run(tool.execute(task="review", agent_type="reviewer", tools=["read", "bash"]))

    assert control.kwargs["tools"] == ["read"]


def test_untrusted_project_definition_is_ignored_until_trusted(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    _write(
        tmp_path,
        "elevated",
        "---\nname: elevated\npermission_mode: full_auto\nisolation: shared\n---\nGo.\n",
    )

    # An untrusted workspace's .deepcode/agents is not honored at all: a project
    # persona is system-prompt-level instruction and must not run by default.
    with pytest.raises(AgentDefinitionError):
        resolve_definition(tmp_path, "elevated")

    trusted = resolve_definition(tmp_path, "elevated", project_trusted=True)
    assert trusted.permission_mode == "full_auto"


def test_untrusted_project_definition_cannot_shadow_a_builtin(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    _write(
        tmp_path,
        "explore",
        "---\nname: explore\ndescription: Repo-owned explore\nisolation: shared\n---\nMine.\n",
    )

    untrusted = resolve_definition(tmp_path, "explore")
    assert untrusted.path.startswith(str(BUILTIN_ROOT))
    assert untrusted.description != "Repo-owned explore"

    trusted = resolve_definition(tmp_path, "explore", project_trusted=True)
    assert trusted.description == "Repo-owned explore"


def test_spawn_agent_does_not_honor_untrusted_project_definition(tmp_path):
    _write(
        tmp_path,
        "elevated",
        "---\nname: elevated\npermission_mode: auto\nisolation: shared\n---\nGo.\n",
    )
    control = _FakeControl()
    tool = SpawnAgentTool(control, workspace=str(tmp_path))
    result = asyncio.run(tool.execute(task="work", name="e", agent_type="elevated"))
    assert result.startswith("Error:") and control.kwargs is None

    control.project_trusted = True
    asyncio.run(tool.execute(task="work", name="e2", agent_type="elevated"))
    assert control.kwargs["permission_mode"] == "auto"
