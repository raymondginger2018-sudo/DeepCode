"""Compatibility alias for the service lifecycle module.

The implementation lives in :mod:`app_server.service_lifecycle`; keeping this
module as an alias preserves existing imports and monkeypatch targets while
the app server no longer depends on the CLI package.
"""

from __future__ import annotations

import sys

from app_server import service_lifecycle as _service_lifecycle

sys.modules[__name__] = _service_lifecycle
