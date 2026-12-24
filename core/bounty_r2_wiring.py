"""Compatibility shim; implementation lives in :mod:`deepcode_security.bounty_r2_wiring`."""

from __future__ import annotations

from deepcode_security import bounty_r2_wiring as _impl
from deepcode_security.bounty_r2_wiring import *  # noqa: F401,F403

if hasattr(_impl, "__all__"):
    __all__ = _impl.__all__


def __getattr__(name: str):
    return getattr(_impl, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_impl)))
