"""DEEPCODE reverse-engineering toolchain integration (F:\\STUDY\\retools).

Layout:
* ``catalog``   — declarative tool table, path resolution, health/catalog JSON
* ``runner``    — safe subprocess runner (shell=False, timeout, output cap)
* ``binaries``  — radare2/rizin, RetDec, DIE, capa, FLOSS, UPX, Dependencies,
                  Sysinternals, ImHex, pe-sieve/HollowsHunter wrappers
* ``managed``   — dnSpyEx console, de4dot, jadx, CFR, Vineflower, apktool,
                  dex2jar, retools Python venv, Capstone byte disassembly
* ``launch``    — detached launch of GUI tools (Cutter, x64dbg, PE-bear, ...)
* ``bridge``    — registers ``re.*`` namespaces on extension_api.CapabilityBridge

MCP entry point: ``deepcode_security/mcp_servers/retools_mcp_server.py`` (server name
``retools``; tools are exposed as ``mcp__retools__*`` / ``mcp_retools_*``).
"""

from core.retools import binaries, catalog, launch, managed
from core.retools.catalog import TOOLS, catalog as catalog_dict, health
from core.retools.runner import RetoolError

__all__ = [
    "TOOLS",
    "RetoolError",
    "binaries",
    "catalog",
    "catalog_dict",
    "health",
    "launch",
    "managed",
]

def __getattr__(attr: str):
    if attr in ("install_into_host", "register_bridge"):
        from core.retools import bridge
        return getattr(bridge, attr)
    raise AttributeError(attr)
