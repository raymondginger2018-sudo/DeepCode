"""In-process diagnostics for the Feishu bridge (``/diag`` command).

Answers "is the bridge alive and actually doing anything?" from the phone:
process uptime, lark ws / app_server RPC state, per-event counters, send
success/fail counts, and the last few breadcrumbs and errors.  These are
precisely the signals that were invisible when a dead ws daemon thread or a
silently-dropped event left the bridge 100% quiet (deepcode-repair 模式 48/49:
零投递零报错 / ws 线程死亡无进程内重连).

Thread model: counters are mutated from the RPC read thread, the lark
callback thread, and the event loop; :meth:`BridgeDiag.snapshot` copies under
one lock and is only called from the loop (the ``/diag`` handler).  No I/O, no
SDK imports — unit-testable offline.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque


def format_duration(seconds: float) -> str:
    """Compact uptime like ``57s`` / ``12m05s`` / ``02:14:07`` / ``3d02:14:07``."""
    total = int(seconds)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d{hours:02d}:{minutes:02d}:{secs:02d}"
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _clock() -> str:
    return time.strftime("%H:%M:%S", time.localtime())


class BridgeDiag:
    """Thread-safe breadcrumb/counter sink; ``snapshot()`` feeds the /diag card."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started = time.time()
        self._counters: dict[str, int] = {}
        self._events: deque[str] = deque(maxlen=8)
        self._errors: deque[str] = deque(maxlen=5)
        self.ws_state = "not started"
        self.rpc_state = "not started"
        self.rpc_reconnects = 0

    def count(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + n

    def event(self, text: str) -> None:
        """Timestamped breadcrumb (connection changes, deliveries, …)."""
        with self._lock:
            self._events.append(f"{_clock()} {text}")

    def error(self, text: str) -> None:
        """Last errors, kept even when a state field was overwritten later."""
        with self._lock:
            self._errors.append(f"{_clock()} {text}")

    def note_ws(self, state: str, *, error: str = "") -> None:
        with self._lock:
            self.ws_state = state
            if error:
                self._errors.append(f"{_clock()} ws {error}")

    def note_rpc(self, state: str) -> None:
        with self._lock:
            self.rpc_state = state

    def note_rpc_reconnect(self) -> None:
        with self._lock:
            self.rpc_reconnects += 1

    def snapshot(self) -> dict:
        """Consistent copy for the /diag card (camelCase like the protocol)."""
        with self._lock:
            return {
                "pid": os.getpid(),
                "uptimeSeconds": round(time.time() - self._started),
                "uptimeText": format_duration(time.time() - self._started),
                "wsState": self.ws_state,
                "rpcState": self.rpc_state,
                "rpcReconnects": self.rpc_reconnects,
                "counters": dict(self._counters),
                "events": list(self._events),
                "errors": list(self._errors),
            }
