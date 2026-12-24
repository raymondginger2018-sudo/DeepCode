"""Compatibility shim; implementation lives in :mod:`deepcode_security.mcp_servers.oracle_audit`."""

from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    import runpy

    _ROOT = Path(__file__).resolve().parents[2]
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))

    runpy.run_module("deepcode_security.mcp_servers.oracle_audit", run_name="__main__")
else:
    from deepcode_security.mcp_servers import oracle_audit as _impl

    sys.modules[__name__] = _impl
