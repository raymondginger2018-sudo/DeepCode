"""Resolve independently-authored MCP configuration layers without deep merging."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from core.mcp.models import (
    McpConfigurationError,
    McpRuntimePlan,
    McpServerDefinition,
    McpServerPolicyOverlay,
    McpServerSource,
    ResolvedMcpServer,
    validate_no_literal_secrets,
    validate_server_name,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from core.harness.claude_settings import ClaudeMcpServerApproval

_CONFIG_FILENAME = "deepcode_config.json"
_CLAUDE_MCP_FILENAME = ".mcp.json"
_MAX_CONFIG_BYTES = 4 * 1024 * 1024
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_HOST_SETTINGS_FILENAME = ".deepcode/settings.json"
# Legacy host-settings aliases -> canonical runtime server ids. Legacy entries
# are a lower-precedence compatibility fallback: they fill gaps but never
# override a native runtime definition with the same logical server.
_SERVER_ALIASES = {
    "bounty-mcp": "bounty",
    "deepcode-agent-sdk": "agent-sdk",
    "deepcode-cerebellum": "cerebellum",
    "router-mcp": "router",
    "verifier-mcp": "verifier",
    "fetch": "safe-fetch",
}


def _canonical_server_id(name: str) -> str:
    clean = name.strip()
    return _SERVER_ALIASES.get(clean.lower(), clean)


def _strip_comment_keys(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: _strip_comment_keys(item)
            for key, item in value.items()
            if not str(key).startswith("//") and key != "_comment"
        }
    if isinstance(value, list):
        return [_strip_comment_keys(item) for item in value]
    return value



class McpConfigResolver:
    """Build one immutable MCP plan for a workspace.

    A server entry is atomic at each authority boundary. Project entries may
    replace a same-named user entry only after the caller supplies an explicit
    trust decision; executable fields are never deep-merged across layers.
    """

    def __init__(self, user_config_path: str | Path | None = None) -> None:
        if user_config_path is None:
            configured_home = os.environ.get("DEEPCODE_HOME")
            home = (
                Path(configured_home).expanduser()
                if configured_home
                else Path.home() / ".deepcode"
            )
            user_config_path = home / _CONFIG_FILENAME
        self.user_config_path = (
            Path(user_config_path).expanduser().resolve(strict=False)
        )

    def resolve(
        self,
        workspace: str | Path,
        *,
        project_trusted: bool,
        plugin_servers: Iterable[ResolvedMcpServer] = (),
        include_disabled: bool = False,
    ) -> McpRuntimePlan:
        # Imported lazily: ``core.harness`` initialization reaches back into
        # ``core.mcp`` through ``core.config``, so a module-level import here
        # would close the cycle while this package is still initializing.
        from core.harness.claude_settings import (
            ClaudeMcpServerApproval,
            load_claude_mcp_approval,
        )

        root = Path(workspace).expanduser().resolve(strict=False)
        project_path = _project_config_path(root)
        user_raw = _read_layer(self.user_config_path)
        project_raw = _read_layer(project_path)
        host_settings_path = root / _HOST_SETTINGS_FILENAME
        host_raw: dict[str, Any] = {}
        if host_settings_path.is_file():
            try:
                host_raw = _read_layer(host_settings_path)
            except McpConfigurationError as exc:
                host_raw = {}
                diagnostics_host_error = str(exc)
            else:
                diagnostics_host_error = ""
        else:
            diagnostics_host_error = ""
        claude_raw = _read_layer(root / _CLAUDE_MCP_FILENAME)
        approval = load_claude_mcp_approval(str(root), project_trusted=project_trusted)
        diagnostics: list[str] = []
        if diagnostics_host_error:
            diagnostics.append(diagnostics_host_error)

        effective: dict[str, ResolvedMcpServer] = {}
        host_servers_raw = _raw_servers(host_raw) if host_raw else {}
        if host_servers_raw:
            if project_trusted:
                host_layer, host_diags = self._parse_host_settings_layer(
                    host_raw,
                    config_dir=host_settings_path.parent,
                    workspace=root,
                )
                diagnostics.extend(host_diags)
                effective.update(host_layer)
            else:
                diagnostics.append(
                    "Project .deepcode/settings.json MCP servers are blocked until "
                    "the workspace is trusted"
                )
        # Native user/project runtime config takes precedence over the legacy
        # host-settings compatibility layer.
        effective.update(
            self._parse_layer(
                user_raw,
                source=McpServerSource.USER,
                config_dir=self.user_config_path.parent,
                workspace=root,
            )
        )
        if project_raw:
            if project_trusted:
                project = self._parse_layer(
                    project_raw,
                    source=McpServerSource.PROJECT,
                    config_dir=project_path.parent,
                    workspace=root,
                )
                # Whole-entry replacement is intentional: a project cannot
                # silently inherit a user's command, environment, or auth.
                effective.update(project)
            elif _raw_servers(project_raw):
                diagnostics.append(
                    "Project MCP configuration is blocked until the workspace is trusted"
                )

        if claude_raw:
            claude_servers = _raw_servers(claude_raw)
            if not project_trusted:
                if claude_servers:
                    diagnostics.append(
                        "Project .mcp.json MCP servers are blocked until the "
                        "workspace is trusted"
                    )
            elif claude_servers:
                effective.update(
                    self._parse_claude_layer(
                        claude_servers,
                        root=root,
                        effective=effective,
                        approval=approval,
                        diagnostics=diagnostics,
                    )
                )

        plugin_overlays = _raw_plugin_policies(user_raw)
        resolved_plugins = resolve_plugin_servers(plugin_servers, user_raw)
        used_plugin_overlays: set[str] = set()
        for contribution in resolved_plugins:
            policy_key = contribution.policy_key
            if policy_key is not None and policy_key in plugin_overlays:
                used_plugin_overlays.add(policy_key)
            if contribution.server_id in effective:
                raise McpConfigurationError(
                    f"Duplicate MCP server identity: {contribution.server_id}"
                )
            effective[contribution.server_id] = contribution
        for unused in sorted(plugin_overlays.keys() - used_plugin_overlays):
            diagnostics.append(
                f"Plugin MCP policy {unused!r} does not match an active Plugin server"
            )

        servers = tuple(
            server
            for _identity, server in sorted(effective.items())
            if include_disabled or server.definition.enabled
        )
        revision = _revision(
            root,
            user_raw,
            project_raw if project_trusted else {},
            claude_raw if project_trusted else {},
            approval if project_trusted else ClaudeMcpServerApproval(),
            plugin_overlays,
            servers,
            host_raw if project_trusted else {},
        )
        return McpRuntimePlan(
            workspace=root,
            servers=servers,
            revision=revision,
            diagnostics=tuple(diagnostics),
        )

    @staticmethod
    def _parse_layer(
        raw: dict[str, Any],
        *,
        source: McpServerSource,
        config_dir: Path,
        workspace: Path,
    ) -> dict[str, ResolvedMcpServer]:
        result: dict[str, ResolvedMcpServer] = {}
        for raw_name, value in sorted(_raw_servers(raw).items()):
            try:
                name = validate_server_name(raw_name)
                if not isinstance(value, dict):
                    raise McpConfigurationError("server entry must be an object")
                normalized = _normalize_claude_mcp_server(raw_name, value)
                definition = McpServerDefinition.model_validate(normalized)
                validate_no_literal_secrets(definition)
            except (ValidationError, ValueError, TypeError) as exc:
                raise McpConfigurationError(
                    f"Invalid {source.value} MCP server {raw_name!r}: {exc}"
                ) from exc
            if source is McpServerSource.PROJECT and (
                definition.credential_env or definition.bearer_token_credential
            ):
                raise McpConfigurationError(
                    f"Project MCP server {name!r} cannot request stored provider "
                    "credentials; configure that server at user scope"
                )
            canonical = _canonical_server_id(name)
            result[canonical] = ResolvedMcpServer(
                server_id=canonical,
                name=canonical,
                source=source,
                definition=definition,
                config_dir=config_dir,
                workspace=workspace,
            )
        return result

    def _parse_host_settings_layer(
        self,
        raw: dict[str, Any],
        *,
        config_dir: Path,
        workspace: Path,
    ) -> tuple[dict[str, ResolvedMcpServer], list[str]]:
        """Read legacy ``.deepcode/settings.json`` MCP servers as fallback.

        Entries are validated one by one so one stale secret-bearing legacy
        entry cannot prevent the rest of the workspace from starting. Alias
        names map to the canonical runtime IDs used by native config.
        """

        cleaned = _strip_comment_keys(raw)
        result: dict[str, ResolvedMcpServer] = {}
        diagnostics: list[str] = []
        if not isinstance(cleaned, dict):
            return result, diagnostics
        try:
            servers = _raw_servers(cleaned)
        except McpConfigurationError as exc:
            return result, [f".deepcode/settings.json ignored: {exc}"]
        for raw_name, value in sorted(servers.items()):
            try:
                name = validate_server_name(raw_name)
                if not isinstance(value, dict):
                    raise McpConfigurationError("server entry must be an object")
                normalized = _normalize_claude_mcp_server(raw_name, value)
                definition = McpServerDefinition.model_validate(normalized)
                validate_no_literal_secrets(definition)
            except (ValidationError, ValueError, TypeError, McpConfigurationError) as exc:
                diagnostics.append(
                    f"Legacy .deepcode/settings.json MCP server {raw_name!r} ignored: {exc}"
                )
                continue
            canonical = _canonical_server_id(name)
            result[canonical] = ResolvedMcpServer(
                server_id=canonical,
                name=canonical,
                source=McpServerSource.PROJECT,
                definition=definition,
                config_dir=config_dir,
                workspace=workspace,
            )
        return result, diagnostics

    def _parse_claude_layer(
        self,
        servers: dict[str, Any],
        *,
        root: Path,
        effective: dict[str, ResolvedMcpServer],
        approval: ClaudeMcpServerApproval,
        diagnostics: list[str],
    ) -> dict[str, ResolvedMcpServer]:
        """Translate approved Claude ``.mcp.json`` entries into project scope.

        Trust and approval are separate decisions, mirroring Claude Code: a
        trusted workspace still starts nothing from `.mcp.json` until the
        server is approved with ``enabledMcpjsonServers`` or
        ``enableAllProjectMcpServers``, and ``disabledMcpjsonServers`` always
        wins. A native project ``deepcode_config.json`` entry with the same
        name takes precedence so DEEPCODE-authored configuration stays
        authoritative.
        """

        result: dict[str, ResolvedMcpServer] = {}
        for raw_name, value in sorted(servers.items()):
            # Approval is checked before validation: an unapproved proposal
            # must never fail the session, even when its entry is malformed.
            if not approval.approved(raw_name):
                if raw_name in approval.disabled:
                    state = "disabled by disabledMcpjsonServers"
                else:
                    state = (
                        "not approved; add it to enabledMcpjsonServers or set "
                        "enableAllProjectMcpServers"
                    )
                diagnostics.append(f"MCP server {raw_name!r} from .mcp.json is {state}")
                continue
            normalized = _normalize_claude_mcp_server(raw_name, value)
            try:
                name = validate_server_name(raw_name)
                definition = McpServerDefinition.model_validate(normalized)
                validate_no_literal_secrets(definition)
            except (ValidationError, ValueError, TypeError) as exc:
                raise McpConfigurationError(
                    f"Invalid project MCP server {raw_name!r} in .mcp.json: {exc}"
                ) from exc
            if definition.credential_env or definition.bearer_token_credential:
                raise McpConfigurationError(
                    f"Project MCP server {name!r} cannot request stored provider "
                    "credentials; configure that server at user scope"
                )
            canonical = _canonical_server_id(name)
            existing = effective.get(canonical) or result.get(canonical)
            if existing is not None and existing.source is McpServerSource.PROJECT:
                diagnostics.append(
                    f".mcp.json server {name!r} is shadowed by project "
                    "deepcode_config.json"
                )
                continue
            result[canonical] = ResolvedMcpServer(
                server_id=canonical,
                name=canonical,
                source=McpServerSource.PROJECT,
                definition=definition,
                config_dir=root,
                workspace=root,
            )
        return result


def resolve_plugin_servers(
    plugin_servers: Iterable[ResolvedMcpServer],
    user_config: dict[str, Any],
) -> tuple[ResolvedMcpServer, ...]:
    """Apply user-owned policy to Plugin contributions without starting them.

    Both the session planner and management inventory use this function, so a
    Plugin MCP server cannot appear with one policy in the UI and run with a
    different policy in the Agent session.
    """

    overlays = _raw_plugin_policies(user_config)
    resolved: list[ResolvedMcpServer] = []
    for contribution in plugin_servers:
        if contribution.source is not McpServerSource.PLUGIN:
            raise McpConfigurationError(
                "plugin_servers may contain only Plugin MCP contributions"
            )
        policy_key = contribution.policy_key
        if policy_key is not None and policy_key in overlays:
            contribution = _apply_plugin_policy(contribution, overlays[policy_key])
        resolved.append(contribution)
    return tuple(resolved)


def _raw_servers(raw: dict[str, Any]) -> dict[str, Any]:
    value = raw.get("mcpServers", raw.get("mcp_servers", {}))
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise McpConfigurationError("mcpServers must contain an object")
    return dict(value)


_CLAUDE_TRANSPORT_ALIASES = {
    "stdio": "stdio",
    "sse": "sse",
    "http": "streamableHttp",
    "streamablehttp": "streamableHttp",
    "streamable-http": "streamableHttp",
}
_EXACT_ENV_REF = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


def _expand_env_refs(value: str) -> str:
    """Substitute ``${VAR}`` from the process environment; keep unknown refs."""

    return _ENV_REF.sub(
        lambda match: os.environ.get(match.group(1), match.group(0)), value
    )


def _exact_env_ref(value: str) -> str | None:
    match = _EXACT_ENV_REF.fullmatch(value.strip())
    return match.group(1) if match is not None else None


def _normalize_claude_mcp_server(raw_name: str, value: Any) -> dict[str, Any]:
    """Translate one Claude ``.mcp.json`` entry into the native config shape.

    Claude omits ``type`` for stdio servers and spells streamable HTTP as
    ``http``. Its ``env`` / ``headers`` maps may hold ``${VAR}`` references;
    whole-value references become DEEPCODE's ambient-safe ``envVars`` /
    ``envHttpHeaders`` so a literal secret never enters a config model.
    """

    if not isinstance(value, dict):
        raise McpConfigurationError(
            f"Invalid .mcp.json MCP server {raw_name!r}: server entry must be an object"
        )
    entry = dict(value)
    # JSON has no comments; ``_comment`` is a common documentation convention
    # and is not part of the MCP schema (the native model rejects extras).
    entry.pop("_comment", None)
    transport = entry.get("type")
    if transport is None:
        transport = "stdio" if entry.get("command") else "streamableHttp"
    elif isinstance(transport, str):
        transport = _CLAUDE_TRANSPORT_ALIASES.get(transport.strip().lower(), transport)
    entry["type"] = transport

    if isinstance(entry.get("command"), str):
        entry["command"] = _expand_env_refs(entry["command"])
    args = entry.get("args")
    if isinstance(args, list):
        entry["args"] = [
            _expand_env_refs(arg) if isinstance(arg, str) else arg for arg in args
        ]
    if isinstance(entry.get("url"), str):
        entry["url"] = _expand_env_refs(entry["url"])

    env = entry.get("env")
    if isinstance(env, dict):
        env_vars = list(entry.get("envVars") or ())
        kept_env: dict[str, Any] = {}
        for key, raw in env.items():
            if key == "_comment":
                continue
            ref = _exact_env_ref(raw) if isinstance(raw, str) else None
            if ref is not None and key == ref:
                env_vars.append(ref)
            elif isinstance(raw, str):
                kept_env[key] = _expand_env_refs(raw)
            else:
                kept_env[key] = raw
        entry.pop("env", None)
        if kept_env:
            entry["env"] = kept_env
        if env_vars:
            entry["envVars"] = tuple(dict.fromkeys(env_vars))

    headers = entry.get("headers")
    if isinstance(headers, dict):
        env_headers = dict(entry.get("envHttpHeaders") or {})
        kept_headers: dict[str, Any] = {}
        for key, raw in headers.items():
            if key == "_comment":
                continue
            ref = _exact_env_ref(raw) if isinstance(raw, str) else None
            if ref is not None:
                env_headers[key] = ref
            elif isinstance(raw, str):
                kept_headers[key] = _expand_env_refs(raw)
            else:
                kept_headers[key] = raw
        entry.pop("headers", None)
        if kept_headers:
            entry["headers"] = kept_headers
        if env_headers:
            entry["envHttpHeaders"] = env_headers
    return entry


def _raw_plugin_policies(raw: dict[str, Any]) -> dict[str, Any]:
    value = raw.get("pluginMcpServers", {})
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise McpConfigurationError("pluginMcpServers must contain an object")
    return dict(value)


def _apply_plugin_policy(
    server: ResolvedMcpServer,
    raw: Any,
) -> ResolvedMcpServer:
    if not isinstance(raw, dict):
        raise McpConfigurationError(
            f"Plugin MCP policy {server.policy_key!r} must be an object"
        )
    try:
        overlay = McpServerPolicyOverlay.model_validate(raw)
        updates = overlay.model_dump(exclude_unset=True, exclude_none=True)
        definition = McpServerDefinition.model_validate(
            {**server.definition.model_dump(), **updates}
        )
    except ValidationError as exc:
        raise McpConfigurationError(
            f"Invalid Plugin MCP policy {server.policy_key!r}: {exc}"
        ) from exc
    return ResolvedMcpServer(
        server_id=server.server_id,
        name=server.name,
        source=server.source,
        definition=definition,
        config_dir=server.config_dir,
        workspace=server.workspace,
        plugin_id=server.plugin_id,
        plugin_root=server.plugin_root,
        plugin_data=server.plugin_data,
        policy_key=server.policy_key,
        plugin_server_name=server.plugin_server_name,
    )


def _project_config_path(workspace: Path) -> Path:
    for candidate in (workspace, *workspace.parents):
        path = candidate / _CONFIG_FILENAME
        if path.exists():
            return path
    return workspace / _CONFIG_FILENAME


def _read_layer(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            payload = stream.read(_MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise McpConfigurationError(f"Unable to read MCP config {path}: {exc}") from exc
    if len(payload) > _MAX_CONFIG_BYTES:
        raise McpConfigurationError(
            f"MCP config exceeds {_MAX_CONFIG_BYTES} bytes: {path}"
        )
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise McpConfigurationError(f"Invalid MCP config JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise McpConfigurationError(f"MCP config must contain an object: {path}")
    return value


def _revision(
    workspace: Path,
    user_raw: dict[str, Any],
    project_raw: dict[str, Any],
    claude_raw: dict[str, Any],
    approval: ClaudeMcpServerApproval,
    plugin_overlays: dict[str, Any],
    servers: tuple[ResolvedMcpServer, ...],
    host_raw: dict[str, Any] | None = None,
) -> str:
    digest = hashlib.sha256()
    digest.update(str(workspace).encode())
    for raw in (user_raw, project_raw, claude_raw, host_raw or {}):
        digest.update(
            json.dumps(
                raw.get("mcpServers", {}), sort_keys=True, separators=(",", ":")
            ).encode()
        )
    digest.update(
        json.dumps(
            {
                "enableAllProjectMcpServers": approval.enable_all,
                "enabledMcpjsonServers": sorted(approval.enabled),
                "disabledMcpjsonServers": sorted(approval.disabled),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )
    digest.update(
        json.dumps(plugin_overlays, sort_keys=True, separators=(",", ":")).encode()
    )
    for server in servers:
        digest.update(server.server_id.encode())
        digest.update(server.source.value.encode())
        digest.update(server.definition.model_dump_json(by_alias=True).encode())
    return f"sha256:{digest.hexdigest()}"


__all__ = ["McpConfigResolver", "resolve_plugin_servers"]
