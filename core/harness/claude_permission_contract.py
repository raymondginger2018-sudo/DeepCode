"""Structural contract for Claude permission settings."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol


class ClaudePermissionSettings(Protocol):
    def verdict(
        self,
        tool_name: str,
        arguments: Mapping[str, object] | None,
        *,
        cwd: object = None,
    ) -> Any: ...
