"""MCP ``tools/list_changed`` is applied at a Turn boundary (P1-2)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from core.agent_runtime.tools.registry import ToolRegistry
from core.mcp.connection import McpConnection
from core.mcp.models import McpRuntimePlan
from core.mcp.runtime import McpServerRuntimeStatus, McpSessionRuntime


def _notification(method: str) -> SimpleNamespace:
    return SimpleNamespace(root=SimpleNamespace(method=method))


def test_tool_list_notification_marks_the_connection_dirty():
    connection = object.__new__(McpConnection)
    connection._tool_list_revision = 0
    connection._tools_dirty = False
    connection.server = SimpleNamespace(name="fixture")

    asyncio.run(connection._handle_message(_notification("notifications/tools/list_changed")))

    assert connection.tools_dirty is True
    assert connection.tool_list_revision == 1


def test_other_notifications_do_not_mark_tools_dirty():
    connection = object.__new__(McpConnection)
    connection._tool_list_revision = 0
    connection._tools_dirty = False
    connection.server = SimpleNamespace(name="fixture")

    asyncio.run(connection._handle_message(_notification("notifications/resources/list_changed")))

    assert connection.tools_dirty is False
    assert connection.tool_list_revision == 0


def _runtime_with_old_tool(tmp_path):
    registry = ToolRegistry()
    registry.register(SimpleNamespace(name="mcp__s1__old"))
    runtime = McpSessionRuntime(
        McpRuntimePlan(workspace=tmp_path, servers=(), revision="test"),
        registry,
    )
    runtime._statuses["s1"] = McpServerRuntimeStatus(
        "s1", "fixture", "user", "ready", 1, tool_names=("mcp__s1__old",)
    )
    return registry, runtime


def test_refresh_replaces_one_servers_catalog(tmp_path):
    registry, runtime = _runtime_with_old_tool(tmp_path)
    server = SimpleNamespace(
        server_id="s1",
        name="fixture",
        source=SimpleNamespace(value="user"),
    )

    async def refresh():
        connection.tools_dirty = False
        return (SimpleNamespace(name="new"),)

    connection = SimpleNamespace(
        server=server, tools_dirty=True, refresh_tools=refresh
    )
    runtime._connections["s1"] = connection

    def fake_register(connection, definitions, *, used):
        registry.register(SimpleNamespace(name="mcp__s1__new"))
        runtime._statuses["s1"] = McpServerRuntimeStatus(
            "s1", "fixture", "user", "ready", 1, tool_names=("mcp__s1__new",)
        )
        return ["mcp__s1__new"]

    runtime._register_server_tools = fake_register

    assert asyncio.run(runtime.refresh_tools_if_dirty()) is True
    assert not registry.has("mcp__s1__old")
    assert registry.has("mcp__s1__new")
    assert runtime._registered_tools == ("mcp__s1__new",)


def test_failed_refresh_keeps_the_previous_catalog(tmp_path):
    registry, runtime = _runtime_with_old_tool(tmp_path)
    server = SimpleNamespace(
        server_id="s1",
        name="fixture",
        source=SimpleNamespace(value="user"),
    )

    async def refresh():
        return None  # re-list failed; connection stays dirty

    connection = SimpleNamespace(
        server=server, tools_dirty=True, refresh_tools=refresh
    )
    runtime._connections["s1"] = connection

    assert asyncio.run(runtime.refresh_tools_if_dirty()) is False
    assert registry.has("mcp__s1__old")
    assert connection.tools_dirty is True


def test_hung_tool_list_refresh_times_out_and_stays_dirty():
    async def scenario():
        connection = object.__new__(McpConnection)
        connection._tools_dirty = True
        connection._tool_list_revision = 1
        connection._tools = ()
        connection.last_error = ""
        connection._refresh_lock = asyncio.Lock()
        connection._task = SimpleNamespace(done=lambda: False)

        async def hang(cursor=None):
            await asyncio.sleep(30)

        connection._session = SimpleNamespace(list_tools=hang)
        connection.server = SimpleNamespace(
            name="hung",
            definition=SimpleNamespace(
                tool_timeout_seconds=0.05, startup_timeout_seconds=1.0
            ),
        )
        result = await asyncio.wait_for(connection.refresh_tools(), timeout=1)
        assert result is None
        assert connection.tools_dirty is True
        assert "TimeoutError" in connection.last_error

    asyncio.run(scenario())


def test_runtime_refresh_releases_the_global_lock_while_listing(tmp_path):
    registry, runtime = _runtime_with_old_tool(tmp_path)
    server = SimpleNamespace(
        server_id="s1",
        name="fixture",
        source=SimpleNamespace(value="user"),
    )

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def refresh():
            started.set()
            await release.wait()
            return None

        connection = SimpleNamespace(
            server=server, tools_dirty=True, refresh_tools=refresh
        )
        runtime._connections["s1"] = connection
        task = asyncio.create_task(runtime.refresh_tools_if_dirty())
        await asyncio.wait_for(started.wait(), timeout=1)
        # Another runtime operation must acquire the lock while the refresh is
        # still in flight.
        async with runtime._lock:
            pass
        assert not task.done()
        release.set()
        assert await asyncio.wait_for(task, timeout=1) is False
        assert registry.has("mcp__s1__old")

    asyncio.run(scenario())
