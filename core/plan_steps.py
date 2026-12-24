"""Compatibility shim; implementation lives in ``core/agent_runtime.plan_steps``."""

from __future__ import annotations

from core.agent_runtime.plan_steps import *  # noqa: F401,F403
from core import agent_runtime as _pkg

def __getattr__(name: str):
    import importlib
    return getattr(importlib.import_module("core.agent_runtime.plan_steps"), name)
