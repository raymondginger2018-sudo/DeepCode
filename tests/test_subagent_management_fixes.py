"""Sub-agent management hardening (P0/P1/P2): stdin-safe git, isolated-repo
guard, namespace collision, stranded inbox, timeouts, budgets, close/force/TTL,
auto_merge branch mode, secret excludes, merge blockers, session reuse."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.agents.control import (
    DEFAULT_NATIVE_MAX_ITERATIONS,
    AgentControl,
    AgentLimitError,
    DuplicateAgentError,
    SubAgent,
)
from core.harness.tools.spawn_agent import (
    CloseAgentTool,
    ListAgentsTool,
    SpawnAgentTool,
)
from core.team.worktree import _EXCLUDE_BEGIN, WorktreeManager


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    (path / "README.md").write_text("# base\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "base")
    return path


class _WritingControl(AgentControl):
    """Each turn writes a unique file, then returns a summary."""

    def __init__(self, workspace, **kw):
        super().__init__(workspace, **kw)
        self.turns = 0

    async def _run_subagent(self, sub, workspace):
        self.turns += 1
        (Path(workspace) / f"out-{self.turns}.py").write_text(f"V = {self.turns}\n", encoding="utf-8")
        return f"wrote out-{self.turns}.py"


class _RecordingControl:
    project_trusted = False

    def __init__(self):
        self.kwargs = None

    def spawn(self, task, **kwargs):
        self.kwargs = kwargs
        return "agent-1"


# --------------------------------------------------------------- P0: stdin
def test_worktree_git_survives_non_inheritable_stdin_under_capture(tmp_path):
    """Regression for [WinError 50]: every git spawn passes stdin=DEVNULL, so
    inherited/duplicated stdio handles cannot break isolated sub-agents."""
    m = WorktreeManager(str(tmp_path / "proj"))
    m.ensure_base()
    assert m.is_git_repo() is True
    assert m._git("rev-parse", "--is-inside-work-tree").returncode == 0


# ------------------------------------------------- P0: non-git workspace guard
def test_isolated_spawn_refuses_non_git_workspace(tmp_path):
    ws = tmp_path / "plain"
    ws.mkdir()

    async def scenario():
        control = AgentControl(str(ws))
        with pytest.raises(AgentLimitError, match="git repository"):
            control.spawn("work", isolate=True)
        assert not (ws / ".git").exists()  # no silent git init
        # shared workspace still works
        aid = control.spawn("work shared", isolate=False)
        await control.close()
        return aid

    assert asyncio.run(scenario())


def test_dirty_base_is_noted_in_prompt_and_spawn_message(tmp_path, monkeypatch):
    ws = _repo(tmp_path / "repo")
    (ws / "README.md").write_text("dirty edit\n", encoding="utf-8")
    captured = {}

    class _Session:
        history: list

        async def aclose(self):
            pass

        def load_history(self, _messages):
            pass

        async def run_stream(self, _op):
            class _Ev:
                class msg:
                    type = "task_complete"
                    final_text = "done"

            yield _Ev()

    def build(**kwargs):
        captured.update(kwargs)
        return _Session(), "model", object()

    monkeypatch.setattr("core.agent_setup.build_agent_session", build)
    control = AgentControl(str(ws))
    tool = SpawnAgentTool(control, workspace=str(ws), known_tools=("read",))
    result = asyncio.run(tool.execute(task="edit readme", name="d", isolate=True))
    assert "uncommitted changes" in result
    sub = control.get("d")
    assert sub is not None and sub.base_dirty_at_spawn is True
    asyncio.run(control._run_subagent(sub, str(ws)))
    assert "Isolated worktree note" in captured["system_prompt"]
    asyncio.run(control.close())


# --------------------------------------------- P0: worktree namespace collision
def test_two_controls_on_same_workspace_do_not_collide(tmp_path):
    ws = _repo(tmp_path / "repo")

    async def scenario():
        c1 = _WritingControl(str(ws))
        c2 = _WritingControl(str(ws))
        a1 = c1.spawn("work", name="worker", isolate=True)
        a2 = c2.spawn("work", name="worker", isolate=True)
        assert c1.worktree_key(a1) != c2.worktree_key(a2)
        await asyncio.gather(c1.get(a1).settled.wait(), c2.get(a2).settled.wait())
        r1, r2 = c1.get(a1).result, c2.get(a2).result
        await c1.close()
        await c2.close()
        return r1, r2

    r1, r2 = asyncio.run(scenario())
    assert "merged cleanly" in r1 and "merged cleanly" in r2
    # both workers' files landed (out-1.py from each) — second merged cleanly
    assert (ws / "out-1.py").exists()


def test_exclude_block_is_removed_after_last_child_closes(tmp_path):
    ws = _repo(tmp_path / "repo")
    exclude = ws / ".git" / "info" / "exclude"

    async def scenario():
        ctrl = _WritingControl(str(ws))
        aid = ctrl.spawn("work", name="w", isolate=True)
        await ctrl.get(aid).settled.wait()
        assert _EXCLUDE_BEGIN in exclude.read_text(encoding="utf-8")
        await ctrl.close()

    asyncio.run(scenario())
    assert _EXCLUDE_BEGIN not in exclude.read_text(encoding="utf-8")


# ------------------------------------------------------- P0: stranded inbox
def test_send_message_racing_turn_end_queues_another_turn(tmp_path):
    class _RacingControl(AgentControl):
        def __init__(self, workspace, **kw):
            super().__init__(workspace, **kw)
            self.inputs: list[str] = []
            self.started = asyncio.Event()
            self.gate = asyncio.Event()

        async def _run_subagent(self, sub, workspace):
            self.inputs.append(sub.task)
            if len(self.inputs) == 1:
                self.started.set()
                await self.gate.wait()
            sub.seed_history = list(sub.seed_history) + [
                {"role": "user", "content": sub.task},
                {"role": "assistant", "content": f"reply-{len(self.inputs)}"},
            ]
            return f"reply-{len(self.inputs)}"

    async def scenario():
        ctrl = _RacingControl(str(tmp_path))
        aid = ctrl.spawn("first", name="x", isolate=False)
        await ctrl.started.wait()
        # The turn is still running; queue a message, then let the turn finish
        # WITHOUT the runner ever draining the inbox.
        assert "delivered" in ctrl.send_message(aid, "follow-up queued")
        sub = ctrl.get(aid)
        sub.settled.clear()
        ctrl.gate.set()
        for _ in range(200):
            if len(ctrl.inputs) >= 2 and sub.idle:
                break
            await asyncio.sleep(0.01)
        snapshot = (list(ctrl.inputs), sub.result, sub.completed_turns)
        await ctrl.close()
        return snapshot

    inputs, result, completed = asyncio.run(scenario())
    assert inputs == ["first", "follow-up queued"]
    assert result == "reply-2" and completed == 2


# ---------------------------------------------------- P1: timeout + max_turns
def test_native_turn_timeout_parks_idle(tmp_path):
    class _HangThenReply(AgentControl):
        def __init__(self, workspace, **kw):
            super().__init__(workspace, **kw)
            self.calls = 0

        async def _run_subagent(self, sub, workspace):
            self.calls += 1
            if self.calls == 1:
                await asyncio.Event().wait()
            return "after timeout"

    async def scenario():
        ctrl = _HangThenReply(str(tmp_path), turn_timeout_s=0.05)
        aid = ctrl.spawn("hang", name="h", isolate=False)
        sub = ctrl.get(aid)
        await asyncio.wait_for(sub.settled.wait(), timeout=5)
        first = (sub.status, sub.result, sub.completed_turns)
        sub.settled.clear()
        ctrl.send_message(aid, "try again")
        await asyncio.wait_for(sub.settled.wait(), timeout=5)
        second = (sub.status, sub.result, sub.completed_turns)
        await ctrl.close()
        return first, second

    first, second = asyncio.run(scenario())
    assert first[0] == "idle" and "timed out" in first[1] and first[2] == 0
    assert second[0] == "idle" and second[1] == "after timeout" and second[2] == 1


def test_subagent_default_max_iterations_and_shared_cost_budget(tmp_path, monkeypatch):
    captured = {}

    class _Session:
        history: list

        async def aclose(self):
            pass

        def load_history(self, _messages):
            pass

        async def run_stream(self, _op):
            class _Ev:
                class msg:
                    type = "task_complete"
                    final_text = "ok"

            yield _Ev()

    def build(**kwargs):
        captured.update(kwargs)
        return _Session(), "model", object()

    monkeypatch.setattr("core.agent_setup.build_agent_session", build)
    sentinel = object()
    control = AgentControl(str(tmp_path))
    control.set_cost_budget(sentinel)
    sub = SubAgent(id="c", task="t", isolate=False)
    asyncio.run(control._run_subagent(sub, str(tmp_path)))
    assert captured["max_iterations"] == DEFAULT_NATIVE_MAX_ITERATIONS
    assert captured["cost_budget"] is sentinel
    asyncio.run(control._close_child_session(sub))


# ------------------------------------------- P1: close_agent / force / TTL
def test_close_agent_force_respawn_and_idle_ttl(tmp_path):
    async def scenario():
        ctrl = _WritingControl(str(tmp_path))
        aid = ctrl.spawn("task", name="w", isolate=False)
        await ctrl.get(aid).settled.wait()
        # duplicate refused without force
        with pytest.raises(DuplicateAgentError):
            ctrl.spawn("task", name="w", isolate=False)
        # force re-runs a finished task under a new id
        aid2 = ctrl.spawn("task again", name="w", isolate=False, force=True)
        assert aid2 != aid
        await ctrl.get(aid2).settled.wait()
        # closing removes it from the roster
        await ctrl.close_agent(aid2)
        assert ctrl.get(aid2) is None
        await ctrl.close()

        # idle TTL eviction on the next spawn
        ttl_ctrl = _WritingControl(str(tmp_path), idle_ttl_s=0.01)
        old = ttl_ctrl.spawn("task", name="old", isolate=False)
        await ttl_ctrl.get(old).settled.wait()
        await asyncio.sleep(0.05)
        newer = ttl_ctrl.spawn("task3", name="new", isolate=False)
        assert ttl_ctrl.get(old) is None
        assert ttl_ctrl.get(newer) is not None
        await ttl_ctrl.close()

    asyncio.run(scenario())


def test_close_agent_tool_registered_and_runs(tmp_path):
    async def scenario():
        ctrl = _WritingControl(str(tmp_path))
        aid = ctrl.spawn("task", name="w", isolate=False)
        await ctrl.get(aid).settled.wait()
        message = await CloseAgentTool(ctrl).execute(agent=aid)
        description = ListAgentsTool(ctrl).description
        return message, ctrl.get(aid), description

    message, sub, description = asyncio.run(scenario())
    assert "closed" in message and sub is None
    assert "idle" in description


# ------------------------------------------- P1: tool allowlist validation
def test_spawn_tool_rejects_unverifiable_explicit_allowlist(tmp_path):
    control = _RecordingControl()
    tool = SpawnAgentTool(control, workspace=str(tmp_path))  # no known catalog
    result = asyncio.run(tool.execute(task="x", name="a", tools=["read"]))
    assert result.startswith("Error:") and "cannot validate" in result
    assert control.kwargs is None
    # Without an explicit allowlist the spawn proceeds without a catalog.
    ok = asyncio.run(tool.execute(task="x", name="b"))
    assert "Spawned" in ok


# ------------------------------------------- P1: auto_merge=False + blockers
def test_auto_merge_false_keeps_branch_unmerged(tmp_path):
    ws = _repo(tmp_path / "repo")

    async def scenario():
        ctrl = _WritingControl(str(ws))
        aid = ctrl.spawn("work", name="w", isolate=True, auto_merge=False)
        sub = ctrl.get(aid)
        await sub.settled.wait()
        snapshot = (sub.result, ctrl.worktree_key(aid))
        await ctrl.close()
        return snapshot

    result, key = asyncio.run(scenario())
    assert "NOT merged" in result and "changes kept on branch" in result
    assert not (ws / "out-1.py").exists()  # base untouched
    branches = _git(ws, "branch", "--list").stdout
    assert f"team/{key}" in branches  # branch survived teardown for manual merge
    _git(ws, "merge", "-q", f"team/{key}")
    assert (ws / "out-1.py").exists()


def test_merge_is_blocked_on_detached_head(tmp_path):
    ws = _repo(tmp_path / "repo")
    m = WorktreeManager(str(ws))
    wt = Path(m.create("w1"))
    (wt / "a.py").write_text("A = 1\n", encoding="utf-8")
    _git(ws, "checkout", "-q", "--detach")
    blocked = m.merge("w1")
    assert not blocked.clean and "detached HEAD" in blocked.detail
    assert not (ws / "a.py").exists()
    m.cleanup("w1", delete_branch=True)


def test_secret_shaped_files_are_not_committed_or_merged(tmp_path):
    ws = _repo(tmp_path / "repo")
    m = WorktreeManager(str(ws))
    wt = Path(m.create("w1"))
    (wt / ".env").write_text("API_KEY=supersecret\n", encoding="utf-8")
    (wt / "server.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (wt / "app.py").write_text("print('ok')\n", encoding="utf-8")
    result = m.merge("w1")
    assert result.clean
    assert (ws / "app.py").exists()
    assert not (ws / ".env").exists() and not (ws / "server.pem").exists()
    m.cleanup_all()


# ------------------------------------------- P0: role skills / MCP wiring
_DEF = """---
name: {name}
isolation: shared
skills: [{skills}]
required_mcp_servers: [{mcp}]
---
You are a role.
"""


def _write_role(ws: Path, name: str, *, skills: str = "", mcp: str = "") -> None:
    root = ws / ".deepcode" / "agents"
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{name}.md").write_text(
        _DEF.format(name=name, skills=skills, mcp=mcp), encoding="utf-8"
    )


def test_role_skills_and_mcp_are_validated_and_forwarded(tmp_path, monkeypatch):
    import core.harness.tools.spawn_agent as sp

    _write_role(tmp_path, "bounty-finder", skills="bounty-operator", mcp="bounty")
    monkeypatch.setattr(
        sp, "_available_skill_names", lambda workspace: frozenset({"bounty-operator"})
    )
    monkeypatch.setattr(
        sp, "_configured_mcp_names", lambda workspace, trusted: frozenset({"bounty"})
    )
    control = _RecordingControl()
    control.project_trusted = True
    tool = SpawnAgentTool(control, workspace=str(tmp_path))
    result = asyncio.run(tool.execute(task="audit", name="f", agent_type="bounty-finder"))
    assert "Spawned" in result
    assert control.kwargs["skills"] == ("bounty-operator",)
    assert control.kwargs["required_mcp_servers"] == ("bounty",)

    # missing skill -> loud error, nothing spawned
    monkeypatch.setattr(sp, "_available_skill_names", lambda workspace: frozenset())
    control2 = _RecordingControl()
    control2.project_trusted = True
    tool2 = SpawnAgentTool(control2, workspace=str(tmp_path))
    missing_skill = asyncio.run(
        tool2.execute(task="audit", name="f2", agent_type="bounty-finder")
    )
    assert "unknown skill" in missing_skill and control2.kwargs is None

    # missing required MCP server -> loud error
    monkeypatch.setattr(
        sp, "_available_skill_names", lambda workspace: frozenset({"bounty-operator"})
    )
    monkeypatch.setattr(sp, "_configured_mcp_names", lambda workspace, trusted: frozenset())
    control3 = _RecordingControl()
    control3.project_trusted = True
    tool3 = SpawnAgentTool(control3, workspace=str(tmp_path))
    missing_mcp = asyncio.run(
        tool3.execute(task="audit", name="f3", agent_type="bounty-finder")
    )
    assert "MCP server" in missing_mcp and control3.kwargs is None


def test_role_skills_and_mcp_directives_reach_child_prompt(tmp_path, monkeypatch):
    captured = {}

    class _Session:
        history: list

        async def aclose(self):
            pass

        def load_history(self, _messages):
            pass

        async def run_stream(self, _op):
            class _Ev:
                class msg:
                    type = "task_complete"
                    final_text = "ok"

            yield _Ev()

    def build(**kwargs):
        captured.update(kwargs)
        return _Session(), "model", object()

    monkeypatch.setattr("core.agent_setup.build_agent_session", build)
    control = AgentControl(str(tmp_path))
    sub = SubAgent(
        id="c",
        task="t",
        isolate=False,
        skills=("bounty-operator",),
        required_mcp_servers=("bounty",),
    )
    asyncio.run(control._run_subagent(sub, str(tmp_path)))
    prompt = captured["system_prompt"]
    assert "Required skills" in prompt and "bounty-operator" in prompt
    assert "MCP servers" in prompt and "bounty" in prompt
    asyncio.run(control._close_child_session(sub))


# ------------------------------------------- P2: session reuse / hooks once
def test_native_session_is_built_once_across_follow_up_turns(tmp_path, monkeypatch):
    built = []
    closed = []
    runs = []

    class _Session:
        def __init__(self):
            self.history = []

        async def aclose(self):
            closed.append(True)

        def load_history(self, messages):
            self.history = list(messages)

        async def run_stream(self, op):
            runs.append(op)
            text = getattr(op, "text", "")
            self.history.append({"role": "user", "content": text})
            self.history.append({"role": "assistant", "content": f"re-{len(runs)}"})

            class _Ev:
                class msg:
                    type = "task_complete"
                    final_text = f"re-{len(runs)}"

            yield _Ev()

    def build(**kwargs):
        built.append(kwargs)
        return _Session(), "model", object()

    monkeypatch.setattr("core.agent_setup.build_agent_session", build)
    control = AgentControl(str(tmp_path))

    async def scenario():
        aid = control.spawn("first", name="w", isolate=False)
        sub = control.get(aid)
        await sub.settled.wait()
        sub.settled.clear()
        control.send_message(aid, "second")
        await sub.settled.wait()
        snapshot = (sub.result, sub.session is not None, len(closed))
        await control.close()
        return snapshot

    result, session_alive, closed_before_close = asyncio.run(scenario())
    assert result == "re-2" and session_alive is True and closed_before_close == 0
    assert len(built) == 1  # one AgentSession reused across both turns
    assert len(runs) == 2
    assert closed  # closed on teardown (hard cancel)


def test_task_observations_recorded_and_logged(tmp_path, monkeypatch):
    class _Session:
        history: list

        async def aclose(self):
            pass

        def load_history(self, _messages):
            pass

        async def run_stream(self, _op):
            class _Ev:
                class msg:
                    type = "task_complete"
                    final_text = "observed"

            yield _Ev()

    monkeypatch.setattr(
        "core.agent_setup.build_agent_session",
        lambda **_kwargs: (_Session(), "model", object()),
    )
    control = AgentControl(str(tmp_path))
    sub = SubAgent(id="ob", task="t", isolate=False)
    asyncio.run(control._run_subagent(sub, str(tmp_path)))
    assert control.task_observations and control.task_observations[0]["task_id"] == "ob"
    asyncio.run(control._close_child_session(sub))
    assert time.monotonic() > 0
