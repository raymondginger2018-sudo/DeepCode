try:
    from .test_server_part2 import test_management_methods_round_trip_real_project_state, test_mcp_presets_and_real_probe_round_trip_through_app_server, test_skill_file_change_invalidates_catalog_and_notifies_client, test_plugin_protocol_registers_and_contributes_skills, _AutomationSession, _AutomationFactory, test_json_rpc_automation_lifecycle_uses_a_real_goal_thread, test_live_event_is_pushed_while_server_waits_for_input, test_stdio_process_reopens_the_same_state, _ApprovalSession, _ApprovalFactory, test_json_rpc_turn_approval_and_terminal_replay, _start_server, _send, _read, _stderr, _read_pipe, _read_until, test_directory_list_browses_folders_on_the_service_machine, test_task_agent_memory_and_workflow_views
except ImportError:
    from test_server_part2 import test_management_methods_round_trip_real_project_state, test_mcp_presets_and_real_probe_round_trip_through_app_server, test_skill_file_change_invalidates_catalog_and_notifies_client, test_plugin_protocol_registers_and_contributes_skills, _AutomationSession, _AutomationFactory, test_json_rpc_automation_lifecycle_uses_a_real_goal_thread, test_live_event_is_pushed_while_server_waits_for_input, test_stdio_process_reopens_the_same_state, _ApprovalSession, _ApprovalFactory, test_json_rpc_turn_approval_and_terminal_replay, _start_server, _send, _read, _stderr, _read_pipe, _read_until, test_directory_list_browses_folders_on_the_service_machine, test_task_agent_memory_and_workflow_views  # type: ignore

import asyncio
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app_server.connection import ConnectionState
from app_server.dispatcher import Dispatcher, Params
from app_server.errors import InvalidParams
from app_server.server import AppServer
from core.application import DeepCodeApplication
from core.application.errors import NoActiveTurnError, TurnNotSteerableError
from core.application.event_service import EventBroker
from core.application.goal_extension import (
    GoalContinueDisposition,
    GoalContinueResult,
)
from core.application.views import thread_goal_view
from core.domain import (
    ClientSurface,
    ThreadGoalStatus,
    TrustState,
    Turn,
)
from core.domain.execution_permission import ExecutionPermissionMode
from core.domain.thread_goal import ThreadGoal
from core.events import (
    AgentMessage,
    Event,
    TaskComplete,
    ToolCompleted,
    ToolStarted,
    TurnStarted,
)
from core.plugins.formats.agent_plugins_v1 import AGENT_PLUGIN_SCHEMA
from core.sessions import SessionStore
from tests.app_server.support import read_pipe_message


def _request(request_id: int, method: str, params: dict[str, Any]) -> bytes:
    return (
        json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        ).encode()
        + b"\n"
    )


def _messages(sink: io.BytesIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in sink.getvalue().splitlines()]


def test_server_requires_initialize_and_emits_live_thread_event(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace))
    source = io.BytesIO(
        _request(1, "project/list", {})
        + _request(
            2,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "test", "version": "1.0"},
            },
        )
        + _request(
            3,
            "thread/start",
            {"projectId": project.id, "title": "RPC thread"},
        )
        + _request(4, "shutdown", {})
    )
    sink = io.BytesIO()

    assert AppServer(application).serve(source, sink) == 0
    messages = _messages(sink)
    assert messages[0]["error"]["data"]["code"] == "NOT_INITIALIZED"
    assert messages[1]["result"]["protocolVersion"] == "1.0"
    assert messages[2]["result"]["thread"]["title"] == "RPC thread"
    assert messages[3]["method"] == "thread.updated"
    assert messages[3]["params"]["type"] == "thread.created"
    assert messages[4]["result"] == {"accepted": True}


def test_notification_errors_do_not_produce_responses(tmp_path: Path) -> None:
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    source = io.BytesIO(
        json.dumps({"jsonrpc": "2.0", "method": "unknown", "params": {}}).encode()
        + b"\n"
    )
    sink = io.BytesIO()
    AppServer(application).serve(source, sink)
    assert sink.getvalue() == b""


def test_app_server_uses_explicit_client_surface_without_name_inference() -> None:
    class Turns:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def start(self, thread_id: str, **kwargs):
            self.kwargs = {"thread_id": thread_id, **kwargs}
            return SimpleNamespace(
                turn=Turn(
                    id="turn_000000000000000000000001",
                    thread_id=thread_id,
                    ordinal=1,
                    prompt=str(kwargs["prompt"]),
                ),
                items=(),
                approvals=(),
            )

    turns = Turns()
    connection = ConnectionState(EventBroker())
    dispatcher = Dispatcher(
        SimpleNamespace(turns=turns),
        connection,
    )

    initialized = dispatcher._initialize(
        Params(
            {
                "protocolVersion": "1.0",
                "clientInfo": {
                    "name": "arbitrary-host-name",
                    "version": "1.0",
                    "surface": "desktop",
                },
            }
        )
    )
    dispatcher._turn_start(
        Params(
            {
                "threadId": "thread-1",
                "prompt": "Run it",
                "messageId": "message-1",
            }
        )
    )

    assert initialized["clientInfo"]["surface"] == "desktop"
    assert connection.client_surface is ClientSurface.DESKTOP
    assert turns.kwargs["client_surface"] is ClientSurface.DESKTOP


def test_turn_start_passes_permission_mode_and_rejects_unknown_value() -> None:
    class Turns:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def start(self, thread_id: str, **kwargs):
            self.kwargs = {"thread_id": thread_id, **kwargs}
            return SimpleNamespace(
                turn=Turn(
                    id="turn_000000000000000000000002",
                    thread_id=thread_id,
                    ordinal=1,
                    prompt=str(kwargs["prompt"]),
                ),
                items=(),
                approvals=(),
            )

    turns = Turns()
    dispatcher = Dispatcher(
        SimpleNamespace(turns=turns),
        ConnectionState(EventBroker()),
    )
    dispatcher._turn_start(
        Params(
            {
                "threadId": "thread-1",
                "prompt": "Run it",
                "messageId": "message-1",
                "permissionMode": "bypass",
            }
        )
    )

    assert turns.kwargs["execution_permission_mode"] is ExecutionPermissionMode.BYPASS

    with pytest.raises(InvalidParams, match="permissionMode"):
        dispatcher._turn_start(
            Params(
                {
                    "threadId": "thread-1",
                    "prompt": "Run it",
                    "messageId": "message-1",
                    "permissionMode": "nonsense",
                }
            )
        )


def test_turn_steer_reports_typed_no_active_error_without_implicit_queue(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace))
    thread = application.threads.start(project.id, title="Strict steer")
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "strict-turn-test", "version": "1.0"},
            },
        )
        + _request(
            2,
            "turn/steer",
            {
                "threadId": thread.id,
                "expectedTurnId": "turn_missing",
                "prompt": "Continue with this correction.",
                "messageId": "strict-steer-1",
            },
        )
        + _request(3, "shutdown", {})
    )
    sink = io.BytesIO()

    assert AppServer(application).serve(source, sink) == 0
    responses = {
        message["id"]: message for message in _messages(sink) if "id" in message
    }
    assert responses[2]["error"]["data"]["code"] == "NO_ACTIVE_TURN"
    assert responses[2]["error"]["data"]["retryable"] is True
    assert responses[2]["error"]["data"]["details"]["actualTurnId"] is None
    assert application.turns.active_for_thread(thread.id) is None
    assert application.turns.conversation_count(thread.id) == 0


@pytest.mark.parametrize("boundary_state", ["closing", "closed"])
def test_turn_steer_waits_for_durable_terminal_before_reporting_no_active(
    boundary_state: str,
) -> None:
    class Turns:
        def __init__(self) -> None:
            self.waited_for: str | None = None

        def steer(self, thread_id: str, **kwargs):
            del thread_id, kwargs
            raise TurnNotSteerableError(
                "active Turn input is closed",
                details={"state": boundary_state},
            )

        def wait_until_terminal(self, turn_id: str):
            self.waited_for = turn_id
            return object()

    turns = Turns()
    dispatcher = Dispatcher(
        SimpleNamespace(turns=turns),
        SimpleNamespace(),
    )

    with pytest.raises(NoActiveTurnError) as raised:
        dispatcher._turn_steer(
            Params(
                {
                    "threadId": "thread-1",
                    "expectedTurnId": "turn-1",
                    "prompt": "Continue after finalization.",
                    "messageId": "message-1",
                }
            )
        )

    assert turns.waited_for == "turn-1"
    assert raised.value.details["actualTurnId"] is None


def test_thread_goal_continue_has_one_explicit_typed_rpc() -> None:
    goal = ThreadGoal(
        id="goal_000000000000000000000001",
        thread_id="thread-1",
        objective="Ship",
    )

    class Goals:
        def read_with_outcome(self, thread_id: str):
            assert thread_id == goal.thread_id
            return goal, None

        def read_reviews(self, thread_id: str, current):
            return ()

        def continue_goal(
            self,
            thread_id: str,
            *,
            expected_goal_id: str,
            **_kwargs,
        ):
            assert thread_id == goal.thread_id
            assert expected_goal_id == goal.id
            return GoalContinueResult(
                goal=goal,
                disposition=GoalContinueDisposition.STARTED,
                turn_id="turn_000000000000000000000001",
            )

    dispatcher = Dispatcher(
        SimpleNamespace(goals=Goals()),
        SimpleNamespace(),
    )

    result = dispatcher._thread_goal_continue(
        Params(
            {
                "threadId": goal.thread_id,
                "expectedGoalId": goal.id,
            }
        )
    )

    assert result == {
        "goal": thread_goal_view(goal),
        "outcome": None,
        "reviews": [],
        "disposition": "started",
        "turnId": "turn_000000000000000000000001",
    }


def test_thread_list_and_resume_use_the_shared_session_store(tmp_path: Path) -> None:
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session_a = store.create_session(
        title="From CLI A",
        metadata={"kind": "tui", "workspace": str(workspace_a)},
    )
    store.append_message(session_a.session_id, "user", "question A")
    store.append_message(session_a.session_id, "assistant", "answer A")
    session_b = store.create_session(
        title="From CLI B",
        metadata={"kind": "tui", "workspace": str(workspace_b)},
    )
    store.append_message(session_b.session_id, "user", "question B")
    source_path = store.root / session_a.session_id / "session.jsonl"
    source_before = source_path.read_bytes()

    application = DeepCodeApplication.open(
        tmp_path / "state.sqlite3",
        session_store=store,
    )
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "session-test", "version": "1.0"},
            },
        )
        + _request(2, "thread/list", {"limit": 20})
        + _request(3, "thread/list", {"cwd": str(workspace_a)})
        + _request(4, "thread/resume", {"sessionId": session_a.session_id})
        + _request(5, "shutdown", {})
    )
    sink = io.BytesIO()

    assert AppServer(application).serve(source, sink) == 0
    responses = [message for message in _messages(sink) if "id" in message]
    assert {thread["id"] for thread in responses[1]["result"]["threads"]} == {
        session_a.session_id,
        session_b.session_id,
    }
    assert [thread["id"] for thread in responses[2]["result"]["threads"]] == [
        session_a.session_id
    ]
    assert responses[3]["result"]["thread"]["id"] == session_a.session_id
    assert source_path.read_bytes() == source_before


def test_thread_delete_removes_the_shared_session_through_json_rpc(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SessionStore(tmp_path / "sessions")
    application = DeepCodeApplication.open(
        tmp_path / "state.sqlite3",
        session_store=sessions,
    )
    project = application.projects.add(str(workspace))
    thread = application.threads.start(project.id, title="Delete through Desktop")
    sessions.append_message(thread.id, "user", "temporary history")
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "deletion-test", "version": "1.0"},
            },
        )
        + _request(2, "thread/delete", {"threadId": thread.id})
        + _request(3, "thread/read", {"threadId": thread.id})
        + _request(4, "shutdown", {})
    )
    sink = io.BytesIO()

    try:
        assert AppServer(application).serve(source, sink) == 0
        responses = {
            message["id"]: message for message in _messages(sink) if "id" in message
        }
        assert "thread/delete" in responses[1]["result"]["capabilities"]["methods"]
        assert responses[2]["result"] == {
            "threadId": thread.id,
            "cleanupPending": False,
        }
        assert responses[3]["error"]["data"]["code"] == "THREAD_NOT_FOUND"
        assert sessions.get_session(thread.id) is None
    finally:
        application.close()


def test_thread_goal_protocol_uses_the_canonical_session_ledger(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SessionStore(tmp_path / "sessions")
    application = DeepCodeApplication.open(
        tmp_path / "state.sqlite3",
        session_store=sessions,
    )
    project = application.projects.add(
        str(workspace),
        trust_state=TrustState.TRUSTED,
    )
    thread = application.threads.start(project.id, title="Goal protocol")
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "goal-test", "version": "1.0"},
            },
        )
        + _request(
            2,
            "thread/goal/set",
            {
                "threadId": thread.id,
                "objective": "Implement the feature",
                "tokenBudget": 12_000,
                "start": False,
            },
        )
        + _request(3, "thread/goal/get", {"threadId": thread.id})
        + _request(4, "shutdown", {})
    )
    sink = io.BytesIO()

    assert AppServer(application).serve(source, sink) == 0
    responses = {
        message["id"]: message["result"]
        for message in _messages(sink)
        if "id" in message and "result" in message
    }
    assert responses[2]["goal"]["objective"] == "Implement the feature"
    assert responses[2]["goal"]["tokenBudget"] == 12_000
    assert responses[3]["goal"] == responses[2]["goal"]
    goal_id = responses[2]["goal"]["id"]

    follow_up = io.BytesIO(
        _request(
            5,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "goal-test", "version": "1.0"},
            },
        )
        + _request(
            6,
            "thread/goal/pause",
            {"threadId": thread.id, "expectedGoalId": goal_id},
        )
        + _request(
            7,
            "thread/goal/clear",
            {"threadId": thread.id, "expectedGoalId": goal_id},
        )
        + _request(8, "shutdown", {})
    )
    follow_up_sink = io.BytesIO()
    assert AppServer(application).serve(follow_up, follow_up_sink) == 0
    follow_up_responses = {
        message["id"]: message["result"]
        for message in _messages(follow_up_sink)
        if "id" in message and "result" in message
    }
    assert follow_up_responses[6]["goal"]["status"] == "paused"
    assert follow_up_responses[7] == {"goal": None, "outcome": None}
    assert (sessions.root / thread.id / "goal.jsonl").exists()


class _HeldGoalSession:
    """A Goal Turn that stays running until its test lets it go."""

    def __init__(self, release: threading.Event) -> None:
        self.release = release

    def load_history(self, _messages) -> None:
        return None

    async def run_stream(self, _op):
        yield Event("1", TurnStarted())
        while not self.release.is_set():
            await asyncio.sleep(0.005)
        yield Event("2", TaskComplete(None, "interrupted"))

    async def aclose(self) -> None:
        return None


class _HeldGoalFactory:
    def __init__(self) -> None:
        self.release = threading.Event()

    def create(self, *, workspace, model, approval_callback, goal_runtime=None):
        return _HeldGoalSession(self.release)


def test_thread_goal_protocol_edits_and_resumes_the_same_identity(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # Resuming starts the Goal's next Turn. Held, it can't settle (and, with
    # no model configured here, block the Goal) before the replies are read.
    factory = _HeldGoalFactory()
    application = DeepCodeApplication.open(
        tmp_path / "state.sqlite3", session_factory=factory
    )
    try:
        project = application.projects.add(
            str(workspace),
            trust_state=TrustState.TRUSTED,
        )
        thread = application.threads.start(project.id, title="Reopen Goal")
        created = application.goals.create(
            thread.id,
            objective="Ship version one",
            start=False,
        )
        completed = application.thread_goal_store.update(
            thread.id,
            expected_goal_id=created.id,
            transform=lambda current: current.agent_transition(
                ThreadGoalStatus.COMPLETE
            ),
            reason="Version one is complete.",
            source="agent",
        )
        source = io.BytesIO(
            _request(
                1,
                "initialize",
                {
                    "protocolVersion": "1.0",
                    "clientInfo": {"name": "reopen-test", "version": "1.0"},
                },
            )
            + _request(
                2,
                "thread/goal/set",
                {
                    "threadId": thread.id,
                    "objective": "Ship version two",
                    "expectedGoalId": completed.id,
                    "start": False,
                },
            )
            + _request(
                3,
                "thread/goal/resume",
                {"threadId": thread.id, "expectedGoalId": completed.id},
            )
            + _request(4, "thread/goal/get", {"threadId": thread.id})
            + _request(5, "shutdown", {})
        )
        sink = io.BytesIO()

        assert AppServer(application).serve(source, sink) == 0
        responses = {
            message["id"]: message["result"]
            for message in _messages(sink)
            if "id" in message and "result" in message
        }
        edited = responses[2]["goal"]
        assert edited["id"] == created.id
        assert edited["status"] == ThreadGoalStatus.COMPLETE.value
        assert edited["objective"] == "Ship version two"
        assert responses[2]["outcome"]["status"] == "complete"
        assert responses[2]["outcome"]["reason"] == "Version one is complete."
        assert responses[3]["goal"]["id"] == created.id
        assert responses[3]["goal"]["status"] == ThreadGoalStatus.ACTIVE.value
        assert responses[3]["outcome"] is None
        assert responses[4]["goal"] == responses[3]["goal"]
        assert responses[4]["outcome"] is None
    finally:
        factory.release.set()
        application.close()


def test_thread_goal_get_reads_the_goal_and_its_outcome_together(
    tmp_path: Path, monkeypatch
) -> None:
    # A Turn settling while the response is built must not pair the Goal as
    # it was with the outcome that Turn just recorded.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    try:
        project = application.projects.add(
            str(workspace), trust_state=TrustState.TRUSTED
        )
        thread = application.threads.start(project.id, title="Torn read")
        goal = application.goals.create(thread.id, objective="Ship", start=False)
        store = application.thread_goal_store
        read_record = store.read_record

        def read_then_settle(thread_id: str):
            record = read_record(thread_id)
            monkeypatch.setattr(store, "read_record", read_record)
            store.update(
                thread_id,
                expected_goal_id=goal.id,
                transform=lambda current: current.agent_transition(
                    ThreadGoalStatus.COMPLETE
                ),
                reason="Shipped.",
                source="agent",
            )
            return record

        monkeypatch.setattr(store, "read_record", read_then_settle)
        result = Dispatcher(application, SimpleNamespace())._thread_goal_get(
            Params({"threadId": thread.id})
        )

        assert result["goal"]["status"] == ThreadGoalStatus.ACTIVE.value
        assert result["outcome"] is None
    finally:
        application.close()


def test_thread_goal_get_judges_settlement_by_the_outcome_it_reports(
    tmp_path: Path, monkeypatch
) -> None:
    # A Goal completed by a Turn still running is not settled, even if the
    # Goal is reopened while the reply is built.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    factory = _HeldGoalFactory()
    application = DeepCodeApplication.open(
        tmp_path / "state.sqlite3", session_factory=factory
    )
    try:
        project = application.projects.add(
            str(workspace), trust_state=TrustState.TRUSTED
        )
        thread = application.threads.start(project.id, title="Settled read")
        goal = application.goals.create(thread.id, objective="Ship", start=True)
        deadline = time.monotonic() + 5
        while (deciding := application.turns.active_for_thread(thread.id)) is None:
            assert time.monotonic() < deadline, "the Goal's Turn never started"
            time.sleep(0.01)
        store = application.thread_goal_store
        store.update(
            thread.id,
            expected_goal_id=goal.id,
            transform=lambda current: current.agent_transition(
                ThreadGoalStatus.COMPLETE
            ),
            reason="Shipped.",
            source="agent",
            turn_id=deciding.id,
        )
        read_record = store.read_record

        def read_then_reopen(thread_id: str):
            record = read_record(thread_id)
            monkeypatch.setattr(store, "read_record", read_record)
            store.update(
                thread_id,
                expected_goal_id=goal.id,
                transform=lambda current: current.user_transition(
                    ThreadGoalStatus.ACTIVE
                ),
                reason="resumed by user",
                source="user",
            )
            return record

        monkeypatch.setattr(store, "read_record", read_then_reopen)
        result = Dispatcher(application, SimpleNamespace())._thread_goal_get(
            Params({"threadId": thread.id})
        )

        assert result["goal"]["status"] == ThreadGoalStatus.COMPLETE.value
        assert result["outcome"]["decidedByTurnId"] == deciding.id
        assert result["executionSettled"] is False
    finally:
        factory.release.set()
        application.close()


def test_settings_and_thread_model_are_real_shared_configuration(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "deepcode-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace))
    thread = application.threads.start(project.id, title="Model selection")
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "settings-test", "version": "1.0"},
            },
        )
        + _request(2, "settings/read", {})
        + _request(
            3,
            "settings/update",
            {"patch": {"security": {"permissionMode": "plan"}}},
        )
        + _request(
            4,
            "thread/model",
            {"threadId": thread.id, "model": "gpt-5-mini"},
        )
        + _request(5, "shutdown", {})
    )
    sink = io.BytesIO()

    assert AppServer(application).serve(source, sink) == 0
    responses = {
        message["id"]: message
        for message in _messages(sink)
        if "id" in message and "result" in message
    }
    assert responses[2]["result"]["settings"]["permissionModeExplicit"] is False
    assert responses[3]["result"]["settings"]["security"]["permissionMode"] == "plan"
    assert responses[3]["result"]["settings"]["permissionModeExplicit"] is True
    assert responses[4]["result"]["thread"]["model"] == "gpt-5-mini"

    persisted = json.loads((home / "deepcode_config.json").read_text())
    assert persisted["security"]["permissionMode"] == "plan"
    canonical = application.session_store.get_session(thread.id)
    assert canonical is not None
    assert canonical.metadata["model"] == "gpt-5-mini"


def test_session_access_rpc_requires_full_access_acknowledgement_and_persists(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace))
    thread = application.threads.start(project.id, title="Session access")
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "permission-test", "version": "1.0"},
            },
        )
        + _request(
            2,
            "thread/permission/update",
            {"threadId": thread.id, "accessPreset": "read_only"},
        )
        + _request(
            3,
            "thread/permission/update",
            {"threadId": thread.id, "accessPreset": "full_access"},
        )
        + _request(
            4,
            "thread/permission/update",
            {
                "threadId": thread.id,
                "accessPreset": "full_access",
                "riskAcknowledged": True,
            },
        )
        + _request(
            5,
            "thread/permission/update",
            {"threadId": thread.id, "accessPreset": None},
        )
        + _request(
            6,
            "thread/permission/update",
            {"threadId": thread.id, "accessPreset": "unsafe"},
        )
        + _request(7, "shutdown", {})
    )
    sink = io.BytesIO()

    try:
        assert AppServer(application).serve(source, sink) == 0
        responses = {
            message["id"]: message for message in _messages(sink) if "id" in message
        }
        assert responses[2]["result"]["thread"]["accessPresetOverride"] == ("read_only")
        assert responses[3]["error"]["code"] == -32602
        assert "riskAcknowledged must be true" in responses[3]["error"]["message"]
        assert responses[4]["result"]["thread"]["accessPresetOverride"] == (
            "full_access"
        )
        assert responses[5]["result"]["thread"]["accessPresetOverride"] is None
        assert responses[6]["error"]["code"] == -32602
        assert "accessPreset must be ask" in responses[6]["error"]["message"]

        persisted = application.threads.read(thread.id)
        assert persisted.access_preset_override is None
        canonical = application.session_store.get_session(thread.id)
        assert canonical is not None
        assert canonical.metadata["access_preset_override"] is None
    finally:
        application.close()


def test_settings_full_access_default_requires_acknowledgement(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "deepcode-home"
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "permission-test", "version": "1.0"},
            },
        )
        + _request(
            2,
            "settings/update",
            {"patch": {"security": {"accessPreset": "full_access"}}},
        )
        + _request(
            3,
            "settings/update",
            {
                "patch": {"security": {"accessPreset": "full_access"}},
                "riskAcknowledged": True,
            },
        )
        + _request(4, "shutdown", {})
    )
    sink = io.BytesIO()

    try:
        assert AppServer(application).serve(source, sink) == 0
        responses = {
            message["id"]: message for message in _messages(sink) if "id" in message
        }
        assert responses[2]["error"]["code"] == -32602
        assert "riskAcknowledged must be true" in responses[2]["error"]["message"]
        assert responses[3]["result"]["settings"]["userAccessPreset"] == "full_access"
        persisted = json.loads((home / "deepcode_config.json").read_text())
        assert persisted["security"]["accessPreset"] == "full_access"
    finally:
        application.close()


def test_connection_and_model_protocol_is_shared_secret_safe_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "deepcode-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace))
    thread = application.threads.start(project.id, title="Connection selection")
    secret = "rpc-secret-that-must-not-be-returned"
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "connection-test", "version": "1.0"},
            },
        )
        + _request(
            2,
            "provider/upsert",
            {
                "connection": {
                    "id": "router-rpc",
                    "label": "Router RPC",
                    "template": "openrouter",
                    "apiKey": secret,
                    "modelCatalog": "manual",
                    "manualModels": ["moonshotai/kimi-k3"],
                }
            },
        )
        + _request(3, "provider/list", {})
        + _request(
            4,
            "model/list",
            {"connectionId": "router-rpc", "refresh": True},
        )
        + _request(
            5,
            "provider/test",
            {"connectionId": "router-rpc", "projectId": project.id},
        )
        + _request(
            6,
            "thread/execution/update",
            {
                "threadId": thread.id,
                "connectionId": "router-rpc",
                "model": "moonshotai/kimi-k3",
                "reasoningEffort": "high",
                "contextWindow": 64_000,
            },
        )
        + _request(
            7,
            "thread/execution/update",
            {
                "threadId": thread.id,
                "connectionId": "router-rpc",
                "model": "moonshotai/kimi-k3",
                "reasoningEffort": "high",
            },
        )
        + _request(
            8,
            "thread/execution/update",
            {
                "threadId": thread.id,
                "connectionId": "router-rpc",
                "model": "moonshotai/kimi-k3",
                "reasoningEffort": "high",
                "contextWindow": None,
            },
        )
        + _request(9, "provider/remove", {"connectionId": "router-rpc"})
        + _request(10, "shutdown", {})
    )
    sink = io.BytesIO()

    assert AppServer(application).serve(source, sink) == 0
    assert secret.encode() not in sink.getvalue()
    responses = {
        message["id"]: message["result"]
        for message in _messages(sink)
        if "id" in message and "result" in message
    }
    upserted = next(
        connection
        for connection in responses[2]["connections"]
        if connection["id"] == "router-rpc"
    )
    assert upserted["configured"] is True
    assert upserted["credentialSource"] == "credential_store"
    assert (
        next(
            connection
            for connection in responses[3]["connections"]
            if connection["id"] == "router-rpc"
        )
        == upserted
    )
    assert [model["id"] for model in responses[4]["models"]] == ["moonshotai/kimi-k3"]
    assert responses[4]["models"][0]["reasoning"]["supportedEfforts"] == [
        "low",
        "high",
        "max",
    ]
    assert responses[4]["source"] == "manual"
    assert responses[5]["status"] == "limited"
    assert [stage["status"] for stage in responses[5]["stages"]] == [
        "passed",
        "skipped",
        "not_run",
    ]
    assert responses[6]["thread"]["connectionId"] == "router-rpc"
    assert responses[6]["thread"]["model"] == "moonshotai/kimi-k3"
    assert responses[6]["thread"]["reasoningEffort"] == "high"
    assert responses[6]["thread"]["contextWindow"] == 64_000
    assert responses[7]["thread"]["contextWindow"] == 64_000
    assert responses[8]["thread"]["contextWindow"] is None
    assert responses[9]["removed"] is True

    persisted = json.loads((home / "deepcode_config.json").read_text())
    assert secret not in json.dumps(persisted)
    assert "router-rpc" not in persisted.get("providers", {}).get("profiles", {})
    canonical = application.session_store.get_session(thread.id)
    assert canonical is not None
    assert canonical.metadata["connection_id"] == "router-rpc"
    assert canonical.metadata["model"] == "moonshotai/kimi-k3"
    assert canonical.metadata["reasoning_effort"] == "high"
    assert canonical.metadata["context_window"] is None

import sys as _sys
for _mname, _mod in list(_sys.modules.items()):
    if _mname == __name__ or _mname.startswith(__name__ + "_part"):
        for _k, _v in list(globals().items()):
            if _k not in _mod.__dict__:
                _mod.__dict__[_k] = _v
