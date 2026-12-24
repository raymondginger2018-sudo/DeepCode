"""Compatibility shim; implementation lives in :mod:`deepcode_security.independent_verifier`."""

from __future__ import annotations

from deepcode_security import independent_verifier as _impl
from deepcode_security.independent_verifier import *  # noqa: F401,F403

if hasattr(_impl, "__all__"):
    __all__ = _impl.__all__


def __getattr__(name: str):
    return getattr(_impl, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_impl)))
