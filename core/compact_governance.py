"""Compatibility shim; implementation lives in ``core/compaction.governance``."""

from __future__ import annotations

from core.compaction.governance import *  # noqa: F401,F403
from core import compaction as _pkg

def __getattr__(name: str):
    import importlib
    return getattr(importlib.import_module("core.compaction.governance"), name)
