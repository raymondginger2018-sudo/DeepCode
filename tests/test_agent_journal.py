"""Durable sub-agent run records: journal + CLI + AgentControl wiring."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

from cli.agents_cli import run as agents_run
from core.harness.agents.control import AgentControl
from core.harness.agents.journal import AgentJournal


def _agent(
    agent_id: str = "agent-1",
    *,
    status: str = "running",
    result: str = "",
    turns: int = 0,
    history: list[dict] | None = None,
    model: str = "",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=agent_id,
        task="build the parser module",
        status=status,
        backend="native",
        isolate=False,
        result=result,
        completed_turns=turns,
        seed_history=history or [],
        model=model,
    )


def test_records_persist_and_upsert_in_place(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    journal = AgentJournal(tmp_path, root=root)
    journal.record(_agent(), created=True)

    journal.record(_agent(status="done", result="parser ready", turns=1))

    runs = AgentJournal.list_runs(root=root)
    assert len(runs) == 1
    run = runs[0]
    assert run.run_id == journal.run_id
    assert run.workspace == str(tmp_path.resolve())
    assert run.pid == os.getpid()
    record = run.record("agent-1")
    assert record is not None
    assert record.status == "done"
    assert record.result == "parser ready"
    assert record.completed_turns == 1
    # Upsert keeps the original creation instant but advances the update.
    assert record.created_at <= record.updated_at


def test_list_runs_filters_by_workspace_and_finds_agents(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    mine = tmp_path / "mine"
    other = tmp_path / "other"
    mine.mkdir()
    other.mkdir()
    AgentJournal(mine, root=root).record(_agent("mine-1"), created=True)
    AgentJournal(other, root=root).record(_agent("other-1"), created=True)

    only_mine = AgentJournal.list_runs(root=root, workspace=mine)
    assert [run.workspace for run in only_mine] == [str(mine.resolve())]

    found = AgentJournal.find_agent("other-1", root=root)
    assert found is not None
    assert found[1].agent_id == "other-1"


def test_records_keep_a_bounded_resumable_history(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    journal = AgentJournal(tmp_path, root=root)
    history = [
        {"role": "user", "content": f"question {index}"}
        for index in range(30)
    ]
    history.insert(1, {"role": "assistant", "content": "with tool calls", "tool_calls": [{}]})
    history.insert(2, {"role": "tool", "content": "tool output"})
    journal.record(_agent(history=history, model="deepseek-v4-flash"), created=True)

    record = AgentJournal.list_runs(root=root)[0].record("agent-1")
    assert record is not None
    assert record.model == "deepseek-v4-flash"
    # Tool turns are dropped; only the most recent 20 user/assistant turns stay.
    assert [message["role"] for message in record.history] == ["user"] * 20
    assert record.history[-1]["content"] == "question 29"


def test_corrupt_journal_file_is_ignored(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    (root / "broken.json").write_text("{not json", encoding="utf-8")
    journal = AgentJournal(tmp_path, root=root)
    journal.record(_agent(), created=True)

    runs = AgentJournal.list_runs(root=root)

    assert [run.run_id for run in runs] == [journal.run_id]


class _GatedControl(AgentControl):
    def __init__(self, workspace: str, **kwargs) -> None:
        super().__init__(workspace, **kwargs)
        self.release = asyncio.Event()

    async def _run_subagent(self, sub, workspace):
        await self.release.wait()
        return f"did: {sub.task}"


def test_agent_control_writes_lifecycle_records(tmp_path: Path) -> None:
    async def scenario() -> None:
        control = _GatedControl(str(tmp_path))
        agent_id = control.spawn("persist this subtask", isolate=False)
        await asyncio.sleep(0)

        while_running = AgentJournal.list_runs(workspace=tmp_path)
        assert while_running
        assert while_running[0].record(agent_id).status == "running"

        control.release.set()
        await control.wait_for_activity(5.0)

        settled = AgentJournal.list_runs(workspace=tmp_path)[0].record(agent_id)
        assert settled.status == "idle"
        assert "persist this subtask" in settled.result

        await control.close()  # does not rewrite an idle record

    asyncio.run(scenario())


def test_agents_cli_lists_and_shows_records(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    journal = AgentJournal(tmp_path)
    journal.record(_agent(status="running"), created=True)
    journal.record(_agent(status="done", result="finished", turns=2))

    assert agents_run(["--json", "list"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["runs"][0]["agents"][0]["agentId"] == "agent-1"

    assert agents_run(["--json", "show", "agent-1"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["agent"]["status"] == "done"
    assert shown["agent"]["result"] == "finished"

    assert agents_run(["--json", "show", "missing"]) == 1
    capsys.readouterr()


def test_agents_cli_watch_once_prints_a_frame(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    AgentJournal(tmp_path).record(
        _agent(status="done", result="finished", turns=1), created=True
    )

    assert agents_run(["--json", "watch", "--once"]) == 0
    frame = json.loads(capsys.readouterr().out)
    assert frame["runs"][0]["agents"][0]["agentId"] == "agent-1"
