"""Compatibility shim; implementation lives in :mod:`deepcode_security.dedupe_policy`."""

from __future__ import annotations

from deepcode_security import dedupe_policy as _impl
from deepcode_security.dedupe_policy import *  # noqa: F401,F403

if hasattr(_impl, "__all__"):
    __all__ = _impl.__all__


def __getattr__(name: str):
    return getattr(_impl, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_impl)))
