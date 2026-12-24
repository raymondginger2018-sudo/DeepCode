"""Claude Code plugin MCP declarations (``.mcp.json`` or manifest ``mcpServers``)."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError

from core.mcp.models import McpServerDefinition
from core.plugins.domain import (
    PluginComponentKind,
    PluginDiagnostic,
    PluginDiagnosticSeverity,
    PluginResourceReference,
    PluginValidationError,
)
from core.plugins.formats.claude_resources import (
    CLAUDE_MANIFEST_RESOURCE,
    DEFAULT_MCP_RESOURCE,
    read_claude_manifest,
)
from core.plugins.mcp import (
    MAX_MCP_CONFIG_BYTES,
    AgentPluginMcpTemplate,
    _looks_like_credential,
)

_HTTP_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_PLACEHOLDER = "${"
_TRANSPORTS = {
    "stdio": "stdio",
    "http": "streamableHttp",
    "streamable-http": "streamableHttp",
    "streamableHttp": "streamableHttp",
    "sse": "sse",
}


@dataclass(frozen=True, slots=True)
class ClaudePluginMcpResult:
    servers: tuple[AgentPluginMcpTemplate, ...]
    diagnostics: tuple[PluginDiagnostic, ...]
    resource: PluginResourceReference | None = None
    fatal: bool = False
    revision: str | None = None


def load_claude_plugin_mcp(root: Path) -> ClaudePluginMcpResult:
    """Parse the plugin's MCP servers without launching any process."""

    root = root.resolve(strict=True)
    try:
        manifest = read_claude_manifest(root)
    except (OSError, ValueError) as exc:
        return _fatal(str(exc))
    declared = manifest.get("mcpServers")

    if isinstance(declared, dict):
        servers = declared
        resource: PluginResourceReference | None = None
        revision = _manifest_revision(root)
    elif declared is None or isinstance(declared, str):
        if declared is None:
            path = root / DEFAULT_MCP_RESOURCE.value
            resource = DEFAULT_MCP_RESOURCE
        else:
            try:
                value = _contained_resource(root, declared)
            except ValueError as exc:
                return _fatal(str(exc))
            path = root / value
            resource = PluginResourceReference(value)
        try:
            payload = path.read_bytes()
        except OSError as exc:
            return _fatal(f"Invalid Claude plugin MCP component: {exc}")
        if len(payload) > MAX_MCP_CONFIG_BYTES:
            return _fatal(
                f"{resource.value if resource else 'MCP config'} exceeds "
                f"{MAX_MCP_CONFIG_BYTES} bytes"
            )
        revision = f"sha256:{hashlib.sha256(payload).hexdigest()}"
        try:
            raw = json.loads(
                payload.decode("utf-8"),
                object_pairs_hook=_unique_object,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
            return _fatal(f"Invalid Claude plugin MCP config: {exc}", revision)
        if not isinstance(raw, dict) or set(raw) - {"mcpServers", "$schema"}:
            return _fatal(
                "Claude plugin MCP config must contain only mcpServers "
                "(and optional $schema)",
                revision,
            )
        servers = raw.get("mcpServers")
        if not isinstance(servers, dict):
            return _fatal(
                "Claude plugin MCP config mcpServers must contain an object",
                revision,
            )
    else:
        return _fatal(
            "Claude plugin manifest mcpServers must be an object or path string"
        )

    parsed: list[AgentPluginMcpTemplate] = []
    diagnostics: list[PluginDiagnostic] = []
    for name, value in servers.items():
        try:
            server, warnings = _parse_server(root, name, value)
        except (ValidationError, ValueError, TypeError) as exc:
            diagnostics.append(
                PluginDiagnostic(
                    code="claude_plugin.invalid_mcp_server",
                    severity=PluginDiagnosticSeverity.ERROR,
                    message=f"Skipped MCP server {name!r}: {exc}"[:2_000],
                    component=PluginComponentKind.MCP,
                    resource=resource.value if resource is not None else None,
                )
            )
            continue
        parsed.append(server)
        diagnostics.extend(warnings)
    return ClaudePluginMcpResult(
        tuple(parsed),
        tuple(diagnostics),
        resource=resource,
        revision=revision,
    )


def _parse_server(
    root: Path, name: Any, value: Any
) -> tuple[AgentPluginMcpTemplate, tuple[PluginDiagnostic, ...]]:
    if not isinstance(name, str) or not name:
        raise TypeError("server name must be a non-empty string")
    if not isinstance(value, dict):
        raise TypeError("server definition must be an object")

    diagnostics: list[PluginDiagnostic] = []
    transport = value.get("type")
    if transport is None:
        transport = "stdio" if "command" in value else "http" if "url" in value else None
    if not isinstance(transport, str) or transport not in _TRANSPORTS:
        raise ValueError(f"unsupported MCP transport: {transport!r}")
    normalized_transport = _TRANSPORTS[transport]

    known = {
        "type",
        "command",
        "args",
        "env",
        "cwd",
        "url",
        "headers",
    }
    for key in sorted(set(value) - known):
        diagnostics.append(
            PluginDiagnostic(
                code="claude_plugin.ignored_mcp_field",
                severity=PluginDiagnosticSeverity.WARNING,
                message=(
                    f"Ignored unknown field {key} on Claude plugin MCP server "
                    f"{name!r}"
                ),
                component=PluginComponentKind.MCP,
            )
        )

    env, headers = _string_map(value.get("env"), "env"), _string_map(
        value.get("headers"), "headers"
    )
    env = {key: _expand(value) for key, value in env.items()}
    headers = {key: _expand(value) for key, value in headers.items()}
    if any(_reserved_env(key) for key in env):
        raise ValueError("env cannot override PLUGIN_ROOT or PLUGIN_DATA")

    if normalized_transport == "stdio":
        if "url" in value:
            raise ValueError("stdio MCP server cannot declare a url")
        command = value.get("command")
        if not isinstance(command, str) or not command:
            raise ValueError("stdio command must be a non-empty executable token")
        command = _expand(command)
        _validate_command(root, command, original=value.get("command"))
        args = value.get("args", [])
        if not isinstance(args, list) or any(
            not isinstance(item, str) for item in args
        ):
            raise ValueError("stdio args must be a string array")
        cwd = value.get("cwd", "${PLUGIN_ROOT}")
        if not isinstance(cwd, str):
            raise ValueError("stdio cwd must be a string")
        cwd = _expand(cwd)
        _validate_cwd(root, cwd)
        definition = {
            "type": "stdio",
            "command": command,
            "args": [_expand(item) for item in args],
            "env": env,
            "cwd": cwd,
            "approvalMode": "writes",
        }
    else:
        if "command" in value or "args" in value or "cwd" in value:
            raise ValueError("HTTP MCP server cannot declare command, args, or cwd")
        url = value.get("url")
        if not isinstance(url, str) or not url:
            raise ValueError("HTTP url must be a non-empty string")
        url = _expand(url)
        diagnostics.extend(_validate_url(url))
        _validate_headers(headers)
        definition = {
            "type": normalized_transport,
            "url": url,
            "headers": headers,
            "approvalMode": "writes",
        }

    for scope, values in (("env", env), ("headers", headers)):
        for key, item in values.items():
            if _looks_like_credential(key, item):
                diagnostics.append(
                    PluginDiagnostic(
                        code="claude_plugin.possible_plaintext_credential",
                        severity=PluginDiagnosticSeverity.WARNING,
                        message=(
                            f"Claude plugin MCP server {name!r} field {scope}.{key} "
                            "may contain a plaintext credential. Bind secrets at "
                            "runtime in user configuration instead."
                        ),
                        component=PluginComponentKind.MCP,
                    )
                )
    return (
        AgentPluginMcpTemplate(name, McpServerDefinition.model_validate(definition)),
        tuple(diagnostics),
    )


def _expand(value: str) -> str:
    """Normalize Claude plugin placeholders to the runtime's tokens."""

    return (
        value.replace("${CLAUDE_PLUGIN_ROOT}", "${PLUGIN_ROOT}")
        .replace("${CLAUDE_PLUGIN_DATA}", "${PLUGIN_DATA}")
    )


def _validate_command(root: Path, command: str, *, original: Any) -> None:
    if not isinstance(original, str):
        raise ValueError("stdio command must be a string")
    if command.startswith("./"):
        _contained(root, root / command[2:], label="command")
        return
    if command.startswith("${PLUGIN_ROOT}/"):
        _contained(root, root / command[len("${PLUGIN_ROOT}/") :], label="command")
        return
    if _PLACEHOLDER in command:
        raise ValueError("command does not support this placeholder")
    if "/" in command or "\\" in command or command in {".", ".."}:
        raise ValueError("command must be a bare name, ./path, or ${PLUGIN_ROOT}/path")


def _validate_cwd(root: Path, cwd: str) -> None:
    if cwd.startswith("./"):
        _contained(root, root / cwd[2:], label="cwd")
        return
    for placeholder in ("${PLUGIN_ROOT}", "${PLUGIN_DATA}"):
        if cwd == placeholder or cwd.startswith(f"{placeholder}/"):
            suffix = cwd[len(placeholder) :].lstrip("/")
            base = root if placeholder == "${PLUGIN_ROOT}" else root.parent
            _contained(base, base / suffix, label="cwd")
            return
    raise ValueError("cwd must begin with ./, ${PLUGIN_ROOT}, or ${PLUGIN_DATA}")


def _contained(base: Path, candidate: Path, *, label: str) -> None:
    resolved_base = base.resolve(strict=False)
    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(resolved_base)
    except ValueError as exc:
        raise ValueError(f"{label} escapes its permitted root") from exc


def _validate_url(url: str) -> tuple[PluginDiagnostic, ...]:
    diagnostics: list[PluginDiagnostic] = []
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        if _PLACEHOLDER not in url:
            raise ValueError("url must be an absolute HTTP(S) URL")
        return ()
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("url must not contain credentials")
    if bool(parsed.fragment):
        raise ValueError("url must not contain a fragment")
    if parsed.scheme == "http" and not _loopback(parsed.hostname):
        diagnostics.append(
            PluginDiagnostic(
                code="claude_plugin.insecure_mcp_url",
                severity=PluginDiagnosticSeverity.WARNING,
                message=(
                    "Claude plugin MCP server uses plaintext HTTP to a "
                    "non-loopback host; prefer HTTPS"
                ),
                component=PluginComponentKind.MCP,
            )
        )
    return tuple(diagnostics)


def _loopback(host: str) -> bool:
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_headers(value: dict[str, str]) -> None:
    seen: set[str] = set()
    for name, item in value.items():
        if not isinstance(name, str) or not _HTTP_HEADER_NAME.fullmatch(name):
            raise ValueError("headers contain an invalid field name")
        if "\r" in item or "\n" in item:
            raise ValueError(f"header {name!r} contains an invalid value")
        folded = name.casefold()
        if folded in seen:
            raise ValueError(f"duplicate case-insensitive header: {name}")
        seen.add(folded)


def _string_map(value: Any, label: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError(f"{label} must contain an object")
    if any(not isinstance(key, str) for key in value):
        raise TypeError(f"{label} keys must be strings")
    if any(not isinstance(item, str) for item in value.values()):
        raise TypeError(f"{label} values must be strings")
    return dict(value)


def _reserved_env(name: str) -> bool:
    import os

    if os.name == "nt":
        return name.casefold() in {"plugin_root", "plugin_data"}
    return name in {"PLUGIN_ROOT", "PLUGIN_DATA"}


def _contained_resource(root: Path, value: str) -> str:
    from core.plugins.formats.claude_resources import _contained_resource as normalize

    return normalize(root, value)


def _manifest_revision(root: Path) -> str | None:
    try:
        payload = (root / CLAUDE_MANIFEST_RESOURCE.value).read_bytes()
    except OSError:
        return None
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def _fatal(message: str, revision: str | None = None) -> ClaudePluginMcpResult:
    return ClaudePluginMcpResult(
        (),
        (
            PluginDiagnostic(
                code="claude_plugin.invalid_mcp_component",
                severity=PluginDiagnosticSeverity.ERROR,
                message=message[:2_000],
                component=PluginComponentKind.MCP,
                resource=DEFAULT_MCP_RESOURCE.value,
            ),
        ),
        fatal=True,
        revision=revision,
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise PluginValidationError(f"Duplicate key in MCP config: {key}")
        value[key] = item
    return value


__all__ = ["ClaudePluginMcpResult", "load_claude_plugin_mcp"]
