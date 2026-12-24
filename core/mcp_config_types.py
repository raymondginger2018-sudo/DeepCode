"""MCP server configuration value type.

Kept out of the MCP client module so layered config modules can reference it
without importing the agent runtime/observability stack.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class MCPServerConfig:
    """Subset of nanobot's MCP server config sufficient for DeepCode's needs."""

    name: str
    type: str | None = None
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] | None = None
    # Variables a stdio server does not inherit from DeepCode's environment
    # (the keys DeepCode's own model connections use); ``env`` still sets them.
    withheld_env: frozenset[str] = frozenset()
    url: str | None = None
    headers: dict[str, str] | None = None
    enabled_tools: list[str] = field(default_factory=lambda: ["*"])
    tool_timeout: int = 300
    description: str | None = None
