from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace

from cli.tui import management
from cli.tui.app import TuiApp


class _Rpc:
    def __init__(self, responses):
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, params):
        self.calls.append((method, dict(params)))
        return self.responses[method](params) if callable(self.responses[method]) else self.responses[method]


class _ServiceClient:
    runtime_mode = "service"
    session_id = "thr_1"
    project = SimpleNamespace(id="proj_1")

    def __init__(self, rpc):
        self.rpc = rpc
        self.llm = SimpleNamespace()

    @property
    def plugins(self):
        return SimpleNamespace()


def _service_app(tmp_path: Path, responses: dict):
    rpc = _Rpc(responses)
    return SimpleNamespace(
        thread_client=_ServiceClient(rpc),
        workspace=str(tmp_path),
        renderer=SimpleNamespace(session_usage={}, session_requests=0),
    ), rpc


def test_memory_listing_and_append_go_through_the_service(tmp_path: Path) -> None:
    app, rpc = _service_app(
        tmp_path,
        {
            "memory/list": {
                "index": "- [notes](notes.md)\n",
                "files": [{"name": "MEMORY.md", "size": 4}],
                "path": str(tmp_path / ".deepcode" / "memory"),
            },
            "memory/write": {"name": "MEMORY.md", "size": 9},
        },
    )
    listing = asyncio.run(management.memory_command(app, ""))
    assert "notes.md" in listing
    assert rpc.calls[0] == ("memory/list", {"threadId": "thr_1"})

    saved = asyncio.run(management.append_memory(app, "remember this"))
    assert saved == "memory saved to MEMORY.md: remember this"
    method, params = rpc.calls[-1]
    assert method == "memory/write"
    assert params == {
        "threadId": "thr_1",
        "name": "MEMORY.md",
        "text": "- remember this\n",
        "append": True,
    }


def test_hooks_add_builds_a_valid_command_handler(tmp_path: Path) -> None:
    inventory = {
        "hooks": [
            {
                "eventName": "PreToolUse",
                "matcher": "Bash",
                "command": "echo guard",
                "source": "user",
                "groupIndex": 0,
            }
        ],
        "warnings": [],
        "truncated": False,
        "projectHooks": {"digest": "", "approvedDigest": "", "status": "none"},
    }
    app, rpc = _service_app(tmp_path, {"hooks/upsert": inventory})
    report = asyncio.run(
        management.hooks_command(
            app, "add PreToolUse echo guard --matcher Bash --timeout 30"
        )
    )
    assert "PreToolUse" in report
    method, params = rpc.calls[-1]
    assert method == "hooks/upsert"
    assert params["event"] == "PreToolUse"
    assert params["matcher"] == "Bash"
    assert params["scope"] == "user"
    assert params["handler"] == {
        "type": "command",
        "command": "echo guard",
        "timeout": 30,
    }


def test_tasks_report_board_and_background_shells(tmp_path: Path) -> None:
    app, _rpc = _service_app(
        tmp_path,
        {
            "tasks/list": {
                "tasks": [
                    {
                        "id": "3",
                        "subject": "write tests",
                        "status": "in_progress",
                        "active_form": "Writing tests",
                    }
                ]
            },
            "process/background-list": {
                "shells": [
                    {
                        "id": "sh_1",
                        "command": "pytest",
                        "status": "exited (code 0)",
                        "running": False,
                        "exitCode": 0,
                    }
                ]
            },
        },
    )
    report = asyncio.run(management.tasks_command(app, ""))
    assert "write tests" in report
    assert "Writing tests" in report
    assert "pytest" in report
    assert "exited (code 0)" in report


def test_background_shell_poll_announces_a_running_to_exited_edge(
    tmp_path: Path,
) -> None:
    app, _rpc = _service_app(
        tmp_path,
        {
            "process/background-list": {
                "shells": [
                    {
                        "id": "sh_1",
                        "command": "pytest",
                        "status": "exited (code 2)",
                        "running": False,
                        "exitCode": 2,
                    }
                ]
            },
        },
    )
    app._shell_running = {"sh_1": True}
    rings: list[dict] = []
    app._ring_completion = lambda *_args, **kwargs: rings.append(kwargs)
    asyncio.run(TuiApp._poll_background_shells(app))
    assert app._shell_running == {"sh_1": False}
    assert rings and rings[0]["status"] == "failed"
    assert "pytest" in rings[0]["body"]


def test_completion_bell_writes_bel_without_a_notify_script(monkeypatch) -> None:
    app = SimpleNamespace(
        reader=SimpleNamespace(interactive=True),
        workspace=".",
        _notify_cache="",
        _launch_notify=lambda _context: None,
        thread_client=SimpleNamespace(session_id="thr_1"),
    )
    stream = io.StringIO()
    monkeypatch.setattr("sys.stdout", stream)
    TuiApp._ring_completion(app, None, status="completed")
    assert "\a" in stream.getvalue()


def _notify_app(workspace: Path, *, trusted: bool):
    return SimpleNamespace(
        workspace=str(workspace),
        thread_client=SimpleNamespace(project_trusted=trusted),
        _notify_cache=None,
        _notify_cache_key=None,
    )


def test_notify_setting_ignores_untrusted_project_file(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("NOTIFY", raising=False)
    workspace = tmp_path / "ws"
    project = workspace / ".deepcode" / "settings.json"
    project.parent.mkdir(parents=True)
    project.write_text(json.dumps({"notify": "echo project"}), encoding="utf-8")
    user = home / ".deepcode" / "settings.json"
    user.parent.mkdir(parents=True)
    user.write_text(json.dumps({"notify": "echo user"}), encoding="utf-8")

    app = _notify_app(workspace, trusted=False)
    assert TuiApp._notify_setting(app) == "echo user"
    app.thread_client.project_trusted = True
    assert TuiApp._notify_setting(app) == "echo project"


def test_notify_setting_cache_invalidates_when_settings_change(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("NOTIFY", raising=False)
    workspace = tmp_path / "ws"
    project = workspace / ".deepcode" / "settings.json"
    project.parent.mkdir(parents=True)
    project.write_text(json.dumps({"notify": "echo first"}), encoding="utf-8")
    app = _notify_app(workspace, trusted=True)
    assert TuiApp._notify_setting(app) == "echo first"
    project.write_text(
        json.dumps({"notify": "echo second-version"}), encoding="utf-8"
    )
    assert TuiApp._notify_setting(app) == "echo second-version"


def test_hash_line_is_a_normal_prompt_not_an_implicit_memory_write(
    monkeypatch,
) -> None:
    async def fail_append(*_args, **_kwargs):
        raise AssertionError("leading '#' must not write MEMORY.md")

    monkeypatch.setattr(management, "append_memory", fail_append)
    sent: list[str] = []
    statuses: list[str] = []
    app = SimpleNamespace(
        workspace=".",
        thread_client=SimpleNamespace(
            runtime_mode="compatibility", project_trusted=False
        ),
        reader=SimpleNamespace(interactive=False),
        _last_send_delivered=False,
        _print_status=statuses.append,
        _respond_to_pending_approval=lambda _text: None,
        send_turn=lambda text: sent.append(text),
    )
    asyncio.run(TuiApp._handle_line(app, "# issue title is not a memory note"))
    assert sent == ["# issue title is not a memory note"]
    assert statuses == []


def test_login_poller_clears_flow_on_runtime_error() -> None:
    statuses: list[str] = []

    class LLM:
        def login_poll(self, flow_id):
            raise RuntimeError("Service request timed out")

    app = SimpleNamespace(
        thread_client=SimpleNamespace(llm=LLM()),
        _login_flow={"flowId": "flow_1", "label": "openai", "status": "pending"},
        _login_task=None,
        _print_status=statuses.append,
    )

    async def scenario():
        management._start_login_poller(app)
        await asyncio.wait_for(app._login_task, timeout=2)
        assert app._login_flow is None
        assert any("timed out" in message for message in statuses)

    asyncio.run(scenario())


class _FakeMcp:
    def __init__(self) -> None:
        self.upserts: list[dict] = []

    def upsert(self, **kwargs):
        self.upserts.append(kwargs)


def test_mcp_add_creates_a_disabled_stdio_server(tmp_path: Path) -> None:
    mcp = _FakeMcp()
    app = SimpleNamespace(
        reader=SimpleNamespace(interactive=False),
        thread_client=SimpleNamespace(project=SimpleNamespace(id="proj_1"), mcp=mcp),
    )
    message = asyncio.run(TuiApp.manage_mcp(app, "add myserver npx -y pkg"))
    assert "myserver" in message
    assert mcp.upserts == [
        {
            "name": "myserver",
            "patch": {
                "type": "stdio",
                "command": "npx",
                "args": ["-y", "pkg"],
                "enabled": False,
            },
            "scope": "project",
            "project_id": "proj_1",
        }
    ]


def test_mcp_add_http_creates_an_oauth_http_server(tmp_path: Path) -> None:
    mcp = _FakeMcp()
    app = SimpleNamespace(
        reader=SimpleNamespace(interactive=False),
        thread_client=SimpleNamespace(project=SimpleNamespace(id="proj_1"), mcp=mcp),
    )
    message = asyncio.run(
        TuiApp.manage_mcp(app, "add-http remote https://example.test/mcp --oauth --user")
    )
    assert "remote" in message and "/mcp login remote" in message
    assert mcp.upserts == [
        {
            "name": "remote",
            "patch": {
                "type": "streamableHttp",
                "url": "https://example.test/mcp",
                "enabled": False,
                "auth": "oauth",
            },
            "scope": "user",
            "project_id": "proj_1",
        }
    ]


def test_append_memory_writes_the_compat_memory_file(tmp_path: Path) -> None:
    app = SimpleNamespace(
        thread_client=SimpleNamespace(runtime_mode="compatibility"),
        workspace=str(tmp_path),
    )
    status = asyncio.run(management.append_memory(app, "offline note"))
    memory_file = tmp_path / ".deepcode" / "memory" / "MEMORY.md"
    assert "offline note" in status
    assert memory_file.read_text(encoding="utf-8") == "- offline note\n"
