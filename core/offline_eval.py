"""Compatibility shim; implementation lives in ``core/eval.offline_eval``."""

from __future__ import annotations

from core.eval.offline_eval import *  # noqa: F401,F403
from core import eval as _pkg

def __getattr__(name: str):
    import importlib
    return getattr(importlib.import_module("core.eval.offline_eval"), name)
