"""Shared Claude plugin manifest/resource helpers."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from core.plugins.domain import (
    PluginResourceReference,
    PluginValidationError,
)

CLAUDE_MANIFEST_RESOURCE = PluginResourceReference(".claude-plugin/plugin.json")
DEFAULT_MCP_RESOURCE = PluginResourceReference(".mcp.json")


_UNSAFE_PATH_PART = re.compile(r"^(?:\.{1,2}|)$")


def read_claude_manifest(root: Path) -> dict[str, Any]:
    """Read the Claude manifest with duplicate-key detection."""

    path = root / CLAUDE_MANIFEST_RESOURCE.value
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
        payload = resolved.read_bytes()
    except (OSError, ValueError) as exc:
        raise PluginValidationError(
            f".claude-plugin/plugin.json is unavailable or outside the plugin root: {exc}"
        ) from exc
    try:
        raw = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    except UnicodeDecodeError as exc:
        raise PluginValidationError(
            "Claude plugin manifest must be UTF-8 text"
        ) from exc
    except json.JSONDecodeError as exc:
        raise PluginValidationError(f"Invalid Claude plugin manifest: {exc}") from exc
    if not isinstance(raw, dict):
        raise PluginValidationError(
            "Claude plugin manifest must contain a JSON object"
        )
    return raw


def _contained_resource(root: Path, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("path must be a non-empty string")
    cleaned = value.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    parts = [part for part in cleaned.split("/") if part]
    if not parts or any(_UNSAFE_PATH_PART.match(part) for part in parts):
        raise ValueError("path must be relative to the plugin root")
    candidate = root.joinpath(*parts)
    try:
        candidate.resolve(strict=False).relative_to(root.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise ValueError("path escapes the plugin root") from exc
    return "/".join(parts)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise PluginValidationError(f"Duplicate key in plugin manifest: {key}")
        value[key] = item
    return value
