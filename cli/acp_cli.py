"""``deepcode acp`` — run the Agent Client Protocol server over stdio.

Editors (Zed, JetBrains, Neovim, Emacs) launch this as an ACP agent. The ACP
SDK is an optional dependency, so a missing install is reported here rather
than as a traceback from the dispatch table in ``deepcode.py``.
"""

from __future__ import annotations

import sys

_MISSING_HINT = (
    "ACP support needs the optional dependency "
    "'agent-client-protocol'. Install it with: pip install .[acp]"
)


def run(argv: list[str] | None = None) -> int:
    try:
        from app_server.acp_agent import main as acp_main
    except ImportError as exc:
        if (exc.name or "").startswith("acp"):
            print(_MISSING_HINT, file=sys.stderr)
            return 2
        raise
    return acp_main(argv)


if __name__ == "__main__":
    raise SystemExit(run())
