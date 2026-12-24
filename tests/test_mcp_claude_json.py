"""Claude ``.mcp.json`` compatibility for the MCP config resolver."""

from __future__ import annotations

import json
from pathlib import Path

from core.mcp import McpConfigResolver, McpServerSource


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _claude_home(tmp_path: Path, monkeypatch, settings: dict | None = None) -> Path:
    claude = tmp_path / "claude-home"
    claude.mkdir()
    if settings is not None:
        _write(claude / "settings.json", settings)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    return claude


def _workspace(tmp_path: Path, servers: dict) -> tuple[Path, Path]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write(workspace / ".mcp.json", {"mcpServers": servers})
    return workspace, tmp_path / "home" / "deepcode_config.json"


def test_untrusted_project_blocks_dot_mcp_json(tmp_path, monkeypatch):
    _claude_home(tmp_path, monkeypatch, {"enableAllProjectMcpServers": True})
    workspace, user = _workspace(
        tmp_path, {"fs": {"command": "npx", "args": ["server-filesystem"]}}
    )

    plan = McpConfigResolver(user).resolve(workspace, project_trusted=False)

    assert plan.servers == ()
    assert any(".mcp.json" in item and "trusted" in item for item in plan.diagnostics)


def test_trusted_but_unapproved_server_does_not_start(tmp_path, monkeypatch):
    _claude_home(tmp_path, monkeypatch)
    workspace, user = _workspace(
        tmp_path, {"fs": {"command": "npx", "args": ["server-filesystem"]}}
    )

    plan = McpConfigResolver(user).resolve(workspace, project_trusted=True)

    assert plan.servers == ()
    assert any("not approved" in item for item in plan.diagnostics)


def test_unapproved_malformed_entry_does_not_fail_the_plan(tmp_path, monkeypatch):
    # A `.mcp.json` is a proposal; an unreviewed entry must not break sessions
    # even when its fields would fail validation (e.g. an unsupported key).
    _claude_home(tmp_path, monkeypatch)
    workspace, user = _workspace(
        tmp_path, {"broken": {"_comment": "docs", "unsupported": True}}
    )

    plan = McpConfigResolver(user).resolve(workspace, project_trusted=True)

    assert plan.servers == ()
    assert any("'broken' from .mcp.json is not approved" in item for item in plan.diagnostics)


def test_comment_keys_are_ignored(tmp_path, monkeypatch):
    _claude_home(tmp_path, monkeypatch, {"enableAllProjectMcpServers": True})
    workspace, user = _workspace(
        tmp_path,
        {
            "ctx": {
                "_comment": "server docs",
                "command": "npx",
                "args": ["-y", "context-mode"],
                "env": {"_comment": "env docs", "FOO": "bar"},
            }
        },
    )

    plan = McpConfigResolver(user).resolve(workspace, project_trusted=True)

    assert [server.name for server in plan.servers] == ["ctx"]
    definition = plan.servers[0].definition
    assert definition.command == "npx"
    assert definition.env == {"FOO": "bar"}


def test_enable_all_approves_stdio_and_maps_env_refs(tmp_path, monkeypatch):
    _claude_home(tmp_path, monkeypatch, {"enableAllProjectMcpServers": True})
    workspace, user = _workspace(
        tmp_path,
        {
            "fs": {
                "command": "npx",
                "args": ["-y", "server-filesystem", "${WORKSPACE_DIR}"],
                "env": {"TEST_VALUE": "${TEST_VALUE}"},
            }
        },
    )
    monkeypatch.setenv("WORKSPACE_DIR", "/srv/ws")

    plan = McpConfigResolver(user).resolve(workspace, project_trusted=True)

    assert [server.name for server in plan.servers] == ["fs"]
    server = plan.servers[0]
    assert server.source is McpServerSource.PROJECT
    assert server.definition.type == "stdio"
    assert server.definition.args[-1] == "/srv/ws"
    assert server.definition.env_vars == ("TEST_VALUE",)
    assert server.definition.env == {}


def test_named_approval_and_disabled_precedence(tmp_path, monkeypatch):
    _claude_home(
        tmp_path,
        monkeypatch,
        {
            "enabledMcpjsonServers": ["github", "blocked"],
            "disabledMcpjsonServers": ["blocked"],
        },
    )
    workspace, user = _workspace(
        tmp_path,
        {
            "github": {"type": "http", "url": "https://mcp.example.com/mcp"},
            "blocked": {"command": "npx", "args": ["blocked-server"]},
            "other": {"command": "npx", "args": ["other-server"]},
        },
    )

    plan = McpConfigResolver(user).resolve(workspace, project_trusted=True)

    assert [server.name for server in plan.servers] == ["github"]
    assert plan.servers[0].definition.type == "streamableHttp"
    assert any("disabled by disabledMcpjsonServers" in item for item in plan.diagnostics)
    assert any("'other' from .mcp.json is not approved" in item for item in plan.diagnostics)


def test_sse_transport_and_url_env_expansion(tmp_path, monkeypatch):
    _claude_home(
        tmp_path, monkeypatch, {"enabledMcpjsonServers": ["events"]}
    )
    monkeypatch.setenv("MCP_HOST", "mcp.example.com")
    workspace, user = _workspace(
        tmp_path,
        {"events": {"type": "sse", "url": "https://${MCP_HOST}/sse"}},
    )

    plan = McpConfigResolver(user).resolve(workspace, project_trusted=True)

    assert plan.servers[0].definition.type == "sse"
    assert plan.servers[0].definition.url == "https://mcp.example.com/sse"


def test_project_settings_can_approve_only_when_trusted(tmp_path, monkeypatch):
    _claude_home(tmp_path, monkeypatch)
    workspace, user = _workspace(
        tmp_path, {"fs": {"command": "npx", "args": ["server-filesystem"]}}
    )
    _write(
        workspace / ".claude" / "settings.local.json",
        {"enabledMcpjsonServers": ["fs"]},
    )

    blocked = McpConfigResolver(user).resolve(workspace, project_trusted=False)
    assert blocked.servers == ()

    approved = McpConfigResolver(user).resolve(workspace, project_trusted=True)
    assert [server.name for server in approved.servers] == ["fs"]


def test_native_project_config_wins_name_collision(tmp_path, monkeypatch):
    _claude_home(tmp_path, monkeypatch, {"enableAllProjectMcpServers": True})
    workspace, user = _workspace(
        tmp_path, {"shared": {"command": "npx", "args": ["claude-server"]}}
    )
    _write(
        workspace / "deepcode_config.json",
        {"mcpServers": {"shared": {"type": "stdio", "command": "native-command"}}},
    )

    plan = McpConfigResolver(user).resolve(workspace, project_trusted=True)

    assert len(plan.servers) == 1
    assert plan.servers[0].definition.command == "native-command"
    assert any("shadowed" in item for item in plan.diagnostics)


def test_legacy_host_settings_fallback_aliases_and_secret_skip(tmp_path, monkeypatch):
    _claude_home(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    (workspace / ".deepcode").mkdir(parents=True)
    user = tmp_path / "home" / "deepcode_config.json"
    _write(
        user,
        {
            "mcpServers": {
                "bounty": {"command": "native-bounty", "args": []},
            }
        },
    )
    _write(
        workspace / ".deepcode" / "settings.json",
        {
            "mcpServers": {
                # Alias must map to canonical runtime id and lose to native config.
                "bounty-mcp": {"command": "legacy-bounty", "args": []},
                "router-mcp": {"command": "legacy-router", "args": []},
                # Literal credential is skipped, not fatal.
                "bad": {
                    "command": "bad-server",
                    "args": [],
                    "env": {"API_KEY": "literal-secret"},
                },
            }
        },
    )

    plan = McpConfigResolver(user).resolve(workspace, project_trusted=True)

    names = [server.name for server in plan.servers]
    assert names == ["bounty", "router"]
    by_name = {server.name: server for server in plan.servers}
    assert by_name["bounty"].definition.command == "native-bounty"
    assert by_name["router"].definition.command == "legacy-router"
    assert by_name["router"].server_id == "router"
    assert any("'bad' ignored" in item for item in plan.diagnostics)
    # Revision changes when the legacy layer changes.
    _write(
        workspace / ".deepcode" / "settings.json",
        {"mcpServers": {"router": {"command": "legacy-router-2", "args": []}}},
    )
    changed = McpConfigResolver(user).resolve(workspace, project_trusted=True)
    assert changed.revision != plan.revision


def test_legacy_host_settings_require_trusted_workspace(tmp_path, monkeypatch):
    _claude_home(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    (workspace / ".deepcode").mkdir(parents=True)
    user = tmp_path / "home" / "deepcode_config.json"
    _write(
        workspace / ".deepcode" / "settings.json",
        {"mcpServers": {"router": {"command": "legacy-router", "args": []}}},
    )

    plan = McpConfigResolver(user).resolve(workspace, project_trusted=False)

    assert plan.servers == ()
    assert any("settings.json MCP servers are blocked" in d for d in plan.diagnostics)
