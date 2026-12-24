"""Session-builder contract used by subagent/reviewer helpers.

The concrete builder lives in ``core.agent_setup``; routing through this small
registry avoids static import cycles between agent_setup and the agent harness.
"""

from __future__ import annotations

from typing import Any, Callable

_SESSION_BUILDER: Callable[..., Any] | None = None


def register_session_builder(builder: Callable[..., Any]) -> None:
    global _SESSION_BUILDER
    _SESSION_BUILDER = builder


def build_agent_session(*args: Any, **kwargs: Any) -> Any:
    import sys

    # Prefer the live attribute so tests/extension hooks monkeypatching
    # ``core.agent_setup.build_agent_session`` remain effective after the split.
    agent_setup = sys.modules.get("core.agent_setup")
    builder = getattr(agent_setup, "build_agent_session", None) if agent_setup else None
    if builder is None:
        builder = _SESSION_BUILDER
    if builder is None:
        import importlib

        builder = importlib.import_module("core.agent_setup").build_agent_session
    return builder(*args, **kwargs)
