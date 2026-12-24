"""Claude Code plugin format and marketplace compatibility."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.application.errors import (
    ConflictError,
    InvalidArgumentError,
    PluginNotFoundError,
)
from core.application.plugin_service import PluginService
from core.plugins.claude_mcp import load_claude_plugin_mcp
from core.plugins.domain import PluginComponentKind, PluginComponentStatus
from core.plugins.formats.claude_plugin import (
    CLAUDE_PLUGIN_SCHEMA,
    DEFAULT_AGENTS_RESOURCE,
    DEFAULT_COMMANDS_RESOURCE,
    DEFAULT_HOOKS_RESOURCE,
    DEFAULT_MCP_RESOURCE,
    DEFAULT_SKILLS_RESOURCE,
)
from core.plugins.host import LocalPluginHost
from core.plugins.marketplace import (
    LocalMarketplaceRegistry,
    MarketplaceError,
    load_marketplace,
)
from core.plugins.registry import LocalPluginRegistry
from core.plugins.resolver import resolve_plugin
from core.skills.host import SkillWorkspaceRegistry


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _write_claude_plugin(
    root: Path,
    *,
    name: str = "claude-review",
    manifest_extra: dict | None = None,
    mcp_servers: dict | None = None,
) -> Path:
    manifest = {
        "name": name,
        "version": "2.0.0",
        "description": "Claude format review tools",
        "author": {"name": "Example", "email": "dev@example.com"},
        "keywords": ["review", "claude"],
    }
    manifest.update(manifest_extra or {})
    _write_json(root / ".claude-plugin" / "plugin.json", manifest)

    (root / "commands" / "nested").mkdir(parents=True)
    (root / "commands" / "review.md").write_text(
        "Review the current diff.\n", encoding="utf-8"
    )
    (root / "commands" / "nested" / "deep.md").write_text(
        "Deep review.\n", encoding="utf-8"
    )
    (root / "agents").mkdir()
    (root / "agents" / "auditor.md").write_text(
        "---\nname: auditor\ndescription: Audit\n---\nAudit.\n",
        encoding="utf-8",
    )
    skill = root / "skills" / "claude-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: claude-skill\ndescription: Plugin skill\n---\nDo it.\n",
        encoding="utf-8",
    )
    _write_json(
        root / "hooks" / "hooks.json",
        {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [{"type": "command", "command": "echo checked"}],
                    }
                ]
            }
        },
    )
    _write_json(
        root / ".mcp.json",
        {
            "mcpServers": (
                mcp_servers
                if mcp_servers is not None
                else {
                    "local": {
                        "command": "npx",
                        "args": ["-y", "example-mcp"],
                        "env": {"MODE": "strict"},
                    },
                    "remote": {
                        "type": "sse",
                        "url": "https://mcp.example.com/sse",
                        "headers": {"X-Client": "deepcode"},
                    },
                }
            )
        },
    )
    return root


def test_resolver_discovers_claude_plugin_components(tmp_path: Path) -> None:
    root = _write_claude_plugin(tmp_path / "plugin")

    plugin = resolve_plugin(root)

    assert plugin.package.schema == CLAUDE_PLUGIN_SCHEMA
    assert plugin.name == "claude-review"
    assert plugin.package.metadata.version == "2.0.0"
    assert plugin.package.metadata.author_name == "Example"
    assert plugin.manifest_path == root / ".claude-plugin" / "plugin.json"

    commands = plugin.package.component(PluginComponentKind.COMMANDS)
    assert commands is not None
    assert commands.status is PluginComponentStatus.READY
    assert commands.resource is not None
    assert commands.resource.value == DEFAULT_COMMANDS_RESOURCE.value
    assert commands.item_count == 2

    agents = plugin.package.component(PluginComponentKind.AGENTS)
    assert agents is not None and agents.item_count == 1
    assert agents.resource is not None
    assert agents.resource.value == DEFAULT_AGENTS_RESOURCE.value

    skills = plugin.package.component(PluginComponentKind.SKILLS)
    assert skills is not None and skills.item_count == 1
    assert skills.resource is not None
    assert skills.resource.value == DEFAULT_SKILLS_RESOURCE.value

    hooks = plugin.package.component(PluginComponentKind.HOOKS)
    assert hooks is not None and hooks.item_count == 1
    assert hooks.resource is not None
    assert hooks.resource.value == DEFAULT_HOOKS_RESOURCE.value

    mcp = plugin.package.component(PluginComponentKind.MCP)
    assert mcp is not None and mcp.item_count == 2
    assert mcp.resource is not None
    assert mcp.resource.value == DEFAULT_MCP_RESOURCE.value


def test_claude_manifest_custom_component_paths_and_inline_mcp(
    tmp_path: Path,
) -> None:
    root = _write_claude_plugin(
        tmp_path / "plugin",
        manifest_extra={
            "commands": "./prompts/commands",
            "agents": ["./prompts/agents"],
            "hooks": "./config/hooks.json",
            "mcpServers": {
                "inline": {
                    "command": "${CLAUDE_PLUGIN_ROOT}/bin/server",
                    "args": ["--serve"],
                }
            },
        },
    )
    (root / "prompts" / "commands").mkdir(parents=True)
    (root / "prompts" / "commands" / "only.md").write_text("x\n", encoding="utf-8")
    (root / "prompts" / "agents").mkdir(parents=True)
    (root / "prompts" / "agents" / "agent.md").write_text("a\n", encoding="utf-8")
    _write_json(
        root / "config" / "hooks.json",
        {"PostToolUse": [{"hooks": [{"type": "command", "command": "true"}]}]},
    )

    plugin = resolve_plugin(root)

    commands = plugin.package.component(PluginComponentKind.COMMANDS)
    assert commands is not None and commands.item_count == 1
    assert commands.resource is not None
    assert commands.resource.value == "prompts/commands"

    mcp = plugin.package.component(PluginComponentKind.MCP)
    assert mcp is not None and mcp.item_count == 1
    parsed = load_claude_plugin_mcp(root)
    assert parsed.servers[0].name == "inline"
    assert parsed.servers[0].definition.command == "${PLUGIN_ROOT}/bin/server"


def test_invalid_component_path_does_not_disable_plugin(tmp_path: Path) -> None:
    root = _write_claude_plugin(
        tmp_path / "plugin",
        manifest_extra={"commands": "../outside"},
    )

    plugin = resolve_plugin(root)

    commands = plugin.package.component(PluginComponentKind.COMMANDS)
    assert commands is not None
    assert commands.status is PluginComponentStatus.INVALID
    assert commands.diagnostics[0].code == "claude_plugin.invalid_component_path"
    assert plugin.package.component(PluginComponentKind.SKILLS) is not None


def test_host_contributes_claude_plugin_mcp_servers(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    root = _write_claude_plugin(tmp_path / "plugin")
    plugin_registry = LocalPluginRegistry(tmp_path / "registry.json")
    plugin_registry.add(resolve_plugin(root))
    skill_hosts = SkillWorkspaceRegistry()
    host = LocalPluginHost(skill_hosts, registry=plugin_registry, monitor=False)
    try:
        servers = {server.plugin_server_name: server for server in host.mcp_servers(workspace)}
        assert set(servers) == {"local", "remote"}
        assert servers["local"].definition.type == "stdio"
        assert servers["local"].definition.command == "npx"
        assert servers["local"].definition.cwd == "${PLUGIN_ROOT}"
        assert servers["remote"].definition.type == "sse"
        assert servers["remote"].policy_key == "claude-review/remote"
    finally:
        host.close()
        skill_hosts.close()


def test_claude_mcp_placeholders_and_http_warning(tmp_path: Path) -> None:
    root = _write_claude_plugin(
        tmp_path / "plugin",
        mcp_servers={
            "web": {
                "type": "http",
                "url": "http://example.com/mcp",
                "headers": {"X-Token": "${SERVICE_TOKEN}"},
            }
        },
    )

    parsed = load_claude_plugin_mcp(root)

    assert parsed.fatal is False
    assert parsed.servers[0].definition.type == "streamableHttp"
    assert any(
        diagnostic.code == "claude_plugin.insecure_mcp_url"
        for diagnostic in parsed.diagnostics
    )


def test_plugin_agents_join_the_preset_roster(tmp_path: Path, monkeypatch) -> None:
    from core.agent_presets import list_agent_presets

    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    root = _write_claude_plugin(tmp_path / "plugin")
    registry = LocalPluginRegistry()
    registry.add(resolve_plugin(root))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    presets = {preset.id: preset for preset in list_agent_presets(workspace)}

    auditor = presets["auditor"]
    assert auditor.trust == "user"
    assert auditor.broken is None
    assert auditor.snapshot().prompt.strip() == "Audit."


def _write_marketplace(
    root: Path,
    *,
    name: str,
    plugins: list[dict],
) -> Path:
    _write_json(
        root / ".claude-plugin" / "marketplace.json",
        {
            "name": name,
            "owner": {"name": "Example", "email": "dev@example.com"},
            "plugins": plugins,
        },
    )
    return root


def test_marketplace_load_and_registry(tmp_path: Path) -> None:
    plugin_root = _write_claude_plugin(tmp_path / "market" / "plugins" / "review")
    marketplace_root = _write_marketplace(
        tmp_path / "market",
        name="example-market",
        plugins=[
            {
                "name": "claude-review",
                "source": "./plugins/review",
                "description": "Review helpers",
                "version": "2.0.0",
            },
            {
                "name": "remote-only",
                "source": "owner/repo",
            },
        ],
    )

    marketplace = load_marketplace(marketplace_root)
    assert marketplace.name == "example-market"
    assert marketplace.owner == "Example"
    by_name = {entry.name: entry for entry in marketplace.plugins}
    assert by_name["claude-review"].path == plugin_root.resolve()
    assert by_name["remote-only"].path is None
    assert "remote" in (by_name["remote-only"].error or "")

    registry = LocalMarketplaceRegistry(tmp_path / "home" / "marketplaces.json")
    added = registry.add(str(marketplace_root))
    assert added.name == "example-market"
    assert [item.name for item in registry.list()] == ["example-market"]
    with pytest.raises(Exception):
        registry.add(str(marketplace_root))
    removed = registry.remove("example-market")
    assert removed.name == "example-market"
    assert registry.list() == ()


def test_marketplace_rejects_escaping_sources_and_bad_names(
    tmp_path: Path,
) -> None:
    marketplace_root = _write_marketplace(
        tmp_path / "market",
        name="example-market",
        plugins=[
            {"name": "escape", "source": "../outside"},
            {"name": "Bad Name", "source": "./ok"},
        ],
    )
    marketplace = load_marketplace(marketplace_root)
    by_name = {entry.name: entry for entry in marketplace.plugins}
    assert "Bad Name" not in by_name
    assert by_name["escape"].path is None
    assert "relative" in (by_name["escape"].error or "")
    assert len(marketplace.diagnostics) == 1
    assert "skipped marketplace plugin #2" in marketplace.diagnostics[0].lower()

    with pytest.raises(MarketplaceError):
        load_marketplace(tmp_path / "missing")


def test_plugin_service_installs_from_marketplace(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    plugin_root = _write_claude_plugin(tmp_path / "market" / "plugins" / "review")
    marketplace_root = _write_marketplace(
        tmp_path / "market",
        name="example-market",
        plugins=[
            {
                "name": "claude-review",
                "source": "./plugins/review",
                "version": "2.0.0",
            }
        ],
    )

    skill_hosts = SkillWorkspaceRegistry()
    host = LocalPluginHost(
        skill_hosts,
        registry=LocalPluginRegistry(tmp_path / "home" / "registry.json"),
        monitor=False,
    )
    service = PluginService(host)
    try:
        marketplaces = service.add_marketplace(str(marketplace_root))
        assert [item.name for item in marketplaces.marketplaces] == ["example-market"]
        assert marketplaces.marketplaces[0].plugins[0].path == str(
            plugin_root.resolve()
        )

        with pytest.raises(PluginNotFoundError):
            service.install("missing-plugin")
        with pytest.raises(InvalidArgumentError):
            service.install("misnamed", marketplace="missing-market")

        discovery = service.install("claude-review")
        installed = discovery.plugins[0]
        assert installed.name == "claude-review"
        assert installed.status == "active"
        assert installed.schema == CLAUDE_PLUGIN_SCHEMA
        assert {item.kind for item in installed.components} >= {
            "commands",
            "agents",
            "skills",
            "hooks",
            "mcp",
        }

        with pytest.raises(ConflictError):
            service.install("claude-review@example-market")

        assert service.remove_marketplace("example-market").marketplaces == ()
        with pytest.raises(PluginNotFoundError):
            service.remove_marketplace("example-market")
    finally:
        service.close()
        skill_hosts.close()


def test_plugin_service_requires_marketplace_when_ambiguous(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    for index, name in enumerate(("one", "two")):
        root = tmp_path / name
        _write_claude_plugin(root / "plugins" / "review")
        _write_marketplace(
            root,
            name=f"market-{name}",
            plugins=[{"name": "claude-review", "source": "./plugins/review"}],
        )

    skill_hosts = SkillWorkspaceRegistry()
    from core.plugins.registry import LocalPluginRegistry

    host = LocalPluginHost(
        skill_hosts,
        registry=LocalPluginRegistry(tmp_path / "home" / "registry.json"),
        monitor=False,
    )
    service = PluginService(host)
    try:
        service.add_marketplace(str(tmp_path / "one"))
        service.add_marketplace(str(tmp_path / "two"))
        with pytest.raises(InvalidArgumentError):
            service.install("claude-review")
        discovery = service.install("claude-review@market-two")
        assert discovery.plugins[0].name == "claude-review"
    finally:
        service.close()
        skill_hosts.close()
