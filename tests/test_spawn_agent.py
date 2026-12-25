"""Tests for C2 model-driven delegation — AgentControl + spawn/wait tools.

The LLM sub-agent (``_run_subagent``) is stubbed so we exercise the real
orchestration: non-blocking concurrent spawn, the concurrency limit, the result
mailbox, and isolated-worktree merge-back.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _git_init_repo(path: Path) -> None:
    """Make ``path`` a git repository so isolate=True is allowed."""
    import subprocess

    subprocess.run(
        ["git", "init", "-q"],
        cwd=path,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )

from core.agent_runtime.injections import SubagentMessage
from core.harness.agents.control import (
    AgentControl,
    AgentLimitError,
    DuplicateAgentError,
    SubAgent,
)
from core.harness.tools.spawn_agent import (
    InterruptAgentTool,
    ListAgentsTool,
    SendMessageTool,
    SpawnAgentTool,
    WaitAgentTool,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git required")


class _HeldControl(AgentControl):
    """Sub-agents block on ``release`` so we can inspect them mid-flight."""

    def __init__(self, workspace, **kw):
        super().__init__(workspace, **kw)
        self.release = asyncio.Event()
        self.last_seed = None

    async def _run_subagent(self, sub, workspace):
        self.last_seed = sub.seed_history or None
        await self.release.wait()
        return f"did: {sub.task}"


class _WritingControl(AgentControl):
    """Sub-agent writes a file (to exercise isolate + merge)."""

    async def _run_subagent(self, sub, workspace):
        (Path(workspace) / "feature.py").write_text("VALUE = 1\n")
        return "wrote feature.py"


def test_spawn_is_non_blocking_and_concurrent(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path), max_threads=2)
        a = ctrl.spawn("t1", isolate=False)
        b = ctrl.spawn("t2", isolate=False)
        assert a == "agent-1" and b == "agent-2"
        await asyncio.sleep(0)  # let both tasks reach `release.wait()`
        assert ctrl.active_count() == 2
        # over the limit → refused, not blocked
        with pytest.raises(AgentLimitError):
            ctrl.spawn("t3", isolate=False)
        ctrl.release.set()
        outcome = await ctrl.wait_for_activity(5.0)
        assert "result" in outcome.lower() or "finished" in outcome.lower()
        injections = await ctrl.drain_injections()
        assert len(injections) == 2
        assert all(isinstance(item, SubagentMessage) for item in injections)
        assert all(
            item.target_turn_id.startswith("local-agent-runtime-")
            for item in injections
        )
        assert all("Message Type: RESULT" in item.payload for item in injections)

    asyncio.run(scenario())


def test_application_backed_result_uses_the_active_turn_sink(tmp_path):
    async def scenario():
        active_turn_id: str | None = "turn-parent"
        delivered: list[SubagentMessage] = []

        def target() -> str | None:
            return active_turn_id

        def sink(message: SubagentMessage) -> bool:
            delivered.append(message)
            return True

        ctrl = _HeldControl(
            str(tmp_path),
            active_turn_id_provider=target,
            runtime_input_sink=sink,
        )
        ctrl.spawn("t1", isolate=False)
        await asyncio.sleep(0)
        ctrl.release.set()
        await ctrl.wait_for_activity(5.0)

        assert len(delivered) == 1
        assert delivered[0].target_turn_id == "turn-parent"
        assert await ctrl.drain_injections() == []

        active_turn_id = None
        second_id = ctrl.spawn("t2", isolate=False)
        await ctrl.get(second_id).settled.wait()
        assert len(delivered) == 1
        assert await ctrl.drain_injections() == []

    asyncio.run(scenario())


def test_duplicate_named_subtask_running_or_done_is_refused(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        ctrl.spawn("Create parser.py that splits lines", name="parser", isolate=False)
        await asyncio.sleep(0)  # running
        # RUNNING + reworded task → refused (name is the dedup key)
        with pytest.raises(DuplicateAgentError):
            ctrl.spawn("build the parsing logic module", name="parser", isolate=False)
        assert ctrl.active_count() == 1
        # let it finish → done
        ctrl.release.set()
        await ctrl.get("parser").settled.wait()
        assert ctrl.get("parser").status == "idle"
        # DONE → still refused (re-spawning completed work is the real over-spawn)
        with pytest.raises(DuplicateAgentError):
            ctrl.spawn("redo the parser", name="parser", isolate=False)
        # a different name is fine
        ctrl.spawn("Create lexer.py", name="lexer", isolate=False)
        assert ctrl.get("lexer") is not None

    asyncio.run(scenario())


def test_failed_subtask_can_be_retried(tmp_path):
    class _FailControl(AgentControl):
        async def _run_subagent(self, sub, workspace):
            raise RuntimeError("boom")

    async def scenario():
        ctrl = _FailControl(str(tmp_path))
        aid = ctrl.spawn("do X", name="x", isolate=False)
        await ctrl.get(aid).handle
        assert ctrl.get(aid).status == "failed"
        # a failed subtask may be retried (not refused)
        ctrl.spawn("do X again", name="x", isolate=False)
        assert sum(1 for a in ctrl.all() if a.dedup_key == "x") == 2

    asyncio.run(scenario())


def test_duplicate_task_text_refused_without_name(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        ctrl.spawn("build the parser", isolate=False)  # no name → text key
        await asyncio.sleep(0)
        with pytest.raises(DuplicateAgentError):
            ctrl.spawn("  BUILD   the PARSER ", isolate=False)  # normalized match
        assert ctrl.active_count() == 1

    asyncio.run(scenario())


def test_wait_short_circuits_when_nothing_running(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        return await ctrl.wait_for_activity(5.0)

    assert "no sub-agents" in asyncio.run(scenario()).lower()


def test_isolated_subagent_merges_back(tmp_path):
    ws = tmp_path / "proj"
    ws.mkdir()
    _git_init_repo(ws)

    async def scenario():
        ctrl = _WritingControl(str(ws))
        aid = ctrl.spawn("build feature", isolate=True)
        sub = ctrl.get(aid)
        await sub.settled.wait()  # first turn done; child parks idle
        snapshot = (sub.status, sub.result)
        await ctrl.close()
        return snapshot

    status, result = asyncio.run(scenario())
    assert status == "idle"
    assert "merged cleanly" in result
    assert (ws / "feature.py").read_text() == "VALUE = 1\n"  # landed in the base


def test_close_cancels_running_subagents(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        ctrl.spawn("t1", isolate=False)
        await asyncio.sleep(0)
        assert ctrl.active_count() == 1
        await ctrl.close()
        await asyncio.sleep(0)
        return ctrl.active_count()

    assert asyncio.run(scenario()) == 0


def test_cancel_running_waits_for_child_cleanup(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        agent_id = ctrl.spawn("t1", isolate=False)
        await asyncio.sleep(0)
        handle = ctrl.get(agent_id).handle

        await ctrl.cancel_running()

        assert handle.done()
        assert ctrl.get(agent_id).status == "failed"
        assert ctrl.get(agent_id).result == "cancelled"
        assert ctrl.active_count() == 0

    asyncio.run(scenario())


def test_spawn_tool_reports_limit(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path), max_threads=1)
        tool = SpawnAgentTool(ctrl)
        first = await tool.execute(name="one", task="t1", isolate=False)
        await asyncio.sleep(0)
        second = await tool.execute(name="two", task="t2", isolate=False)
        return first, second

    first, second = asyncio.run(scenario())
    assert "Spawned one" in first
    assert "Error:" in second and "wait_agent" in second


def test_spawn_tool_defaults_to_the_parent_tool_face(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        tool = SpawnAgentTool(ctrl, known_tools=("read", "grep"))
        out = await tool.execute(name="child", task="look around", isolate=False)
        sub = ctrl.get("child")
        names = sub.tool_names if sub is not None else None
        await ctrl.close()
        return out, names

    out, names = asyncio.run(scenario())
    assert "Spawned child" in out
    assert names == ("grep", "read")


def test_spawn_tool_intersects_an_explicit_allowlist(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        tool = SpawnAgentTool(ctrl, known_tools=("read", "grep", "bash"))
        out = await tool.execute(
            name="child",
            task="read only",
            isolate=False,
            tools=["read"],
        )
        sub = ctrl.get("child")
        names = sub.tool_names if sub is not None else None
        await ctrl.close()
        return out, names

    out, names = asyncio.run(scenario())
    assert "Spawned child" in out
    assert names == ("read",)


def test_spawn_tool_rejects_a_tool_outside_the_parent_face(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        tool = SpawnAgentTool(ctrl, known_tools=("read", "grep"))
        out = await tool.execute(
            name="child",
            task="run a command",
            isolate=False,
            tools=["bash"],
        )
        await ctrl.close()
        return out

    out = asyncio.run(scenario())
    assert "Error: unknown tool name(s) bash" in out


def test_wait_tool_returns_outcome(tmp_path):
    ctrl = _HeldControl(str(tmp_path))
    out = asyncio.run(WaitAgentTool(ctrl).execute(timeout_ms=2000))
    assert "no sub-agents" in out.lower()
    assert WaitAgentTool(ctrl).read_only is True


def test_fork_history_filter(tmp_path):
    ctrl = _HeldControl(str(tmp_path))
    history = [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "…", "tool_calls": [{"id": "1"}]},  # drop
        {"role": "tool", "content": "result"},  # drop
        {"role": "assistant", "content": "a1"},  # keep (final answer)
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},  # keep
    ]
    ctrl.set_history_provider(lambda: history)
    assert ctrl._fork_history("none") == []
    assert [m["content"] for m in ctrl._fork_history("all")] == ["u1", "a1", "u2", "a2"]
    assert [m["content"] for m in ctrl._fork_history(1)] == ["u2", "a2"]  # last 1 turn


def test_fork_seed_reaches_subagent(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        ctrl.set_history_provider(
            lambda: [
                {"role": "user", "content": "prior"},
                {"role": "assistant", "content": "ans"},
            ]
        )
        aid = ctrl.spawn("t", isolate=False, fork_turns="all")
        while ctrl.last_seed is None:  # the turn task records it, then blocks
            await asyncio.sleep(0)
        seed = ctrl.last_seed
        ctrl.release.set()
        await ctrl.get(aid).settled.wait()
        return seed

    assert asyncio.run(scenario()) == [
        {"role": "user", "content": "prior"},
        {"role": "assistant", "content": "ans"},
    ]


def test_parse_fork_turns():
    from core.harness.tools.spawn_agent import _parse_fork_turns

    assert _parse_fork_turns(None) == "none"
    assert _parse_fork_turns("all") == "all"
    assert _parse_fork_turns("3") == 3
    assert _parse_fork_turns("0") == "none"
    assert _parse_fork_turns("garbage") == "none"


def test_list_agents_tool(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        ctrl.spawn("build widget", isolate=False)
        await asyncio.sleep(0)
        return await ListAgentsTool(ctrl).execute()

    out = asyncio.run(scenario())
    assert "agent-1" in out and "running" in out and "build widget" in out
    assert asyncio.run(
        ListAgentsTool(_HeldControl(str(tmp_path))).execute()
    ).startswith("No sub-agents")


def test_interrupt_agent_tool(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        aid = ctrl.spawn("t", isolate=False)
        await asyncio.sleep(0)
        assert ctrl.active_count() == 1
        out = await InterruptAgentTool(ctrl).execute(agent=aid)
        await ctrl.get(aid).settled.wait()  # the soft interrupt parks it idle
        return out, ctrl.get(aid).status

    out, status = asyncio.run(scenario())
    assert "interrupt requested" in out
    assert "send_message to redirect" in out
    assert status == "idle"
    # unknown agent is reported, not crashed
    assert "no such agent" in asyncio.run(
        InterruptAgentTool(_HeldControl(str(tmp_path))).execute(agent="nope")
    )


def test_send_message_to_running_and_finished(tmp_path):
    async def scenario():
        ctrl = _HeldControl(str(tmp_path))
        aid = ctrl.spawn("t", isolate=False)
        await asyncio.sleep(0)  # sub-agent is now running (blocked)
        # deliver to a running sub-agent
        out = await SendMessageTool(ctrl).execute(agent=aid, message="use value 42")
        sub = ctrl.get(aid)
        drained_before = list(sub.inbox)
        # its own inbox drainer would inject the message on its next step
        drainer = ctrl._make_inbox_drainer(sub)
        injected = await drainer()
        # let the turn finish: the child parks idle and a follow-up WAKES it
        ctrl.release.set()
        await sub.settled.wait()
        resumed = await SendMessageTool(ctrl).execute(agent=aid, message="more")
        # tear the child down: only then is a send actually refused
        await ctrl.cancel_running()
        finished = await SendMessageTool(ctrl).execute(agent=aid, message="late")
        return out, drained_before, injected, resumed, finished

    out, inbox, injected, resumed, finished = asyncio.run(scenario())
    assert "delivered" in out
    assert "resumes" in resumed
    assert inbox == [("parent:agent-1:1", "use value 42")]
    assert injected == [
        SubagentMessage(
            message_id="parent:agent-1:1",
            target_turn_id="agent-1",
            agent_id="parent",
            payload="use value 42",
        )
    ]
    assert "already finished" in finished


def test_send_message_unknown_and_empty(tmp_path):
    ctrl = _HeldControl(str(tmp_path))
    assert "no such agent" in asyncio.run(
        SendMessageTool(ctrl).execute(agent="nope", message="x")
    )


def test_build_wires_callable_history_provider(tmp_path, monkeypatch):
    # Regression: session.history is a @property (a list), so build_agent_session
    # must wrap it in a callable. Passing the value made fork_turns call a list
    # → "TypeError: 'list' object is not callable" on every forked spawn.
    from core import agent_setup

    profile = type("Profile", (), {"model": "test-model"})()
    monkeypatch.setattr(
        agent_setup,
        "get_workflow_provider",
        lambda **_kwargs: (object(), profile),
    )
    monkeypatch.setattr(
        agent_setup,
        "get_runtime",
        lambda: type("Runtime", (), {"config": object()})(),
    )

    session, _m, _e = agent_setup.build_agent_session(
        workspace=str(tmp_path),
        allow_spawn=True,
    )
    ctrl = session._agent_control
    assert callable(ctrl._history_provider)
    assert ctrl._history_provider() == session.history
    assert isinstance(ctrl._fork_history("all"), list)  # would raise before the fix


@pytest.mark.parametrize(
    ("requested", "expected"),
    [(None, {"read", "bash", "code"}), (["read"], {"read"}), (["glob"], None)],
)
def test_spawn_respects_the_parent_preset_and_late_registered_tools(
    tmp_path, monkeypatch, requested, expected
):
    from types import SimpleNamespace

    from core import agent_setup
    from core.agent_presets import AgentPresetSnapshot
    from core.events import AgentSession, Event, TaskComplete

    profile = SimpleNamespace(model="test-model")
    monkeypatch.setattr(
        agent_setup, "get_workflow_provider", lambda **_: (object(), profile)
    )
    child_tools = []

    async def record_tools(child, _op):
        child_tools.append(set(child.visible_tool_names()))
        yield Event("1", TaskComplete("done", "completed"))

    monkeypatch.setattr(AgentSession, "run_stream", record_tools)

    async def scenario():
        preset = AgentPresetSnapshot(
            id="reader", tools=("read", "bash", "code", "spawn_agent")
        )
        session, _, _ = agent_setup.build_agent_session(
            workspace=str(tmp_path),
            runtime=SimpleNamespace(config=object()),
            allow_spawn=True,
            tool_filter=preset.tool_filter(),
        )
        try:
            args = {"name": "child", "task": "summarize", "isolate": False}
            if requested is not None:
                args["tools"] = requested
            result = await session._tools.execute("spawn_agent", args)
            child = session._agent_control.get("child")
            if expected is None:
                assert child is None
                assert "unknown tool name(s) glob" in result
            else:
                assert child is not None, result
                await asyncio.wait_for(child.settled.wait(), timeout=5)
                assert child_tools == [expected], child.result
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_build_wires_one_atomic_profile_into_engine_tools_and_control(
    tmp_path, monkeypatch
):
    from core import agent_setup
    from core.domain.execution_security import (
        ApprovalPolicy,
        ExecutionAccessPreset,
        ExecutionSecurityProfile,
    )
    from core.harness.permissions import PermissionMode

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
    monkeypatch.setenv("DEEPCODE_SANDBOX", "1")
    security = ExecutionSecurityProfile.for_preset(ExecutionAccessPreset.FULL_ACCESS)

    session, _model, engine = agent_setup.build_agent_session(
        workspace=str(tmp_path),
        allow_spawn=True,
        execution_security_profile=security,
    )

    assert engine.mode is PermissionMode.FULL_AUTO
    assert engine.approval_policy is ApprovalPolicy.NEVER
    assert session._tools.get("bash")._sandbox_enabled is False
    assert session._tools.get("write")._allow_outside_workspace is True
    assert session._tools.get("edit")._allow_outside_workspace is True
    assert session._tools.get("apply_patch")._allow_outside_workspace is True
    assert session._tools.get("code")._sandbox_enabled is False
    assert session._agent_control._execution_security_profile is security


def test_subagent_inherits_parent_permission_and_approval(tmp_path, monkeypatch):
    from core.events import Event, TaskComplete
    from core.harness.permissions import PermissionMode

    captured = {}

    class Session:
        async def aclose(self):
            captured["closed"] = True

        def load_history(self, _messages):
            return None

        async def run_stream(self, _op):
            yield Event("1", TaskComplete("done", "completed"))

    def build(**kwargs):
        captured.update(kwargs)
        return Session(), "model", object()

    monkeypatch.setattr("core.agent_setup.build_agent_session", build)
    approval = object()
    control = AgentControl(
        str(tmp_path),
        permission_mode=PermissionMode.DEFAULT,
        approval_callback=approval,
    )

    sub = SubAgent(id="child", task="task", isolate=False)
    result = asyncio.run(control._run_subagent(sub, str(tmp_path)))

    assert result == "done"
    assert captured["permission_mode_override"] is PermissionMode.DEFAULT
    assert captured["approval_callback"] is approval
    # The session is reused for follow-up turns; it closes on teardown.
    assert "closed" not in captured and sub.session is not None
    asyncio.run(control._close_child_session(sub))
    assert captured["closed"] is True


def test_subagent_inherits_atomic_execution_security_profile(tmp_path, monkeypatch):
    from core.domain.execution_security import (
        ExecutionAccessPreset,
        ExecutionSecurityProfile,
    )
    from core.events import Event, TaskComplete

    captured = {}

    class Session:
        async def aclose(self):
            captured["closed"] = True

        def load_history(self, _messages):
            return None

        async def run_stream(self, _op):
            yield Event("1", TaskComplete("done", "completed"))

    def build(**kwargs):
        captured.update(kwargs)
        return Session(), "model", object()

    monkeypatch.setattr("core.agent_setup.build_agent_session", build)
    profile = ExecutionSecurityProfile.for_preset(ExecutionAccessPreset.FULL_ACCESS)
    approval = object()
    control = AgentControl(
        str(tmp_path),
        execution_security_profile=profile,
        approval_callback=approval,
    )

    sub = SubAgent(id="child", task="task", isolate=False)
    result = asyncio.run(control._run_subagent(sub, str(tmp_path)))

    assert result == "done"
    assert captured["execution_security_profile"] is profile
    assert captured["permission_mode_override"] is None
    assert captured["approval_callback"] is approval
    assert "closed" not in captured and sub.session is not None
    asyncio.run(control._close_child_session(sub))
    assert captured["closed"] is True


def test_subagent_closes_session_when_stream_fails(tmp_path, monkeypatch):
    class Session:
        def __init__(self):
            self.closed = False

        async def run_stream(self, _op):
            if False:  # pragma: no cover - keeps this an async generator
                yield
            raise RuntimeError("stream failed")

        async def aclose(self):
            self.closed = True

    session = Session()
    monkeypatch.setattr(
        "core.agent_setup.build_agent_session",
        lambda **_kwargs: (session, "model", object()),
    )
    control = AgentControl(str(tmp_path))
    sub = SubAgent(id="x", task="task", isolate=False)

    with pytest.raises(RuntimeError, match="stream failed"):
        asyncio.run(control._run_subagent(sub, str(tmp_path)))

    assert session.closed is True


def test_subagent_closes_session_when_cancelled(tmp_path, monkeypatch):
    async def scenario():
        started = asyncio.Event()

        class Session:
            def __init__(self):
                self.closed = False

            async def run_stream(self, _op):
                started.set()
                await asyncio.Event().wait()
                if False:  # pragma: no cover - keeps this an async generator
                    yield

            async def aclose(self):
                self.closed = True

        session = Session()
        monkeypatch.setattr(
            "core.agent_setup.build_agent_session",
            lambda **_kwargs: (session, "model", object()),
        )
        control = AgentControl(str(tmp_path))
        sub = SubAgent(id="x", task="task", isolate=False)
        task = asyncio.create_task(control._run_subagent(sub, str(tmp_path)))
        await started.wait()

        task.cancel()
        outcome = await asyncio.gather(task, return_exceptions=True)

        assert isinstance(outcome[0], asyncio.CancelledError)
        assert session.closed is True

    asyncio.run(scenario())


def test_wiring_and_depth_cap():
    from core.harness.tools import default_coding_tools

    delegation = {
        "spawn_agent",
        "wait_agent",
        "list_agents",
        "interrupt_agent",
        "send_message",
        "close_agent",
    }
    # no control -> no delegation tools (a spawned sub-agent's case)
    assert not (delegation & set(default_coding_tools("/tmp").tool_names))
    # with a control -> all five delegation tools present
    reg = default_coding_tools("/tmp", agent_control=AgentControl("/tmp"))
    assert delegation <= set(reg.tool_names)


def test_shared_workspace_child_writes_through_the_parent_capture(
    tmp_path, monkeypatch
):
    """A non-isolated child writes into the parent workspace, so its file
    tools must feed the parent Turn's checkpoint capture directly."""
    import core.agent_setup as agent_setup

    captured: dict = {}

    class _Session:
        def __init__(self):
            self.history = []

        def load_history(self, messages):
            pass

        async def run_stream(self, op):
            class _Event:
                class msg:
                    type = "task_complete"
                    final_text = "done"

            yield _Event()

        async def aclose(self):
            pass

    def _build(**kwargs):
        captured.update(kwargs)
        return _Session(), "model", object()

    monkeypatch.setattr(agent_setup, "build_agent_session", _build)

    def capture(_path):
        pass

    async def scenario():
        control = AgentControl(str(tmp_path), checkpoint_capture=capture)
        await control._run_subagent(
            SubAgent(id="s", task="task", isolate=False), str(tmp_path)
        )
        await control._run_subagent(
            SubAgent(id="w", task="task", isolate=False), str(tmp_path / "worktree")
        )

    asyncio.run(scenario())
    # The last call ran in a worktree path, so it must NOT forward the parent
    # capture; snapshots taken there could never be restored after cleanup.
    assert captured["checkpoint_capture"] is None

    async def shared_only():
        control = AgentControl(str(tmp_path), checkpoint_capture=capture)
        await control._run_subagent(
            SubAgent(id="s", task="task", isolate=False), str(tmp_path)
        )

    asyncio.run(shared_only())
    assert captured["checkpoint_capture"] is capture


def test_isolated_subagent_writes_land_in_the_parent_checkpoint(tmp_path, monkeypatch):
    """The worktree is transient; undo must snapshot the BASE files the merge
    overwrites, before git writes them."""
    from core.harness import checkpoints

    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    ws = tmp_path / "proj"
    ws.mkdir()
    _git_init_repo(ws)
    (ws / "existing.py").write_text("old\n", encoding="utf-8")

    class _Writes(AgentControl):
        async def _run_subagent(self, sub, workspace):
            (Path(workspace) / "existing.py").write_text("new\n", encoding="utf-8")
            (Path(workspace) / "created.py").write_text("created\n", encoding="utf-8")
            return "wrote two files"

    capture = checkpoints.capture_for("thr_iso", "turn_iso")

    async def scenario():
        ctrl = _Writes(str(ws), checkpoint_capture=capture)
        aid = ctrl.spawn("write files", isolate=True)
        sub = ctrl.get(aid)
        await sub.settled.wait()
        snapshot = (sub.status, sub.result)  # cancel_running would mark it failed
        await ctrl.cancel_running()
        return snapshot

    status, result = asyncio.run(scenario())
    assert status == "idle"
    assert "merged cleanly" in result
    assert (ws / "existing.py").read_text(encoding="utf-8") == "new\n"
    assert (ws / "created.py").exists()

    assert checkpoints.restore("thr_iso", "turn_iso") == 2
    assert (ws / "existing.py").read_text(encoding="utf-8") == "old\n"
    assert not (ws / "created.py").exists()


class _RecordingControl:
    def __init__(self):
        self.kwargs = None

    def spawn(self, task, **kwargs):
        self.kwargs = kwargs
        return "agent-1"


class _NamedTool:
    deferred = False

    def __init__(self, name):
        self.name = name
        self.description = name

    def to_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": self.description, "parameters": {"type": "object", "properties": {}}}}


def test_spawn_agent_known_tools_provider_sees_late_registrations(tmp_path):
    from core.harness.tools import default_coding_tools

    control = _RecordingControl()
    registry = default_coding_tools(str(tmp_path), agent_control=control)
    spawn = registry.get("spawn_agent")
    assert spawn is not None
    assert spawn._known_tool_names()
    # Simulate tools registered after default_coding_tools returned.
    registry.register(_NamedTool("config_read"))
    registry.register(_NamedTool("mcp_demo_echo"))
    result = asyncio.run(
        spawn.execute(
            task="inspect",
            name="n",
            tools=["config_read", "mcp_demo_echo"],
        )
    )
    assert "Spawned agent-1" in result
    assert control.kwargs["tools"] == ["config_read", "mcp_demo_echo"]


def test_definition_disallowed_tools_is_a_deny_filter_not_stale_whitelist(tmp_path):
    from core.harness.tools import default_coding_tools

    root = tmp_path / ".deepcode" / "agents"
    root.mkdir(parents=True)
    (root / "reviewer.md").write_text(
        "---\nname: reviewer\ndisallowed_tools: [bash]\nisolation: shared\n---\nReview.\n",
        encoding="utf-8",
    )
    control = _RecordingControl()
    control.project_trusted = True  # project definitions load only when trusted
    registry = default_coding_tools(str(tmp_path), agent_control=control)
    spawn = registry.get("spawn_agent")
    assert spawn is not None
    registry.register(_NamedTool("mcp_demo_echo"))
    result = asyncio.run(
        spawn.execute(task="review", name="r", agent_type="reviewer")
    )
    assert "Spawned agent-1" in result
    # The child gets the parent's live tool face and the deny list; a tool
    # registered after default_coding_tools is part of that face.
    assert "mcp_demo_echo" in control.kwargs["tools"]
    assert "bash" in control.kwargs["disallowed_tools"]


def test_spawn_clamps_permission_mode_and_records_disallowed(tmp_path):
    from core.harness.permissions import PermissionMode

    async def scenario():
        ctrl = _HeldControl(
            str(tmp_path), permission_mode=PermissionMode.AUTO
        )
        agent_id = ctrl.spawn(
            "t",
            name="clamped",
            isolate=False,
            permission_mode="bypass",
            disallowed_tools=["bash"],
        )
        sub = ctrl.get(agent_id)
        assert sub is not None
        assert sub.permission_mode == "auto"
        assert sub.disallowed_tools == ("bash",)
        ctrl.release.set()
        await sub.settled.wait()
        await ctrl.close()

    asyncio.run(scenario())


def test_isolated_merge_conflict_keeps_summary_and_salvages_work(tmp_path):
    """A conflicting merge must not lose the worker's files or its summary:
    the result reports the conflict AND a durable copy of what it wrote."""
    import subprocess

    ws = tmp_path / "proj"
    ws.mkdir()
    _git_init_repo(ws)
    (ws / "shared.py").write_text("value = 0\n")

    class _ConflictControl(AgentControl):
        def __init__(self, workspace, gate, **kw):
            super().__init__(workspace, **kw)
            self.gate = gate

        async def _run_subagent(self, sub, workspace):
            (Path(workspace) / "shared.py").write_text("value = 2\n")
            await self.gate.wait()
            return "worker's own summary"

    async def scenario():
        gate = asyncio.Event()
        ctrl = _ConflictControl(str(ws), gate)
        aid = ctrl.spawn("edit shared", isolate=True)
        sub = ctrl.get(aid)
        wt_path = Path(ctrl.worktree_path(aid))
        wt_file = wt_path / "shared.py"
        for _ in range(200):
            if wt_file.exists() and wt_file.read_text() == "value = 2\n":
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("worker never wrote its file")
        # The base moves while the worker is still running → conflict at merge.
        (ws / "shared.py").write_text("value = 3\n")
        await asyncio.to_thread(
            subprocess.run,
            ["git", "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qam", "base moved"],
            cwd=ws, check=True, capture_output=True, stdin=subprocess.DEVNULL,
        )
        gate.set()
        await sub.settled.wait()
        snapshot = (sub.status, sub.result)
        await ctrl.cancel_running()
        return aid, wt_path, snapshot

    aid, wt_path, (status, result) = asyncio.run(scenario())
    assert status == "idle"
    assert "NOT merged" in result and "shared.py" in result
    assert "worker's own summary" in result
    assert "worker changes saved to" in result
    assert (ws / "shared.py").read_text() == "value = 3\n"  # base value kept
    salvage = ws / ".deepcode" / "agents" / "salvage" / aid
    assert (salvage / "shared.py").read_text() == "value = 2\n"
    assert not wt_path.exists()


def test_external_isolated_merge_conflict_salvages_work(tmp_path, monkeypatch):
    """The one-shot external backend (codex/claude-code) isolated path keeps
    the worker's files and summary on a conflicting merge too."""
    import subprocess

    from core.harness.agents import external_backend

    ws = tmp_path / "proj"
    ws.mkdir()
    _git_init_repo(ws)
    (ws / "shared.py").write_text("value = 0\n")

    async def fake_run(backend, task, workspace):
        (Path(workspace) / "shared.py").write_text("value = 2\n")
        (ws / "shared.py").write_text("value = 3\n")
        await asyncio.to_thread(
            subprocess.run,
            ["git", "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qam", "base moved"],
            cwd=ws, check=True, capture_output=True, stdin=subprocess.DEVNULL,
        )
        return "external summary"

    monkeypatch.setattr(external_backend, "run_external_subagent", fake_run)
    # The test is about the merge path; the CLI need not be installed here.
    monkeypatch.setattr(external_backend, "resolve_executable", lambda cli: cli.executable)

    async def scenario():
        ctrl = AgentControl(str(ws))
        aid = ctrl.spawn("t", backend="codex", isolate=True)
        sub = ctrl.get(aid)
        await sub.settled.wait()
        snapshot = (sub.status, sub.result)
        wt_path = Path(ctrl.worktree_path(aid))
        await ctrl.close()
        return aid, wt_path, snapshot

    aid, wt_path, (status, result) = asyncio.run(scenario())
    assert status == "done"
    assert "NOT merged" in result and "external summary" in result
    assert "worker changes saved to" in result
    salvage = ws / ".deepcode" / "agents" / "salvage" / aid
    assert (salvage / "shared.py").read_text() == "value = 2\n"
    assert not wt_path.exists()


@pytest.mark.parametrize(
    ("preset", "args", "refusal"),
    [
        pytest.param(
            {},
            {"tools": ["read", "code", "bash_kill"]},
            "'tools' lists bash_kill, code without bash",
            id="code-without-bash",
        ),
        pytest.param(
            {"disallowed_tools": ("bash",)},
            {"backend": "codex"},
            "this Session has no bash tool",
            id="external-agent-without-bash",
        ),
    ],
)
def test_spawn_does_not_hand_out_a_shell_the_parent_or_list_lacks(
    tmp_path, monkeypatch, preset, args, refusal
):
    """A ``code`` program and an external agent both run commands of their own."""
    from types import SimpleNamespace

    from core import agent_setup
    from core.agent_presets import AgentPresetSnapshot

    monkeypatch.setattr(
        agent_setup,
        "get_workflow_provider",
        lambda **_: (object(), SimpleNamespace(model="test-model")),
    )

    async def scenario():
        session, _, _ = agent_setup.build_agent_session(
            workspace=str(tmp_path),
            runtime=SimpleNamespace(config=object()),
            allow_spawn=True,
            tool_filter=AgentPresetSnapshot(id="p", **preset).tool_filter(),
        )
        try:
            result = await session._tools.execute(
                "spawn_agent", {"name": "child", "task": "do it", **args}
            )
            assert refusal in str(result)
            assert session._agent_control.get("child") is None
        finally:
            await session.aclose()

    asyncio.run(scenario())
