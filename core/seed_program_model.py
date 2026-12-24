"""Compatibility shim; implementation lives in :mod:`deepcode_security.seed_program_model`."""

from __future__ import annotations

from deepcode_security import seed_program_model as _impl
from deepcode_security.seed_program_model import *  # noqa: F401,F403

if hasattr(_impl, "__all__"):
    __all__ = _impl.__all__


def __getattr__(name: str):
    return getattr(_impl, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_impl)))
