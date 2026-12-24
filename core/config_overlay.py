"""Fail-closed runtime config overlay (borrowed from xai-org/grok-build).

Grok Build lets a harness or ACP client inject soft settings at launch via
``GROK_CONFIG`` (inline JSON) / ``GROK_CONFIG_PATH`` (JSON or TOML file). The
overlay is deep-merged above ``config.toml`` but below org-enforced
``requirements.toml``, and — the important part — it is **fail-closed to an
allowlist**: every table outside the allowlist is dropped at the choke point,
so an overlay cannot spawn commands, point providers at another endpoint,
change auth or credentials, elevate trust, or add discovery sources.

This module is the DEEPCODE counterpart:

* ``DEEPCODE_CONFIG`` — inline JSON object overlay (wins when both are set).
* ``DEEPCODE_CONFIG_PATH`` — extra file overlay (``.json`` → JSON, else TOML).

Only a fixed set of soft agent defaults is admitted; everything else is
dropped with a warning. Keys are normalised to snake_case so camelCase and
snake_case spellings hit the same allowlist entry.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from typing import Any

from loguru import logger

INLINE_ENV = "DEEPCODE_CONFIG"
PATH_ENV = "DEEPCODE_CONFIG_PATH"

# Soft settings an overlay may set. Anything outside this list is dropped.
ALLOWED_OVERLAY_PATHS: frozenset[str] = frozenset(
    {
        "agents.defaults.model",
        "agents.defaults.reasoning_effort",
        "agents.defaults.temperature",
        "agents.defaults.max_tokens",
        "agents.defaults.base_max_tokens",
        "agents.defaults.retry_max_tokens",
        "agents.defaults.max_tool_iterations",
        "agents.defaults.max_tool_result_chars",
        "agents.defaults.max_budget_usd",
        "agents.defaults.default_preset",
        "agents.defaults.microcompact",
    }
)

_CAMEL_RE = re.compile(r"(?<!^)(?=[A-Z])")


def _snake(key: str) -> str:
    return _CAMEL_RE.sub("_", str(key)).replace("-", "_").lower()


class _Trie:
    __slots__ = ("children", "leaf")

    def __init__(self) -> None:
        self.children: dict[str, _Trie] = {}
        self.leaf = False


def _build_trie(paths: frozenset[str]) -> _Trie:
    root = _Trie()
    for path in paths:
        node = root
        for part in path.split("."):
            node = node.children.setdefault(part, _Trie())
        node.leaf = True
    return root


_TRIE = _build_trie(ALLOWED_OVERLAY_PATHS)
_DROP = object()


def _filter(node: _Trie, raw: Any, prefix: str, dropped: list[str]) -> Any:
    if node.leaf and isinstance(raw, Mapping):
        # The allowlist names a scalar leaf; a nested object there is dropped.
        dropped.append(prefix)
        return _DROP
    if isinstance(raw, Mapping):
        kept: dict[str, Any] = {}
        for key, value in raw.items():
            normalised = _snake(str(key))
            child = node.children.get(normalised)
            path = f"{prefix}.{normalised}" if prefix else normalised
            if child is None:
                dropped.append(path)
                continue
            filtered = _filter(child, value, path, dropped)
            if filtered is not _DROP:
                kept[normalised] = filtered
        return kept if kept else _DROP
    if node.leaf:
        return raw
    dropped.append(prefix or "<root>")
    return _DROP


def sanitize_overlay(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Keep only allowlisted overlay leaves; returns ``(clean, dropped_paths)``."""
    dropped: list[str] = []
    if not isinstance(raw, Mapping):
        return {}, ["<root>"]
    filtered = _filter(_TRIE, raw, "", dropped)
    return (filtered if filtered is not _DROP else {}), dropped


def _parse_text(text: str, *, is_toml: bool) -> dict[str, Any]:
    if not text.strip():
        return {}
    try:
        if is_toml:
            import tomllib

            parsed = tomllib.loads(text)
        else:
            parsed = json.loads(text)
    except Exception as exc:  # noqa: BLE001 - malformed overlay is ignored
        logger.warning("config overlay ignored (malformed): {}", exc)
        return {}
    if not isinstance(parsed, dict):
        logger.warning("config overlay ignored: root must be a mapping")
        return {}
    return parsed


def load_overlay_from_env(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Resolve the launch overlay from the environment (already sanitized)."""
    environ = os.environ if env is None else env
    inline = environ.get(INLINE_ENV)
    raw: dict[str, Any] = {}
    if inline and inline.strip():
        raw = _parse_text(inline, is_toml=False)
    if not raw:
        path = (environ.get(PATH_ENV) or "").strip()
        if path:
            try:
                with open(os.path.expanduser(path), encoding="utf-8") as handle:
                    text = handle.read()
            except OSError as exc:
                logger.warning("config overlay file {!r} unreadable: {}", path, exc)
                text = ""
            if text:
                is_toml = not path.lower().endswith(".json")
                raw = _parse_text(text, is_toml=is_toml)
    if not raw:
        return {}
    clean, dropped = sanitize_overlay(raw)
    if dropped:
        logger.warning(
            "config overlay dropped non-allowlisted setting(s): {}",
            ", ".join(sorted(dropped)),
        )
    return clean


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def apply_env_overlay(raw: dict[str, Any]) -> dict[str, Any]:
    """Merge the sanitized launch overlay on top of ``raw`` config layers."""
    overlay = load_overlay_from_env()
    if not overlay:
        return raw
    return _deep_merge(raw, overlay)


__all__ = [
    "ALLOWED_OVERLAY_PATHS",
    "INLINE_ENV",
    "PATH_ENV",
    "apply_env_overlay",
    "load_overlay_from_env",
    "sanitize_overlay",
]
