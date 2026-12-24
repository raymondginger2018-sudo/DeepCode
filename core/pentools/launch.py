"""Launch GUI security tools on request (detached; never auto-started)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from core.pentools.catalog import require_entry
from core.retools.runner import RetoolError, require_file

CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008

# launcher id -> (tool id, entry key)
LAUNCHABLE: dict[str, tuple[str, str]] = {
    "wireshark": ("wireshark", "gui"),
    "zap": ("zap", "core"),
    "cyberchef": ("cyberchef", "html"),
    "nmap": ("nmap", "ndiff"),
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
    path = require_entry(tool_id, entry_key)
    if key == "cyberchef":
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(path)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "tool": key, "pid": None, "opened": str(path)}
    if key == "zap" and path.suffix.lower() in (".bat", ".cmd"):
        argv = ["cmd.exe", "/c", "start", "", str(path)]
    else:
        argv = [str(path)]
        if target:
            argv.append(str(require_file(target)))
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
