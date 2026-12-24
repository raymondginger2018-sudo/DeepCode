"""Lazy provider-resolution contract between the extension API and llm_runtime.

``runtime_bridge`` only needs a provider for extension prompt requests. Keeping
this indirection in a contract module removes its static import edge back to
``core.llm_runtime`` (and therefore to the agent runner/compat loop).
"""

from __future__ import annotations

from typing import Any, Callable

_WORKFLOW_PROVIDER_GETTER: Callable[..., Any] | None = None


def register_workflow_provider_getter(getter: Callable[..., Any]) -> None:
    global _WORKFLOW_PROVIDER_GETTER
    _WORKFLOW_PROVIDER_GETTER = getter


def get_workflow_provider(*args: Any, **kwargs: Any) -> Any:
    getter = _WORKFLOW_PROVIDER_GETTER
    if getter is None:
        import importlib

        llm_runtime = importlib.import_module("core.llm_runtime")
        getter = llm_runtime.get_workflow_provider
    return getter(*args, **kwargs)
