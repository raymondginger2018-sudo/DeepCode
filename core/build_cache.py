"""Content-addressed build/test dedupe with in-flight coalescing.

Borrowed from oss-crs ``oss_crs_builder_server.py``: ``_make_build_id`` hashes
project + sanitizer + patch; identical in-flight or succeeded jobs return the
existing result; failed jobs are **not** cached so the same patch can be
retried.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


def make_build_id(
    *,
    project: str,
    sanitizer: str = "",
    patch: str = "",
    extra: str = "",
) -> str:
    h = hashlib.sha256()
    for part in (project, sanitizer, patch, extra):
        h.update(part.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:24]


@dataclass
class BuildCache:
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    in_flight: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self, build_id: str) -> dict[str, Any] | None:
        with self.lock:
            return self.results.get(build_id)

    def run(
        self,
        build_id: str,
        fn: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        """Return cached success, coalesce in-flight work, else run and cache."""

        with self.lock:
            cached = self.results.get(build_id)
            if cached is not None:
                return {**cached, "cached": True, "coalesced": False}
            if build_id in self.in_flight:
                return {
                    "build_id": build_id,
                    "status": "in_flight",
                    "coalesced": True,
                    "cached": False,
                }
            self.in_flight.add(build_id)
        try:
            outcome = fn()
        except Exception as exc:  # noqa: BLE001 - failures are not cached
            with self.lock:
                self.in_flight.discard(build_id)
            return {
                "build_id": build_id,
                "status": "failed",
                "error": str(exc),
                "cached": False,
                "coalesced": False,
            }
        ok = bool(outcome.get("ok", outcome.get("status") == "success"))
        with self.lock:
            self.in_flight.discard(build_id)
            if ok:
                self.results[build_id] = dict(outcome)
        return {
            **outcome,
            "build_id": build_id,
            "status": outcome.get("status", "success" if ok else "failed"),
            "cached": False,
            "coalesced": False,
        }

    def clear(self) -> None:
        with self.lock:
            self.results.clear()
            self.in_flight.clear()


class JobDeduplicator:
    """Small helper mirroring the dedupe contract without threads."""

    def __init__(self) -> None:
        self.started: dict[str, dict[str, Any]] = {}

    def begin(self, build_id: str) -> str:
        if build_id in self.started:
            state = self.started[build_id].get("status")
            if state == "success":
                return "cached"
            if state == "in_flight":
                return "coalesced"
        self.started[build_id] = {"status": "in_flight"}
        return "run"

    def finish(self, build_id: str, ok: bool, result: dict[str, Any] | None = None) -> None:
        self.started[build_id] = {"status": "success" if ok else "failed", **(result or {})}
