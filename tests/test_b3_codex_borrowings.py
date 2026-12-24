"""B3 borrowings from Codex: goal quality bar, recall query, code-mode
cancellation, worktree orphan pruning, and durable spawn lineage."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.application import DeepCodeApplication
from core.application.errors import ProjectNotTrustedError
from core.application.goal_extension import GoalExtension
from core.domain import TrustState
from core.harness.agents.journal import AgentJournal
from core.harness.code_mode import CodeModeTool, ToolAPISpec
from core.harness.tools.recall import RecallToolResultTool
from core.persistence.thread_repository import ThreadRepository
from core.sessions import SessionStore
from core.sessions.thread_goal_store import ThreadGoalStore

_API = [ToolAPISpec("write", ["path", "text"], "write(path, text)", "write a file")]


# --- Goal Quality Bar -----------------------------------------------------


def test_goal_continuation_prompt_includes_quality_bar(tmp_path: Path) -> None:
    sessions = SessionStore(tmp_path / "sessions", use_index=False)
    session = sessions.create_session(title="quality")
    store = ThreadGoalStore(sessions)
    goals = GoalExtension(store, SimpleNamespace())
    goal = goals.create(session.session_id, objective="Fix X", start=False)

    prompt = goals._continuation_prompt(goal)

    assert "Goal Quality Bar" in prompt
    assert "Concrete outcome" in prompt
    assert "Stop-and-ask trigger" in prompt
    assert "propose_goal_checks" in prompt
    assert "Fix X" in prompt


# --- recall_tool_result query mode ---------------------------------------


def _spill(tmp_path: Path, relative: str, text: str) -> Path:
    path = tmp_path / ".deepcode" / "tool-results" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_recall_query_returns_matching_lines_with_snippets(
    tmp_path: Path,
) -> None:
    _spill(
        tmp_path,
        "sess/log.txt",
        "alpha\nerror: boom\nbeta\nERROR: second\ngamma\n",
    )
    tool = RecallToolResultTool(str(tmp_path))

    result = await tool.execute(
        path=".deepcode/tool-results/sess/log.txt", query="error"
    )

    assert "Matches for /error/: showing 2" in result
    assert "2: error: boom" in result
    assert "4: ERROR: second" in result
    assert "alpha" not in result


@pytest.mark.asyncio
async def test_recall_query_caps_matches_and_reports_more(tmp_path: Path) -> None:
    _spill(tmp_path, "sess/many.txt", "".join(f"hit {i}\n" for i in range(1, 6)))
    tool = RecallToolResultTool(str(tmp_path))

    result = await tool.execute(
        path=".deepcode/tool-results/sess/many.txt", query="hit", limit=2
    )

    assert "showing 2" in result
    assert "more matches" in result
    assert "hit 1" in result and "hit 2" in result
    assert "hit 3" not in result


@pytest.mark.asyncio
async def test_recall_query_reports_no_matches_and_invalid_pattern(
    tmp_path: Path,
) -> None:
    _spill(tmp_path, "sess/a.txt", "one\ntwo\n")
    tool = RecallToolResultTool(str(tmp_path))
    path = ".deepcode/tool-results/sess/a.txt"

    assert "0 matches" in await tool.execute(path=path, query="absent")
    invalid = await tool.execute(path=path, query="(")
    assert "invalid query pattern" in invalid


@pytest.mark.asyncio
async def test_recall_query_stays_inside_the_spill_root(tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("error secret\n", encoding="utf-8")
    tool = RecallToolResultTool(str(tmp_path))

    result = await tool.execute(path=str(outside), query="error")
    assert "only reads inside" in result


# --- code mode deadline and cancellation ---------------------------------


@pytest.mark.asyncio
async def test_code_mode_timeout_does_not_wait_for_a_stuck_tool(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()

    async def stubborn(name: str, arguments: dict) -> str:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            return "late result"
        return "never"

    tool = CodeModeTool(str(tmp_path), stubborn, _API, timeout_s=0.5)
    began = time.monotonic()
    output = await tool.execute(code="print(write('a', 'b'))")

    assert "timed out" in output
    assert started.is_set()
    assert time.monotonic() - began < 5.0


@pytest.mark.asyncio
async def test_code_mode_caller_cancel_aborts_cleanly(tmp_path: Path) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow(name: str, arguments: dict) -> str:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "never"

    tool = CodeModeTool(str(tmp_path), slow, _API, timeout_s=30)
    task = asyncio.create_task(tool.execute(code="print(write('a', 'b'))"))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert cancelled.is_set()


# --- worktree orphan scan and prune --------------------------------------


def _git(workspace: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout


def _repository(path: Path) -> None:
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "DeepCode Test")
    _git(path, "config", "user.email", "deepcode@example.test")
    (path / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", "tracked.txt")
    _git(path, "commit", "-q", "-m", "base")


def _application(
    tmp_path: Path, workspace: Path
) -> tuple[DeepCodeApplication, str, str]:
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace), trust_state=TrustState.TRUSTED)
    thread = application.threads.start(project.id, title="orphans")
    return application, project.id, thread.id


def _drop_worktree_ownership(application: DeepCodeApplication, thread_id: str) -> None:
    with application.database.transaction() as connection:
        repository = ThreadRepository(connection)
        thread = repository.get(thread_id)
        assert thread is not None
        repository.update(replace(thread, worktree_path=None))


def test_worktree_orphan_scan_and_prune_respect_dirty_force(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repository"
    _repository(workspace)
    application, project_id, thread_id = _application(tmp_path, workspace)
    try:
        created = application.worktrees.create(thread_id)
        worktree = Path(created.path)
        manifest = worktree.parent / ".deepcode-manifests" / f"{thread_id}.json"
        _drop_worktree_ownership(application, thread_id)

        orphans = application.worktrees.scan_orphans(project_id)
        assert [o.thread_id for o in orphans] == [thread_id]
        orphan = orphans[0]
        assert orphan.reason == "thread no longer owns a worktree"
        assert orphan.manifest_valid is True
        assert orphan.directory_exists is True
        assert orphan.dirty is False

        (worktree / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        assert application.worktrees.scan_orphans(project_id)[0].dirty is True

        kept = application.worktrees.prune_orphans(project_id)
        assert [o.thread_id for o in kept.skipped] == [thread_id]
        assert kept.pruned == ()
        assert worktree.is_dir()

        forced = application.worktrees.prune_orphans(
            project_id, force=True, delete_branch=True
        )
        assert [o.thread_id for o in forced.pruned] == [thread_id]
        assert forced.skipped == ()
        assert not worktree.exists()
        assert not manifest.exists()
        assert (
            subprocess.run(
                ["git", "show-ref", "--verify", f"refs/heads/{created.branch}"],
                cwd=workspace,
                capture_output=True,
                check=False,
            ).returncode
            != 0
        )
        assert application.threads.read(thread_id).worktree_path is None
        assert application.worktrees.scan_orphans(project_id) == []
    finally:
        application.close()


def test_worktree_orphan_prune_skips_unowned_or_invalid_entries(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repository"
    _repository(workspace)
    application, project_id, _thread_id = _application(tmp_path, workspace)
    try:
        base = workspace.resolve(strict=True)
        root = base.parent / f".{base.name}.deepcode-worktrees"
        manifests = root / ".deepcode-manifests"
        manifests.mkdir(parents=True)

        stray = root / "stray"
        stray.mkdir()
        (stray / "keep.txt").write_text("keep\n", encoding="utf-8")

        corrupt = root / "corrupt"
        corrupt.mkdir()
        (manifests / "corrupt.json").write_text("{not json", encoding="utf-8")

        ghost_path = (root / "ghost").resolve(strict=False)
        (manifests / "ghost.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "threadId": "ghost",
                    "projectId": project_id,
                    "repositoryRoot": str(base),
                    "worktreePath": str(ghost_path),
                    "branch": "deepcode/ghost",
                }
            ),
            encoding="utf-8",
        )

        by_id = {
            orphan.thread_id: orphan
            for orphan in application.worktrees.scan_orphans(project_id)
        }
        assert set(by_id) == {"stray", "corrupt", "ghost"}
        assert by_id["stray"].manifest_valid is False
        assert by_id["stray"].reason == "thread not found"
        assert by_id["corrupt"].manifest_valid is False
        assert by_id["ghost"].manifest_valid is True
        assert by_id["ghost"].directory_exists is False

        result = application.worktrees.prune_orphans(project_id)
        assert [o.thread_id for o in result.pruned] == ["ghost"]
        assert {o.thread_id for o in result.skipped} == {"stray", "corrupt"}
        assert stray.is_dir() and (stray / "keep.txt").is_file()
        assert corrupt.is_dir()
        assert not (manifests / "ghost.json").exists()
    finally:
        application.close()


def test_worktree_prune_requires_a_trusted_project(tmp_path: Path) -> None:
    workspace = tmp_path / "repository"
    _repository(workspace)
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    try:
        project = application.projects.add(
            str(workspace), trust_state=TrustState.UNTRUSTED
        )
        with pytest.raises(ProjectNotTrustedError):
            application.worktrees.prune_orphans(project.id)
    finally:
        application.close()


# --- durable spawn lineage ------------------------------------------------


def _agent(agent_id: str = "worker") -> SimpleNamespace:
    return SimpleNamespace(
        id=agent_id,
        task="build the parser module",
        status="running",
        backend="native",
        isolate=False,
        result="",
        completed_turns=0,
        seed_history=[],
        model="",
    )


def test_spawn_edges_record_parent_session_and_persist(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    journal = AgentJournal(
        tmp_path, root=root, run_id="run1", parent_session_id="thread-1"
    )
    journal.record(_agent("worker-1"), created=True)

    reopened = AgentJournal(tmp_path, root=root, run_id="run1", parent_session_id=None)
    assert reopened.parent_session_id == "thread-1"

    edges = AgentJournal.spawn_edges(root=root, parent_session_id="thread-1")
    assert len(edges) == 1
    edge = edges[0]
    assert edge.parent_session_id == "thread-1"
    assert edge.agent_id == "worker-1"
    assert edge.run_id == "run1"
    assert edge.status == "running"
    assert edge.task == "build the parser module"
    assert AgentJournal.spawn_edges(root=root, parent_session_id="other") == ()


def test_spawn_edges_fall_back_to_run_id_for_legacy_journals(
    tmp_path: Path,
) -> None:
    root = tmp_path / "runs"
    journal = AgentJournal(tmp_path, root=root, run_id="legacy")
    record = journal.record(_agent("old-worker"), created=True)
    assert record.parent_session_id == ""

    edges = AgentJournal.spawn_edges(root=root, parent_session_id="run:legacy")
    assert [e.agent_id for e in edges] == ["old-worker"]
    assert edges[0].parent_session_id == "run:legacy"
    assert AgentJournal.spawn_edges(root=root, parent_session_id="thread-1") == ()
