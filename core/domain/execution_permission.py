"""Durable permission policy selected for one execution."""

from __future__ import annotations

from enum import StrEnum


class ExecutionPermissionMode(StrEnum):
    """Typed permission mode captured when a Turn is admitted.

    ``None`` on ``Turn.execution_permission_mode`` remains meaningful: it
    preserves the host's established default for ordinary interactive Turns.
    Automatic execution always stores one of these explicit values so a
    different worker cannot silently reinterpret its policy.
    """

    DEFAULT = "default"
    PLAN = "plan"
    FULL_AUTO = "full_auto"
    # Six-mode ladder (2026-10-14): each rung relaxes exactly one constraint.
    ACCEPT_EDITS = "accept_edits"  # file edits auto-allow; other mutations ask
    AUTO = "auto"  # mutating tools auto-allow; destructive shell still asks
    BYPASS = "bypass"  # no implicit or explicit ask; deny + denylist still hold


__all__ = ["ExecutionPermissionMode"]
