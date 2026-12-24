"""Typed MCP handover states, three-axis lifecycle events and claim policy.

Split out of :mod:`core.extension_api.mcp_handover` so each module stays
small: states are distinct dataclasses carrying connection ids / remaining
session counts (like Burp's sealed ``ConnectionHandoverState`` records), and
lifecycle events carry ``stage`` × ``reason`` × ``outcome``.
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar, Protocol, runtime_checkable


class HandoverStage(StrEnum):
    CANDIDATE = "candidate"
    ACTIVATION = "activation"
    DRAIN = "drain"
    FALLBACK = "fallback"


class HandoverReason(StrEnum):
    NEGOTIATED = "negotiated"
    LEGACY = "legacy"
    DISABLED = "disabled"
    READY = "ready"
    UNSUPPORTED = "unsupported"
    APPLICATION_UNRESPONSIVE = "application_unresponsive"
    GATEWAY_DRAINING = "gateway_draining"
    CLIENT_DISCONNECTED = "client_disconnected"
    INVALID_PAYLOAD = "invalid_payload"
    MISSING_PAYLOAD = "missing_payload"
    UNKNOWN = "unknown"


class HandoverOutcome(StrEnum):
    ACCEPTED = "accepted"
    ACTIVATED = "activated"
    ALREADY_ACTIVATED = "already_activated"
    COMPLETED = "completed"
    FAILED = "failed"
    INVALID = "invalid"
    MISSING = "missing"
    REJECTED = "rejected"
    READY = "ready"
    TIMEOUT = "timeout"


def _require_id(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


@dataclass(frozen=True, slots=True)
class HandoverState:
    kind: ClassVar[str] = "state"

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind}

    @property
    def connection_id(self) -> str:
        return ""


@dataclass(frozen=True, slots=True)
class Preparing(HandoverState):
    active_connection_id: str = ""
    candidate_connection_id: str = ""
    kind: ClassVar[str] = "preparing"

    def __post_init__(self) -> None:
        _require_id(self.candidate_connection_id, "candidate_connection_id")
        if self.active_connection_id:
            _require_id(self.active_connection_id, "active_connection_id")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "active_connection_id": self.active_connection_id,
            "candidate_connection_id": self.candidate_connection_id,
        }


@dataclass(frozen=True, slots=True)
class Verifying(HandoverState):
    connection_id: str = field(default="")
    kind: ClassVar[str] = "verifying"

    def __post_init__(self) -> None:
        _require_id(self.connection_id, "connection_id")

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "connection_id": self.connection_id}


@dataclass(frozen=True, slots=True)
class Accepted(HandoverState):
    connection_id: str = field(default="")
    kind: ClassVar[str] = "accepted"

    def __post_init__(self) -> None:
        _require_id(self.connection_id, "connection_id")

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "connection_id": self.connection_id}


@dataclass(frozen=True, slots=True)
class Active(HandoverState):
    connection_id: str = field(default="")
    kind: ClassVar[str] = "active"

    def __post_init__(self) -> None:
        _require_id(self.connection_id, "connection_id")

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "connection_id": self.connection_id}


@dataclass(frozen=True, slots=True)
class Connecting(HandoverState):
    previous_connection_id: str = ""
    kind: ClassVar[str] = "connecting"

    def __post_init__(self) -> None:
        _require_id(self.previous_connection_id, "previous_connection_id")

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "previous_connection_id": self.previous_connection_id}


@dataclass(frozen=True, slots=True)
class Draining(HandoverState):
    active_connection_id: str = ""
    draining_connection_id: str = ""
    kind: ClassVar[str] = "draining"

    def __post_init__(self) -> None:
        _require_id(self.active_connection_id, "active_connection_id")
        _require_id(self.draining_connection_id, "draining_connection_id")

    @property
    def connection_id(self) -> str:
        return self.active_connection_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "active_connection_id": self.active_connection_id,
            "draining_connection_id": self.draining_connection_id,
        }


@dataclass(frozen=True, slots=True)
class Reclaiming(HandoverState):
    connection_id: str = field(default="")
    remaining_sessions: int = 0
    kind: ClassVar[str] = "reclaiming"

    def __post_init__(self) -> None:
        _require_id(self.connection_id, "connection_id")
        if not isinstance(self.remaining_sessions, int) or self.remaining_sessions < 0:
            raise ValueError("remaining_sessions must be a non-negative int")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "connection_id": self.connection_id,
            "remaining_sessions": self.remaining_sessions,
        }


@dataclass(frozen=True, slots=True)
class Closed(HandoverState):
    kind: ClassVar[str] = "closed"

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind}


@dataclass(frozen=True, slots=True)
class LegacyConnected(HandoverState):
    connection_id: str = field(default="")
    kind: ClassVar[str] = "legacy_connected"

    def __post_init__(self) -> None:
        _require_id(self.connection_id, "connection_id")

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "connection_id": self.connection_id}


class HandoverTransitionError(RuntimeError):
    """An action was requested that the current typed state cannot serve."""

    def __init__(self, action: str, state: HandoverState, expected: str) -> None:
        self.action = action
        self.current = state
        self.expected = expected
        super().__init__(
            f"handover action {action!r} not allowed in state {state.kind!r}"
            f" (expected: {expected})"
        )


@dataclass(frozen=True, slots=True)
class LifecycleEvent:
    stage: HandoverStage
    reason: HandoverReason
    outcome: HandoverOutcome
    connection_id: str = ""
    candidate_connection_id: str = ""
    detail: str = ""
    at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "reason": self.reason.value,
            "outcome": self.outcome.value,
            "connection_id": self.connection_id,
            "candidate_connection_id": self.candidate_connection_id,
            "detail": self.detail,
            "at": self.at,
        }


@runtime_checkable
class LifecycleTelemetrySink(Protocol):
    def record(self, event: LifecycleEvent) -> None: ...


@dataclass(frozen=True, slots=True)
class ClaimRecoveryPolicy:
    """Bounds on claiming/reclaiming a session — separate from reconnect retry."""

    max_attempts: int = 3
    max_elapsed_s: float = 30.0
    base_backoff_s: float = 0.5
    multiplier: float = 2.0
    max_backoff_s: float = 8.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.max_elapsed_s < 0 or self.base_backoff_s < 0 or self.max_backoff_s < 0:
            raise ValueError("claim recovery durations must be non-negative")
        if self.multiplier < 1:
            raise ValueError("multiplier must be >= 1")

    def allow(self, attempt: int, elapsed_s: float) -> bool:
        return 1 <= attempt <= self.max_attempts and 0.0 <= elapsed_s <= self.max_elapsed_s

    def delay_for(self, attempt: int) -> float:
        delay = self.base_backoff_s * (self.multiplier ** max(0, attempt - 1))
        return float(min(self.max_backoff_s, delay))

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_attempts": self.max_attempts,
            "max_elapsed_s": self.max_elapsed_s,
            "base_backoff_s": self.base_backoff_s,
            "multiplier": self.multiplier,
            "max_backoff_s": self.max_backoff_s,
        }


class ClaimRecoveryExhausted(RuntimeError):
    """Claim recovery budgets (attempts or elapsed time) were exhausted."""

    def __init__(self, attempts: int, elapsed_s: float, policy: ClaimRecoveryPolicy) -> None:
        self.attempts = attempts
        self.elapsed_s = elapsed_s
        self.policy = policy
        super().__init__(
            f"claim recovery exhausted after {attempts} attempt(s) in "
            f"{elapsed_s:.3f}s (policy max_attempts={policy.max_attempts}, "
            f"max_elapsed_s={policy.max_elapsed_s})"
        )


class AsyncTelemetrySink:
    """Bounded non-blocking delivery queue in front of a downstream sink."""

    def __init__(
        self,
        sink: Callable[[LifecycleEvent], None] | LifecycleTelemetrySink | None = None,
        *,
        max_queue: int = 256,
    ) -> None:
        if max_queue < 1:
            raise ValueError("max_queue must be >= 1")
        if sink is None:
            self._sink_fn: Callable[[LifecycleEvent], None] = lambda _event: None
        elif callable(sink):
            self._sink_fn = sink
        elif callable(getattr(sink, "record", None)):
            self._sink_fn = sink.record
        else:
            raise TypeError("sink must be callable or expose record(event)")
        self._queue: queue.Queue[LifecycleEvent | None] = queue.Queue(maxsize=max_queue)
        self._cond = threading.Condition()
        self._pending = 0
        self._delivered = 0
        self._dropped = 0
        self._failed = 0
        self._closed = False
        self._thread: threading.Thread | None = None

    def _ensure_worker(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._worker, name="deepcode-handover-telemetry", daemon=True
            )
            self._thread.start()

    def record(self, event: LifecycleEvent) -> None:
        with self._cond:
            if self._closed:
                self._dropped += 1
                return
            try:
                self._queue.put_nowait(event)
            except queue.Full:
                self._dropped += 1
                return
            self._pending += 1
            self._ensure_worker()
            self._cond.notify_all()

    def _worker(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            ok = True
            try:
                self._sink_fn(item)
            except Exception:  # noqa: BLE001 - telemetry must not kill the worker
                ok = False
            with self._cond:
                self._pending = max(0, self._pending - 1)
                if ok:
                    self._delivered += 1
                else:
                    self._failed += 1
                self._cond.notify_all()
            self._queue.task_done()

    def flush(self, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._pending > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def close(self, timeout: float = 2.0) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def stats(self) -> dict[str, int]:
        with self._cond:
            return {
                "pending": self._pending,
                "delivered": self._delivered,
                "dropped": self._dropped,
                "failed": self._failed,
            }


__all__ = [
    "Accepted",
    "Active",
    "AsyncTelemetrySink",
    "ClaimRecoveryExhausted",
    "ClaimRecoveryPolicy",
    "Closed",
    "Connecting",
    "Draining",
    "HandoverOutcome",
    "HandoverReason",
    "HandoverStage",
    "HandoverState",
    "HandoverTransitionError",
    "LegacyConnected",
    "LifecycleEvent",
    "LifecycleTelemetrySink",
    "Preparing",
    "Reclaiming",
    "Verifying",
]
