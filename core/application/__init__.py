"""Frontend-neutral product use cases."""

from __future__ import annotations

import importlib

from core.application.errors import ApplicationError

__all__ = ["ApplicationError", "DeepCodeApplication"]


def __getattr__(name: str):
    if name == "DeepCodeApplication":
        value = importlib.import_module(
            "core.application.application"
        ).DeepCodeApplication
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
