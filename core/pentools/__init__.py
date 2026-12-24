"""DEEPCODE security-learning toolchain integration (F:\\STUDY\\pentools).

Layout:
* ``catalog``   — declarative tool table, path resolution, health/catalog JSON
* ``wrappers``  — recon/web/password/network/mobile/blue/framework/reference wrappers
* ``launch``    — detached launch of GUI tools (Wireshark, ZAP, CyberChef)
* ``bridge``    — registers ``pt.*`` namespaces on extension_api.CapabilityBridge

MCP entry point: ``deepcode_security/mcp_servers/pentools_mcp_server.py`` (server name
``pentools``; tools are exposed as ``mcp__pentools__*`` / ``mcp_pentools_*``).
Subprocess safety is shared with ``core.retools.runner``.
"""

from core.pentools import catalog, launch, wrappers
from core.pentools.catalog import TOOLS, catalog as catalog_dict, health
from core.retools.runner import RetoolError as PentoolError

__all__ = [
    "TOOLS",
    "PentoolError",
    "catalog",
    "catalog_dict",
    "health",
    "launch",
    "wrappers",
]

def __getattr__(attr: str):
    if attr in ("install_into_host", "register_bridge"):
        from core.pentools import bridge
        return getattr(bridge, attr)
    raise AttributeError(attr)
