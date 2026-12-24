"""Launch GUI reverse-engineering tools on request (never auto-started).

Agent-facing tools call the CLI/headless paths; this module only exists so a
human-facing GUI (Cutter, x64dbg, PE-bear, ImHex, dnSpyEx, ...) can be opened
on a specific file when explicitly requested.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any

from core.retools.catalog import require_entry
from core.retools.runner import RetoolError, require_file

CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008

# launcher id -> (tool id in catalog, entry key)
LAUNCHABLE: dict[str, tuple[str, str]] = {
    "cutter": ("cutter", "cutter"),
    "x64dbg": ("x64dbg", "x64dbg"),
    "x32dbg": ("x64dbg", "x32dbg"),
    "systeminformer": ("systeminformer", "systeminformer"),
    "peview": ("systeminformer", "peview"),
    "pe-bear": ("pe-bear", "gui"),
    "die": ("die", "gui"),
    "dependencies": ("dependencies", "gui"),
    "imhex": ("imhex", "gui"),
    "jd-gui": ("jd-gui", "gui"),
    "ilspy": ("ilspy", "gui"),
    "dnspy": ("dnspy", "gui"),
    "procmon": ("sysinternals", "procmon"),
    "procexp": ("sysinternals", "procexp"),
    "autoruns": ("sysinternals", "autoruns"),
    "tcpview": ("sysinternals", "tcpview"),
}


def launch(tool: str, target: str = "", *, args: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
    """Start a GUI tool detached and return its PID (does not wait)."""
    key = (tool or "").strip().lower()
    if key not in LAUNCHABLE:
        raise RetoolError(
            "unknown_gui_tool",
            f"cannot launch {tool!r}; launchable: {', '.join(sorted(LAUNCHABLE))}",
        )
    tool_id, entry_key = LAUNCHABLE[key]
    exe = require_entry(tool_id, entry_key)
    argv = [str(exe)]
    if target:
        path = require_file(target)
        argv.append(str(path))
    if args:
        argv.extend(str(a) for a in args)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
    try:
        proc = subprocess.Popen(argv, **kwargs)
    except OSError as exc:
        raise RetoolError("launch_failed", f"{type(exc).__name__}: {exc}", argv=argv) from exc
    return {"ok": True, "tool": key, "pid": proc.pid, "argv": argv}


__all__ = ["LAUNCHABLE", "launch"]
