"""Safe dispatch from a local package directory to a normalized PluginPackage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from core.plugins.domain import PluginPackage, PluginValidationError, ResolvedPlugin
from core.plugins.formats import AGENT_PLUGIN_SCHEMA, AgentPluginsV1Adapter
from core.plugins.formats.agent_plugins_v1 import PLUGIN_MANIFEST_RESOURCE
from core.plugins.formats.claude_plugin import (
    CLAUDE_MANIFEST_RESOURCE,
    CLAUDE_PLUGIN_SCHEMA,
    ClaudePluginAdapter,
)

MAX_PLUGIN_MANIFEST_BYTES = 64 * 1024

_ADAPTERS = {
    AGENT_PLUGIN_SCHEMA: AgentPluginsV1Adapter(),
}
_CLAUDE_ADAPTER = ClaudePluginAdapter()


def resolve_plugin(path: str | Path) -> ResolvedPlugin:
    """Resolve an Agent or Claude Code Plugin without activating components."""

    try:
        root = Path(path).expanduser().resolve(strict=True)
    except OSError as exc:
        raise PluginValidationError(f"Plugin directory is unavailable: {exc}") from exc
    if not root.is_dir():
        raise PluginValidationError("Plugin source must be a directory")

    agent_manifest = root / PLUGIN_MANIFEST_RESOURCE.value
    claude_manifest = root / CLAUDE_MANIFEST_RESOURCE.value

    agent_raw: dict[str, Any] | None = None
    agent_payload: bytes | None = None
    if agent_manifest.exists() or agent_manifest.is_symlink():
        agent_payload = _read_manifest_payload(
            root, PLUGIN_MANIFEST_RESOURCE.value, "plugin.json"
        )
        agent_raw = _decode_manifest(agent_payload, "plugin.json")
        schema = agent_raw.get("$schema")
        if isinstance(schema, str) and schema in _ADAPTERS:
            return _resolved_agent(
                root,
                agent_raw,
                agent_payload,
                _ADAPTERS[schema],
            )

    if claude_manifest.exists() or claude_manifest.is_symlink():
        payload = _read_manifest_payload(
            root,
            CLAUDE_MANIFEST_RESOURCE.value,
            ".claude-plugin/plugin.json",
        )
        raw = _decode_manifest(payload, ".claude-plugin/plugin.json")
        metadata, diagnostics = _CLAUDE_ADAPTER.parse_metadata(raw)
        package = PluginPackage(
            schema=CLAUDE_PLUGIN_SCHEMA,
            metadata=metadata,
            components=_CLAUDE_ADAPTER.discover_components(root),
            manifest=CLAUDE_MANIFEST_RESOURCE,
            manifest_revision=f"sha256:{hashlib.sha256(payload).hexdigest()}",
            diagnostics=diagnostics,
        )
        return ResolvedPlugin(root=root, package=package)

    # Preserve the deterministic Agent Plugins diagnostic for directories that
    # carry a manifest without a supported schema.
    if agent_raw is not None:
        schema = agent_raw.get("$schema")
        if not isinstance(schema, str) or not schema:
            raise PluginValidationError(
                "plugin.json must declare a supported Agent Plugins $schema"
            )
        raise PluginValidationError(f"Unsupported Agent Plugins schema: {schema}")
    if agent_manifest.exists() or agent_manifest.is_symlink():
        raise PluginValidationError(
            "plugin.json must declare a supported Agent Plugins $schema"
        )
    raise PluginValidationError(
        "Plugin manifest is unavailable: expected .claude-plugin/plugin.json "
        "or an Agent Plugins plugin.json"
    )


def _resolved_agent(
    root: Path,
    raw: dict[str, Any],
    payload: bytes,
    adapter: AgentPluginsV1Adapter,
) -> ResolvedPlugin:
    schema = raw["$schema"]
    metadata, diagnostics = adapter.parse_metadata(raw)
    package = PluginPackage(
        schema=schema,
        metadata=metadata,
        components=adapter.discover_components(root),
        manifest=PLUGIN_MANIFEST_RESOURCE,
        manifest_revision=f"sha256:{hashlib.sha256(payload).hexdigest()}",
        diagnostics=diagnostics,
    )
    return ResolvedPlugin(root=root, package=package)


def _read_manifest_payload(root: Path, relative: str, label: str) -> bytes:
    manifest_path = root / relative
    try:
        resolved_manifest = manifest_path.resolve(strict=True)
        resolved_manifest.relative_to(root)
        if not resolved_manifest.is_file():
            raise ValueError("not a regular file")
        with resolved_manifest.open("rb") as stream:
            payload = stream.read(MAX_PLUGIN_MANIFEST_BYTES + 1)
    except (OSError, ValueError) as exc:
        raise PluginValidationError(
            f"{label} is unavailable or outside the Plugin root: {exc}"
        ) from exc
    if len(payload) > MAX_PLUGIN_MANIFEST_BYTES:
        raise PluginValidationError(
            f"{label} exceeds {MAX_PLUGIN_MANIFEST_BYTES} bytes"
        )
    return payload


def _decode_manifest(payload: bytes, label: str) -> dict[str, Any]:
    try:
        raw = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    except UnicodeDecodeError as exc:
        raise PluginValidationError(f"{label} must be UTF-8 text") from exc
    except json.JSONDecodeError as exc:
        raise PluginValidationError(f"Invalid {label}: {exc}") from exc
    if not isinstance(raw, dict):
        raise PluginValidationError(f"{label} must contain a JSON object")
    return raw


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise PluginValidationError(f"Duplicate key in plugin.json: {key}")
        value[key] = item
    return value


__all__ = ["MAX_PLUGIN_MANIFEST_BYTES", "resolve_plugin"]
