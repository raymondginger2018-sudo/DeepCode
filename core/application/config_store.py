"""Compatibility re-exports for the configuration store.

The implementation lives in :mod:`core.config_store`, a lower layer shared by
the Skills package and the application services.
"""

from core.config_store import (
    ABSENT_CONFIG_REVISION,
    ConfigRevisionConflict,
    ConfigStore,
    deep_merge,
)

__all__ = [
    "ABSENT_CONFIG_REVISION",
    "ConfigRevisionConflict",
    "ConfigStore",
    "deep_merge",
]
