try:
    from .test_server import (
        _messages,
        _request,
    )
except ImportError:
    from test_server import (
        _messages,
        _request,
    )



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


def test_management_methods_round_trip_real_project_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "deepcode-home"
    workspace = tmp_path / "workspace"
    skill_dir = workspace / ".deepcode" / "skills" / "review"
    skill_dir.mkdir(parents=True)
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: review\n"
        "description: Review a change carefully\n"
        "allowed-tools: read, grep\n"
        "---\n"
        "Report concrete evidence.\n",
        encoding="utf-8",
    )
    hooks_path = workspace / ".deepcode" / "hooks.json"
    hooks_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python3 check.py",
                                    "timeout": 15,
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    home.mkdir()
    (home / "deepcode_config.json").write_text(
        json.dumps(
            {
                "providers": {"openai": {"apiKey": "never-return-this"}},
                "mcpServers": {
                    "demo": {
                        "type": "stdio",
                        "command": "python3",
                        "args": ["server.py", "--token", "mcp-secret"],
                        "credentialEnv": {
                            "API_TOKEN": {"credentialRef": "provider:openrouter"}
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(
        str(workspace),
        trust_state=TrustState.TRUSTED,
    )
    review_id = next(
        skill.id
        for skill in application.skills.list(project.id).skills
        if skill.name == "review"
    )
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "management-test", "version": "1.0"},
            },
        )
        + _request(2, "skills/list", {"projectId": project.id})
        + _request(
            3,
            "skill/read",
            {"projectId": project.id, "name": "review"},
        )
        + _request(4, "hooks/list", {"projectId": project.id})
        + _request(5, "mcp/list", {"projectId": project.id})
        + _request(6, "diagnostics/read", {"projectId": project.id})
        + _request(
            7,
            "settings/update",
            {
                "projectId": project.id,
                "scope": "project",
                "patch": {"security": {"accessPreset": "read_only"}},
            },
        )
        + _request(
            8,
            "mcp/upsert",
            {
                "projectId": project.id,
                "scope": "project",
                "name": "project-tools",
                "server": {"type": "stdio", "command": "python3"},
            },
        )
        + _request(
            9,
            "mcp/remove",
            {
                "projectId": project.id,
                "scope": "project",
                "name": "project-tools",
            },
        )
        + _request(
            10,
            "skills/set-enabled",
            {
                "projectId": project.id,
                "skillId": review_id,
                "scope": "project",
            },
        )
        + _request(
            11,
            "skills/set-enabled",
            {
                "projectId": project.id,
                "skillId": review_id,
                "enabled": False,
                "scope": "project",
            },
        )
        + _request(
            12,
            "skills/set-enabled",
            {
                "projectId": project.id,
                "skillId": review_id,
                "enabled": True,
                "scope": "project",
            },
        )
        + _request(13, "skills/reload", {"projectId": project.id})
        + _request(14, "shutdown", {})
    )
    sink = io.BytesIO()
    try:
        assert AppServer(application).serve(source, sink) == 0
        responses = {
            message["id"]: message["result"]
            for message in _messages(sink)
            if "id" in message and "result" in message
        }
        review_info = next(
            skill for skill in responses[2]["skills"] if skill["name"] == "review"
        )
        assert review_info["originKind"] == "local"
        assert review_info["originLabel"] == "project:deepcode"
        assert review_info["providerKind"] == "local"
        assert review_info["providerId"] == "local"
        assert review_info["configurableScopes"] == ["project", "user"]
        assert "authoringSkillId" in responses[2]
        assert "concrete evidence" in responses[3]["skill"]["instructions"]
        assert any(
            hook["eventName"] == "PreToolUse" and hook["command"] == "python3 check.py"
            for hook in responses[4]["hooks"]
        )
        assert responses[4]["projectHooks"]["status"] == "approved"
        demo = next(
            server for server in responses[5]["servers"] if server["name"] == "demo"
        )
        assert demo["args"][-1] == "••••••"
        assert responses[6]["diagnostics"]["projectPath"] == str(workspace)
        assert responses[7]["settings"]["security"]["accessPreset"] == "read_only"
        assert {server["name"] for server in responses[8]["servers"]} == {
            "demo",
            "project-tools",
        }
        assert "project-tools" not in {
            server["name"] for server in responses[9]["servers"]
        }
        assert "demo" in {server["name"] for server in responses[9]["servers"]}
        messages = {
            message["id"]: message for message in _messages(sink) if "id" in message
        }
        assert messages[10]["error"]["data"]["code"] == "INVALID_REQUEST"
        disabled = next(
            skill for skill in responses[11]["skills"] if skill["id"] == review_id
        )
        assert disabled["status"] == "disabled"
        enabled = next(
            skill for skill in responses[12]["skills"] if skill["id"] == review_id
        )
        assert enabled["status"] == "active"
        assert responses[13]["catalogRevision"].startswith("sha256:")
        serialized = sink.getvalue().decode()
        assert "never-return-this" not in serialized
        assert "mcp-secret" not in serialized
    finally:
        application.close()


def test_mcp_presets_and_real_probe_round_trip_through_app_server(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "deepcode-home"
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "mcp_runtime_server.py"
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "mcp-test", "version": "1.0"},
            },
        )
        + _request(2, "mcp/presets", {})
        + _request(
            3,
            "mcp/preset/add",
            {"presetId": "context7", "enabled": False},
        )
        + _request(
            4,
            "mcp/upsert",
            {
                "scope": "user",
                "name": "fixture",
                "server": {
                    "type": "stdio",
                    "command": sys.executable,
                    "args": [str(fixture)],
                    "enabled": False,
                },
            },
        )
        + _request(5, "mcp/probe", {"name": "fixture"})
        + _request(6, "mcp/list", {})
        + _request(7, "shutdown", {})
    )
    sink = io.BytesIO()

    try:
        assert AppServer(application).serve(source, sink) == 0
        messages = _messages(sink)
        responses = {
            message["id"]: message["result"]
            for message in messages
            if "id" in message and "result" in message
        }
        assert len(responses[2]["presets"]) == 16
        assert responses[2]["sourceRevision"]
        context7 = next(
            server for server in responses[3]["servers"] if server["name"] == "context7"
        )
        assert context7["enabled"] is False
        probe = responses[5]
        assert probe["name"] == "fixture"
        assert probe["ok"] is True
        assert probe["toolCount"] == 3
        assert probe["resourceCount"] == 1
        assert probe["promptCount"] == 1
        fixture_info = next(
            server for server in responses[6]["servers"] if server["name"] == "fixture"
        )
        assert fixture_info["runtimeState"] == "tested"
        assert fixture_info["toolCount"] == 3
        assert any(message.get("method") == "mcp.changed" for message in messages)
    finally:
        application.close()


def test_skill_file_change_invalidates_catalog_and_notifies_client(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    skill_directory = workspace / ".agents" / "skills" / "review"
    skill_directory.mkdir(parents=True)
    skill_file = skill_directory / "SKILL.md"
    skill_file.write_text(
        "---\nname: review\ndescription: First description\n---\n"
        "Use the first workflow.\n",
        encoding="utf-8",
    )
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(
        str(workspace),
        trust_state=TrustState.TRUSTED,
    )
    input_read_fd, input_write_fd = os.pipe()
    output_read_fd, output_write_fd = os.pipe()
    source = os.fdopen(input_read_fd, "rb", buffering=0)
    writer = os.fdopen(input_write_fd, "wb", buffering=0)
    reader = os.fdopen(output_read_fd, "rb", buffering=0)
    sink = os.fdopen(output_write_fd, "wb", buffering=0)
    server_thread = threading.Thread(
        target=AppServer(application).serve,
        args=(source, sink),
        daemon=True,
    )
    server_thread.start()
    try:
        writer.write(
            _request(
                1,
                "initialize",
                {
                    "protocolVersion": "1.0",
                    "clientInfo": {"name": "skill-watch", "version": "1.0"},
                },
            )
        )
        assert _read_until(reader, lambda message: message.get("id") == 1)
        writer.write(_request(2, "skills/list", {"projectId": project.id}))
        initial = _read_until(reader, lambda message: message.get("id") == 2)
        initial_revision = initial["result"]["catalogRevision"]

        skill_file.write_text(
            "---\nname: review\ndescription: Second description\n---\n"
            "Use the second workflow.\n",
            encoding="utf-8",
        )
        changed = _read_until(
            reader,
            lambda message: message.get("method") == "skills.changed",
            timeout=8.0,
        )
        assert changed["params"] == {"projectId": project.id}

        writer.write(_request(3, "skills/list", {"projectId": project.id}))
        refreshed = _read_until(reader, lambda message: message.get("id") == 3)
        review = next(
            skill
            for skill in refreshed["result"]["skills"]
            if skill["name"] == "review"
        )
        assert review["description"] == "Second description"
        assert refreshed["result"]["catalogRevision"] != initial_revision

        writer.write(_request(4, "shutdown", {}))
        assert _read_until(reader, lambda message: message.get("id") == 4)
        server_thread.join(timeout=3)
        assert not server_thread.is_alive()
    finally:
        writer.close()
        reader.close()
        if server_thread.is_alive():
            source.close()
            server_thread.join(timeout=3)


def test_plugin_protocol_registers_and_contributes_skills(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plugin_root = tmp_path / "review-plugin"
    skill = plugin_root / "skills" / "plugin-review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: plugin-review\ndescription: Review from Plugin\n---\n"
        "Review the code.\n",
        encoding="utf-8",
    )
    (plugin_root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": AGENT_PLUGIN_SCHEMA,
                "name": "review-tools",
                "version": "1.0.0",
                "description": "Review tools",
            }
        ),
        encoding="utf-8",
    )
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(
        str(workspace),
        trust_state=TrustState.TRUSTED,
    )
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "plugin-test", "version": "1.0"},
            },
        )
        + _request(2, "skills/list", {"projectId": project.id})
        + _request(3, "plugins/add", {"path": str(plugin_root)})
        + _request(4, "skills/list", {"projectId": project.id})
        + _request(
            5,
            "plugins/set-enabled",
            {"pluginId": "review-tools", "enabled": False},
        )
        + _request(6, "skills/list", {"projectId": project.id})
        + _request(7, "plugins/remove", {"pluginId": "review-tools"})
        + _request(8, "shutdown", {})
    )
    sink = io.BytesIO()

    assert AppServer(application).serve(source, sink) == 0
    messages = _messages(sink)
    responses = {message["id"]: message for message in messages if "id" in message}
    assert responses[3]["result"]["plugins"][0]["status"] == "active"
    added_skill = next(
        skill
        for skill in responses[4]["result"]["skills"]
        if skill["name"] == "plugin-review"
    )
    assert added_skill["providerId"].startswith("plg_")
    assert responses[5]["result"]["plugins"][0]["status"] == "disabled"
    assert all(
        skill["name"] != "plugin-review" for skill in responses[6]["result"]["skills"]
    )
    assert responses[7]["result"]["removed"] is True
    assert plugin_root.is_dir()
    assert any(message.get("method") == "plugins.changed" for message in messages)
    assert any(message.get("method") == "skills.changed" for message in messages)


class _AutomationSession:
    def __init__(self, goal_runtime) -> None:
        self.goal_runtime = goal_runtime

    def load_history(self, _messages) -> None:
        return None

    async def run_stream(self, _op):
        yield Event("1", TurnStarted())
        await self.goal_runtime.request(
            status="complete",
            reason="Scheduled repository work and verification completed.",
        )
        yield Event("2", AgentMessage("scheduled work complete"))
        yield Event("3", TaskComplete("scheduled work complete", "completed"))

    async def aclose(self) -> None:
        return None


class _AutomationFactory:
    def create(self, *, workspace, model, approval_callback, goal_runtime):
        return _AutomationSession(goal_runtime)


def test_json_rpc_automation_lifecycle_uses_a_real_goal_thread(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = DeepCodeApplication.open(
        tmp_path / "state.sqlite3",
        session_factory=_AutomationFactory(),
        run_automation_scheduler=True,
    )
    project = application.projects.add(
        str(workspace),
        trust_state=TrustState.TRUSTED,
    )
    input_read_fd, input_write_fd = os.pipe()
    output_read_fd, output_write_fd = os.pipe()
    source = os.fdopen(input_read_fd, "rb", buffering=0)
    writer = os.fdopen(input_write_fd, "wb", buffering=0)
    reader = os.fdopen(output_read_fd, "rb", buffering=0)
    sink = os.fdopen(output_write_fd, "wb", buffering=0)
    server_thread = threading.Thread(
        target=AppServer(application).serve,
        args=(source, sink),
        daemon=True,
    )
    server_thread.start()
    try:
        writer.write(
            _request(
                1,
                "initialize",
                {
                    "protocolVersion": "1.0",
                    "clientInfo": {
                        "name": "automation-test",
                        "version": "1.0",
                    },
                },
            )
        )
        initialized = _read_until(reader, lambda message: message.get("id") == 1)
        assert "automation/create" in initialized["result"]["capabilities"]["methods"]

        writer.write(
            _request(
                19,
                "automation/create",
                {
                    "projectId": project.id,
                    "name": "Invalid paused manual",
                    "prompt": "This must be rejected",
                    "scheduleKind": "manual",
                    "enabled": False,
                },
            )
        )
        rejected_create = _read_until(
            reader,
            lambda message: message.get("id") == 19,
        )
        assert rejected_create["error"]["data"]["code"] == "INVALID_REQUEST"
        assert (
            "manual automations are always enabled"
            in rejected_create["error"]["message"]
        )

        writer.write(
            _request(
                2,
                "automation/create",
                {
                    "projectId": project.id,
                    "name": "Repository caretaker",
                    "prompt": "Review and maintain the repository",
                    "scheduleKind": "manual",
                },
            )
        )
        created = _read_until(reader, lambda message: message.get("id") == 2)["result"]
        automation_id = created["automation"]["id"]
        thread_id = created["thread"]["id"]
        assert created["thread"]["mode"] == "goal"
        assert created["automation"]["threadId"] == thread_id

        writer.write(
            _request(
                20,
                "automation/update",
                {
                    "automationId": automation_id,
                    "status": "paused",
                },
            )
        )
        rejected_update = _read_until(
            reader,
            lambda message: message.get("id") == 20,
        )
        assert rejected_update["error"]["data"]["code"] == "INVALID_REQUEST"
        assert (
            "manual automations are always enabled"
            in rejected_update["error"]["message"]
        )

        writer.write(_request(3, "automation/list", {"projectId": project.id}))
        inventory = _read_until(reader, lambda message: message.get("id") == 3)[
            "result"
        ]
        assert inventory["executionMode"] == "requires_live_runtime"
        assert inventory["schedulerActive"] is True
        assert inventory["hasMore"] is False
        assert inventory["nextOffset"] is None
        assert inventory["automations"][0]["id"] == automation_id

        writer.write(_request(4, "automation/run", {"automationId": automation_id}))
        execution = _read_until(reader, lambda message: message.get("id") == 4)[
            "result"
        ]
        assert execution["run"]["turnId"] == execution["turn"]["id"]
        _read_until(
            reader,
            lambda message: (
                message.get("method") == "turn.completed"
                and message["params"]["threadId"] == thread_id
            ),
        )

        writer.write(
            _request(
                5,
                "automation/runs",
                {"automationId": automation_id, "limit": 10},
            )
        )
        run_page = _read_until(reader, lambda message: message.get("id") == 5)["result"]
        runs = run_page["runs"]
        assert runs[0]["status"] == "completed"
        assert run_page["hasMore"] is False
        assert run_page["nextOffset"] is None

        writer.write(_request(6, "automation/remove", {"automationId": automation_id}))
        assert _read_until(reader, lambda message: message.get("id") == 6)[
            "result"
        ] == {"removed": True}
        assert application.session_store.get_session(thread_id) is not None

        writer.write(_request(7, "shutdown", {}))
        assert _read_until(reader, lambda message: message.get("id") == 7)[
            "result"
        ] == {"accepted": True}
        server_thread.join(timeout=2)
        assert not server_thread.is_alive()
    finally:
        writer.close()
        source.close()
        sink.close()
        reader.close()


def test_live_event_is_pushed_while_server_waits_for_input(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace))
    input_read_fd, input_write_fd = os.pipe()
    output_read_fd, output_write_fd = os.pipe()
    source = os.fdopen(input_read_fd, "rb", buffering=0)
    input_writer = os.fdopen(input_write_fd, "wb", buffering=0)
    output_reader = os.fdopen(output_read_fd, "rb", buffering=0)
    sink = os.fdopen(output_write_fd, "wb", buffering=0)
    server_thread = threading.Thread(
        target=AppServer(application).serve,
        args=(source, sink),
        daemon=True,
    )
    server_thread.start()
    try:
        input_writer.write(
            _request(
                1,
                "initialize",
                {
                    "protocolVersion": "1.0",
                    "clientInfo": {"name": "pipe-test", "version": "1.0"},
                },
            )
        )
        assert _read_pipe(output_reader)["result"]["protocolVersion"] == "1.0"

        application.threads.start(project.id, title="Background event")
        pushed = _read_pipe(output_reader)
        assert pushed["method"] == "thread.updated"
        assert pushed["params"]["payload"]["thread"]["title"] == "Background event"

        input_writer.write(_request(2, "shutdown", {}))
        assert _read_pipe(output_reader)["result"]["accepted"] is True
        server_thread.join(timeout=2)
        assert not server_thread.is_alive()
    finally:
        input_writer.close()
        source.close()
        sink.close()
        output_reader.close()


def test_stdio_process_reopens_the_same_state(tmp_path: Path, request) -> None:
    from app_server.service_state import ServiceFiles
    from cli.service_cli import start_service, stop_service

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    files = ServiceFiles(tmp_path / "state.sqlite3")
    status = start_service(files, port=0)
    request.addfinalizer(lambda: stop_service(files, timeout=3, cancel_running=True))

    def call(process, request_id, method, params):
        _send(process, request_id, method, params)
        while True:
            message = _read(process)
            if message.get("id") == request_id:
                assert "error" not in message, message
                return message["result"]

    for index in range(2):
        process = _start_server(files.database)
        try:
            info = call(
                process,
                1,
                "initialize",
                {
                    "protocolVersion": "1.0",
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            )
            assert info["serviceInfo"]["instanceId"] == status["instanceId"]
            if index == 0:
                project = call(process, 2, "project/add", {"path": str(workspace)})[
                    "project"
                ]
                thread = call(
                    process,
                    3,
                    "thread/start",
                    {"projectId": project["id"], "title": "Across restart"},
                )["thread"]
            else:
                restored = call(process, 2, "thread/read", {"threadId": thread["id"]})[
                    "thread"
                ]
                assert restored["title"] == "Across restart"
                events = call(process, 3, "event/replay", {"threadId": thread["id"]})[
                    "events"
                ]
                assert [event["sequence"] for event in events] == [1]
            assert call(process, 4, "shutdown", {})["accepted"] is True
            assert process.wait(timeout=5) == 0
            assert files.running()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


class _ApprovalSession:
    def __init__(self, workspace: str, approval_callback) -> None:
        self.workspace = Path(workspace)
        self.approval_callback = approval_callback

    def load_history(self, _messages) -> None:
        pass

    async def run_stream(self, _op):
        yield Event("1", TurnStarted())
        yield Event("2", ToolStarted("rpc-call", "write", "write rpc.txt"))
        approved = await self.approval_callback(
            "write", {"file_path": "rpc.txt", "content": "ok"}, "write access"
        )
        if approved:
            (self.workspace / "rpc.txt").write_text("ok")
        yield Event("3", ToolCompleted("rpc-call", "write", not approved, "ok"))
        yield Event("4", AgentMessage("finished"))
        yield Event("5", TaskComplete("finished", "completed"))

    async def aclose(self) -> None:
        await asyncio.sleep(0)


class _ApprovalFactory:
    def create(self, *, workspace, model, approval_callback):
        return _ApprovalSession(workspace, approval_callback)


def test_json_rpc_turn_approval_and_terminal_replay(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = DeepCodeApplication.open(
        tmp_path / "state.sqlite3", session_factory=_ApprovalFactory()
    )
    project = application.projects.add(str(workspace), trust_state=TrustState.TRUSTED)
    thread = application.threads.start(project.id, title="RPC execution")
    input_read_fd, input_write_fd = os.pipe()
    output_read_fd, output_write_fd = os.pipe()
    source = os.fdopen(input_read_fd, "rb", buffering=0)
    writer = os.fdopen(input_write_fd, "wb", buffering=0)
    reader = os.fdopen(output_read_fd, "rb", buffering=0)
    sink = os.fdopen(output_write_fd, "wb", buffering=0)
    server_thread = threading.Thread(
        target=AppServer(application).serve,
        args=(source, sink),
        daemon=True,
    )
    server_thread.start()
    try:
        writer.write(
            _request(
                1,
                "initialize",
                {
                    "protocolVersion": "1.0",
                    "clientInfo": {"name": "p2-test", "version": "1.0"},
                },
            )
        )
        assert _read_pipe(reader)["id"] == 1

        writer.write(
            _request(
                2,
                "turn/start",
                {
                    "threadId": thread.id,
                    "prompt": "go",
                    "messageId": "server-start-1",
                },
            )
        )
        started = _read_until(reader, lambda message: message.get("id") == 2)
        turn_id = started["result"]["turn"]["id"]
        requested = _read_until(
            reader, lambda message: message.get("method") == "approval.requested"
        )
        approval_id = requested["params"]["payload"]["approval"]["id"]

        writer.write(
            _request(
                3,
                "approval/respond",
                {"approvalId": approval_id, "decision": "approved_once"},
            )
        )
        approved = _read_until(reader, lambda message: message.get("id") == 3)
        assert approved["result"]["approval"]["status"] == "approved_once"
        _read_until(
            reader,
            lambda message: message.get("method") == "turn.completed",
        )

        writer.write(_request(4, "turn/read", {"turnId": turn_id}))
        completed = _read_until(reader, lambda message: message.get("id") == 4)
        assert completed["result"]["turn"]["status"] == "completed"
        assert completed["result"]["approvals"][0]["status"] == "approved_once"
        assert (workspace / "rpc.txt").read_text() == "ok"

        writer.write(_request(5, "shutdown", {}))
        assert _read_until(reader, lambda message: message.get("id") == 5)["result"][
            "accepted"
        ]
        server_thread.join(timeout=2)
        assert not server_thread.is_alive()
    finally:
        writer.close()
        source.close()
        sink.close()
        reader.close()


def _start_server(database: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "app_server", "--database", str(database)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=Path(__file__).resolve().parents[2],
    )


def _send(
    process: subprocess.Popen[str],
    request_id: int,
    method: str,
    params: dict[str, Any],
) -> None:
    assert process.stdin is not None
    process.stdin.write(
        json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        + "\n"
    )
    process.stdin.flush()


def _read(process: subprocess.Popen[str]) -> dict[str, Any]:
    assert process.stdout is not None
    line = process.stdout.readline()
    assert line, _stderr(process)
    return json.loads(line)


def _stderr(process: subprocess.Popen[str]) -> str:
    if process.poll() is None or process.stderr is None:
        return "App Server closed stdout unexpectedly"
    return process.stderr.read()


def _read_pipe(reader) -> dict[str, Any]:
    return read_pipe_message(reader, timeout=2.0)


def _read_until(reader, predicate, *, timeout: float = 3.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            message = read_pipe_message(reader, timeout=remaining)
        except AssertionError:
            break
        if predicate(message):
            return message
    raise AssertionError("timed out waiting for matching App Server message")


def test_directory_list_browses_folders_on_the_service_machine(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    (root / "project").mkdir(parents=True)
    (root / "README.md").write_text("x", encoding="utf-8")
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    initialize = _request(
        1,
        "initialize",
        {"protocolVersion": "1.0", "clientInfo": {"name": "test", "version": "1.0"}},
    )
    source = io.BytesIO(
        initialize
        + _request(2, "directory/list", {"path": str(root)})
        + _request(3, "directory/list", {"path": str(root / "missing")})
        + _request(4, "directory/list", {"path": str(root), "hidden": True})
        + _request(5, "shutdown", {})
    )
    sink = io.BytesIO()
    assert AppServer(application).serve(source, sink) == 0
    responses = {
        message["id"]: message for message in _messages(sink) if "id" in message
    }

    listing = responses[2]["result"]
    assert listing["path"] == str(root.resolve())
    assert listing["parent"] == str(root.resolve().parent)
    assert listing["folders"] == [
        {"name": "project", "path": str(root.resolve() / "project")}
    ]
    assert listing["truncated"] is False
    assert isinstance(listing["home"], str)

    assert responses[3]["error"]["data"]["code"] == "INVALID_REQUEST"
    assert "folder does not exist" in responses[3]["error"]["message"]
    assert "unknown parameter" in responses[4]["error"]["message"]


def test_task_agent_memory_and_workflow_views(tmp_path: Path) -> None:
    from core.application.workflow_dsl import (
        parse_workflow,
        run_state_path,
        run_state_payload,
        write_run_state,
    )
    from core.harness.tasks import TaskStore

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(
        str(workspace),
        trust_state=TrustState.TRUSTED,
    )
    thread = application.threads.start(project.id, title="Views")
    asyncio.run(
        TaskStore(workspace).create(subject="Ship it", description="Do the thing")
    )
    agents = workspace / ".deepcode" / "agents"
    agents.mkdir(parents=True)
    (agents / "reviewer.md").write_text(
        "---\n"
        "name: reviewer\n"
        "description: Reviews code carefully\n"
        "tools: [read, grep]\n"
        "---\n"
        "Be thorough.\n",
        encoding="utf-8",
    )
    memory = workspace / ".deepcode" / "memory"
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_text("# Project memory\n", encoding="utf-8")
    definition = parse_workflow(
        {
            "version": 1,
            "name": "demo",
            "steps": [{"id": "one", "prompt": "hi", "output": "one"}],
        }
    )
    write_run_state(
        run_state_path(workspace, "demo", "run-a"),
        run_state_payload(
            definition=definition,
            run_id="run-a",
            workspace=str(workspace),
            status="running",
            started_at="2026-01-01T00:00:00+00:00",
            inputs={},
            outputs={},
            steps=(),
        ),
    )
    source = io.BytesIO(
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "1.0",
                "clientInfo": {"name": "views-test", "version": "1.0"},
            },
        )
        + _request(2, "tasks/list", {"threadId": thread.id})
        + _request(3, "agents/list", {"threadId": thread.id})
        + _request(4, "memory/list", {"threadId": thread.id})
        + _request(
            5,
            "memory/write",
            {"threadId": thread.id, "name": "notes.md", "text": "remember this"},
        )
        + _request(6, "memory/read", {"threadId": thread.id, "name": "notes.md"})
        + _request(
            7,
            "memory/write",
            {"threadId": thread.id, "name": "../escape.md", "text": "no"},
        )
        + _request(8, "workflow/runs/list", {"threadId": thread.id})
        + _request(9, "process/background-list", {"threadId": thread.id})
        + _request(10, "hooks/list", {"threadId": thread.id})
        + _request(11, "shutdown", {})
    )
    sink = io.BytesIO()

    try:
        assert AppServer(application).serve(source, sink) == 0
        messages = _messages(sink)
        responses = {
            message["id"]: message
            for message in messages
            if "id" in message and "result" in message
        }
        errors = {
            message["id"]: message
            for message in messages
            if "id" in message and "error" in message
        }
        capabilities = responses[1]["result"]["capabilities"]["methods"]
        for method in (
            "tasks/list",
            "agents/list",
            "memory/list",
            "memory/read",
            "memory/write",
            "workflow/runs/list",
            "process/background-list",
        ):
            assert method in capabilities

        tasks = responses[2]["result"]
        assert [task["subject"] for task in tasks["tasks"]] == ["Ship it"]
        assert tasks["tasks"][0]["status"] == "pending"
        assert tasks["path"].endswith("tasks.json")

        review = next(
            definition
            for definition in responses[3]["result"]["definitions"]
            if definition["name"] == "reviewer"
        )
        assert review["tools"] == ["read", "grep"]
        assert review["description"] == "Reviews code carefully"
        assert review["broken"] is None
        assert responses[3]["result"]["runs"] == []

        listed = responses[4]["result"]
        assert "Project memory" in listed["index"]
        assert [item["name"] for item in listed["files"]] == ["MEMORY.md"]

        assert responses[5]["result"]["name"] == "notes.md"
        assert (memory / "notes.md").read_text(encoding="utf-8") == "remember this"
        assert responses[6]["result"]["status"] == "ok"
        assert responses[6]["result"]["text"] == "remember this"
        assert errors[7]["error"]["data"]["code"] == "INVALID_REQUEST"
        assert not (workspace / ".deepcode" / "escape.md").exists()

        runs = responses[8]["result"]["runs"]
        assert [run["runId"] for run in runs] == ["run-a"]
        assert runs[0]["status"] == "running"
        assert runs[0]["path"].endswith("run-a.json")
        assert responses[9]["result"] == {"shells": []}
        hooks_view = responses[10]["result"]
        assert isinstance(hooks_view["hooks"], list)
        assert "projectHooks" in hooks_view
    finally:
        application.close()
