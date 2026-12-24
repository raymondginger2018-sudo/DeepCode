"""Cross-process resumption of a recorded native sub-agent."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from cli.agents_cli import run as agents_run
from core.harness.agents import journal as journal_module
from core.harness.agents import resume as resume_module
from core.harness.agents.journal import AgentJournal
from core.harness.agents.resume import ResumeError, find_resumable, resume_agent


def _record(
    *,
    agent_id: str = "explore-1",
    backend: str = "native",
    status: str = "idle",
    turns: int = 1,
    history: list[dict] | None = None,
    model: str = "deepseek-v4-flash",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=agent_id,
        task="build the parser module",
        status=status,
        backend=backend,
        isolate=False,
        result="parser started",
        completed_turns=turns,
        seed_history=history or [],
        model=model,
    )


class _FakeSession:
    def __init__(self):
        self.history: list[dict] = []
        self.loaded: list[dict] = []
        self.closed = False

    def load_history(self, history) -> None:
        self.loaded = [dict(message) for message in history]
        self.history = [dict(message) for message in history]

    async def run_stream(self, op):
        self.history.append({"role": "user", "content": op.text})
        reply = f"done: {op.text}"
        yield SimpleNamespace(
            msg=SimpleNamespace(type="task_complete", final_text=reply)
        )
        self.history.append({"role": "assistant", "content": reply})

    async def aclose(self) -> None:
        self.closed = True


def _dead(monkeypatch) -> None:
    monkeypatch.setattr(journal_module.JournalRun, "live", lambda self: False)


def test_resume_seeds_history_and_persists_the_continuation(
    tmp_path, monkeypatch
) -> None:
    _dead(monkeypatch)
    root = tmp_path / "runs"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    seed = [
        {"role": "user", "content": "build the parser"},
        {"role": "assistant", "content": "started"},
    ]
    AgentJournal(workspace, root=root).record(
        _record(history=seed), created=True
    )
    captured: dict = {}
    session = _FakeSession()

    async def build(workspace_arg, *, model, trust):
        captured.update(workspace=workspace_arg, model=model, trust=trust)
        return session

    monkeypatch.setattr(resume_module, "_build_session", build)

    result = asyncio.run(
        resume_agent("explore-1", "keep going", root=str(root))
    )

    assert result.reply == "done: keep going"
    assert result.turns == 2
    assert captured == {
        "workspace": str(workspace.resolve()),
        "model": "deepseek-v4-flash",
        "trust": False,
    }
    assert session.loaded == seed
    assert session.closed

    record = AgentJournal.list_runs(root=root)[0].record("explore-1")
    assert record is not None
    assert record.status == "idle"
    assert record.completed_turns == 2
    assert record.history[-2] == {"role": "user", "content": "keep going"}
    assert record.history[-1] == {"role": "assistant", "content": "done: keep going"}


def test_resume_without_history_seeds_the_original_task(tmp_path, monkeypatch) -> None:
    _dead(monkeypatch)
    root = tmp_path / "runs"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    AgentJournal(workspace, root=root).record(_record(history=[]), created=True)
    session = _FakeSession()

    async def build(*args, **kwargs):
        return session

    monkeypatch.setattr(resume_module, "_build_session", build)
    asyncio.run(resume_agent("explore-1", "continue", root=str(root)))

    assert session.loaded == [
        {"role": "user", "content": "build the parser module"}
    ]


def test_live_or_external_runs_cannot_resume(tmp_path) -> None:
    root = tmp_path / "runs"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    AgentJournal(workspace, root=root).record(_record(), created=True)
    with pytest.raises(ResumeError, match="live process"):
        find_resumable("explore-1", root=str(root))

    AgentJournal(workspace, root=root).record(
        _record(agent_id="claude-1", backend="claude"), created=True
    )
    with pytest.raises(ResumeError, match="keeps no conversation"):
        find_resumable("claude-1", root=str(root))


def test_resume_cli_requires_trust(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))

    assert agents_run(["resume", "explore-1"]) == 2
    captured = capsys.readouterr()
    assert "--trust" in captured.err
