"""Typed MCP connection handover controller (states in ``handover_state``).

The rich successor to :mod:`core.extension_api.mcp_session`: states are
payload-carrying dataclasses, lifecycle events carry stage × reason × outcome,
claim recovery has an independent bounded policy, and an async telemetry sink
never blocks handover.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from core.extension_api.handover_state import (
    Accepted,
    Active,
    AsyncTelemetrySink,
    ClaimRecoveryExhausted,
    ClaimRecoveryPolicy,
    Closed,
    Connecting,
    Draining,
    HandoverOutcome,
    HandoverReason,
    HandoverStage,
    HandoverState,
    HandoverTransitionError,
    LegacyConnected,
    LifecycleEvent,
    LifecycleTelemetrySink,
    Preparing,
    Reclaiming,
    Verifying,
)
from core.extension_api.mcp_protocol import (
    JSONRPC_VERSION,
    ProtocolError,
    extract_session_id,
)
from core.extension_api.registration import Registration


class HandoverController:
    """Drives typed handover states and emits three-axis lifecycle events."""

    def __init__(
        self,
        *,
        account_id: str = "",
        telemetry: Callable[[LifecycleEvent], None] | LifecycleTelemetrySink | None = None,
        claim_policy: ClaimRecoveryPolicy | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.account_id = account_id
        self.claim_policy = claim_policy or ClaimRecoveryPolicy()
        self._sink = telemetry
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._state: HandoverState = Closed()
        self._events: list[LifecycleEvent] = []
        self._subs: dict[int, Callable[[LifecycleEvent], None]] = {}
        self._next_sub = 0
        self._claim_started: float | None = None
        self._claim_attempts = 0

    @property
    def state(self) -> HandoverState:
        with self._lock:
            return self._state

    @property
    def history(self) -> tuple[LifecycleEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def subscribe(self, callback: Callable[[LifecycleEvent], None]) -> Registration:
        if not callable(callback):
            raise TypeError("subscriber must be callable")
        with self._lock:
            key = self._next_sub
            self._next_sub += 1
            self._subs[key] = callback

        def _revoke() -> None:
            with self._lock:
                self._subs.pop(key, None)

        return Registration(_revoke=_revoke, name="handover-lifecycle-subscriber")

    def _reset_claim_budget(self) -> None:
        self._claim_started = None
        self._claim_attempts = 0

    def _require(self, action: str, *kinds: str) -> HandoverState:
        if self._state.kind not in kinds:
            raise HandoverTransitionError(action, self._state, "/".join(kinds))
        return self._state

    def _emit(
        self,
        stage: HandoverStage,
        reason: HandoverReason,
        outcome: HandoverOutcome,
        *,
        connection_id: str = "",
        candidate_connection_id: str = "",
        detail: str = "",
    ) -> LifecycleEvent:
        event = LifecycleEvent(
            stage=stage,
            reason=reason,
            outcome=outcome,
            connection_id=connection_id,
            candidate_connection_id=candidate_connection_id,
            detail=detail,
            at=self._clock(),
        )
        self._events.append(event)
        for callback in list(self._subs.values()):
            try:
                callback(event)
            except Exception:  # noqa: BLE001 - subscribers must not break handover
                pass
        if self._sink is not None:
            try:
                if callable(self._sink):
                    self._sink(event)
                else:
                    self._sink.record(event)
            except Exception:  # noqa: BLE001 - telemetry must not break handover
                pass
        return event

    # ------------------------------------------------------------------ actions
    def open(self, candidate_id: str) -> HandoverState:
        with self._lock:
            self._require("open", "closed")
            self._state = Preparing("", candidate_id)
            self._emit(HandoverStage.CANDIDATE, HandoverReason.NEGOTIATED,
                       HandoverOutcome.READY, candidate_connection_id=candidate_id)
            self._state = Verifying(candidate_id)
            self._emit(HandoverStage.CANDIDATE, HandoverReason.READY,
                       HandoverOutcome.ACCEPTED, candidate_connection_id=candidate_id)
            self._state = Accepted(candidate_id)
            self._emit(HandoverStage.ACTIVATION, HandoverReason.READY,
                       HandoverOutcome.ACCEPTED, candidate_connection_id=candidate_id)
            self._state = Active(candidate_id)
            self._emit(HandoverStage.ACTIVATION, HandoverReason.READY,
                       HandoverOutcome.ACTIVATED, connection_id=candidate_id)
            self._reset_claim_budget()
            return self._state

    def open_legacy(self, connection_id: str) -> HandoverState:
        with self._lock:
            self._require("open_legacy", "closed")
            self._state = LegacyConnected(connection_id)
            self._emit(HandoverStage.CANDIDATE, HandoverReason.LEGACY,
                       HandoverOutcome.READY, connection_id=connection_id)
            self._emit(HandoverStage.ACTIVATION, HandoverReason.LEGACY,
                       HandoverOutcome.COMPLETED, connection_id=connection_id)
            self._reset_claim_budget()
            return self._state

    def rotate(self, candidate_id: str) -> HandoverState:
        """Activate a new connection and move the old one to draining."""
        with self._lock:
            current = self._require("rotate", "active", "legacy_connected")
            old = current.connection_id
            if candidate_id == old:
                raise ValueError("candidate connection id must differ from the active one")
            self._state = Preparing(old, candidate_id)
            self._emit(HandoverStage.CANDIDATE, HandoverReason.NEGOTIATED,
                       HandoverOutcome.READY, connection_id=old,
                       candidate_connection_id=candidate_id)
            self._state = Verifying(candidate_id)
            self._emit(HandoverStage.CANDIDATE, HandoverReason.READY,
                       HandoverOutcome.ACCEPTED, connection_id=old,
                       candidate_connection_id=candidate_id)
            self._state = Accepted(candidate_id)
            self._emit(HandoverStage.ACTIVATION, HandoverReason.READY,
                       HandoverOutcome.ACCEPTED, connection_id=old,
                       candidate_connection_id=candidate_id)
            self._state = Active(candidate_id)
            self._emit(HandoverStage.ACTIVATION, HandoverReason.READY,
                       HandoverOutcome.ACTIVATED, connection_id=candidate_id,
                       candidate_connection_id=candidate_id)
            self._state = Draining(candidate_id, old)
            self._emit(HandoverStage.DRAIN, HandoverReason.NEGOTIATED,
                       HandoverOutcome.COMPLETED, connection_id=candidate_id,
                       detail=f"draining {old}")
            self._reset_claim_budget()
            return self._state

    def complete_drain(self) -> HandoverState:
        with self._lock:
            current = self._require("complete_drain", "draining")
            assert isinstance(current, Draining)
            self._state = Active(current.active_connection_id)
            self._emit(HandoverStage.DRAIN, HandoverReason.NEGOTIATED,
                       HandoverOutcome.COMPLETED,
                       connection_id=current.active_connection_id,
                       detail=f"drained {current.draining_connection_id}")
            return self._state

    def drain_failed(
        self, reason: HandoverReason = HandoverReason.GATEWAY_DRAINING
    ) -> HandoverState:
        with self._lock:
            current = self._require("drain_failed", "draining")
            assert isinstance(current, Draining)
            self._state = Active(current.active_connection_id)
            self._emit(HandoverStage.FALLBACK, reason, HandoverOutcome.FAILED,
                       connection_id=current.active_connection_id,
                       detail=f"drain of {current.draining_connection_id} failed")
            return self._state

    def reclaim(self, remaining_sessions: int = 0) -> HandoverState:
        with self._lock:
            current = self._require(
                "reclaim", "active", "legacy_connected", "draining", "reclaiming"
            )
            now = self._clock()
            if self._claim_started is None:
                self._claim_started = now
            elapsed = now - self._claim_started
            attempt = self._claim_attempts + 1
            if not self.claim_policy.allow(attempt, elapsed):
                raise ClaimRecoveryExhausted(attempt, elapsed, self.claim_policy)
            self._claim_attempts = attempt
            cid = current.connection_id
            self._state = Reclaiming(cid, remaining_sessions)
            self._emit(HandoverStage.FALLBACK, HandoverReason.CLIENT_DISCONNECTED,
                       HandoverOutcome.READY, connection_id=cid,
                       detail=f"remaining_sessions={remaining_sessions}")
            return self._state

    def reconnect_failed(
        self,
        reason: HandoverReason = HandoverReason.APPLICATION_UNRESPONSIVE,
        *,
        detail: str = "",
    ) -> HandoverState:
        """A claim attempt failed; stay in ``Reclaiming`` so the budget governs retry."""
        with self._lock:
            current = self._require("reconnect_failed", "reclaiming")
            assert isinstance(current, Reclaiming)
            self._emit(HandoverStage.FALLBACK, reason, HandoverOutcome.FAILED,
                       connection_id=current.connection_id, detail=detail)
            return current

    def reconnect(self, new_connection_id: str) -> HandoverState:
        with self._lock:
            current = self._require("reconnect", "reclaiming")
            assert isinstance(current, Reclaiming)
            self._state = Connecting(current.connection_id)
            self._emit(HandoverStage.FALLBACK, HandoverReason.GATEWAY_DRAINING,
                       HandoverOutcome.READY, connection_id=current.connection_id)
            self._state = Active(new_connection_id)
            self._emit(HandoverStage.ACTIVATION, HandoverReason.READY,
                       HandoverOutcome.ACTIVATED, connection_id=new_connection_id)
            self._reset_claim_budget()
            return self._state

    def fail(
        self,
        reason: HandoverReason = HandoverReason.APPLICATION_UNRESPONSIVE,
        *,
        detail: str = "",
    ) -> HandoverState:
        with self._lock:
            current = self._state
            if isinstance(current, Closed):
                return current
            cid = current.connection_id
            if isinstance(current, Preparing):
                cid = current.candidate_connection_id
            self._state = Closed()
            self._emit(HandoverStage.FALLBACK, reason, HandoverOutcome.FAILED,
                       connection_id=cid, detail=detail)
            self._reset_claim_budget()
            return self._state

    def close(self) -> HandoverState:
        with self._lock:
            current = self._state
            if isinstance(current, Closed):
                return current
            if isinstance(current, Draining):
                self._state = Closed()
                self._emit(HandoverStage.DRAIN, HandoverReason.CLIENT_DISCONNECTED,
                           HandoverOutcome.COMPLETED,
                           connection_id=current.active_connection_id)
            elif isinstance(current, (Active, LegacyConnected)):
                cid = current.connection_id
                self._state = Draining(cid, cid)
                self._emit(HandoverStage.DRAIN, HandoverReason.CLIENT_DISCONNECTED,
                           HandoverOutcome.READY, connection_id=cid)
                self._state = Closed()
                self._emit(HandoverStage.DRAIN, HandoverReason.CLIENT_DISCONNECTED,
                           HandoverOutcome.COMPLETED, connection_id=cid)
            else:
                cid = current.connection_id
                self._state = Closed()
                self._emit(HandoverStage.FALLBACK, HandoverReason.CLIENT_DISCONNECTED,
                           HandoverOutcome.COMPLETED, connection_id=cid)
            self._reset_claim_budget()
            return self._state

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            last = self._events[-1] if self._events else None
            return {
                "account_id": self.account_id,
                "state": self._state.to_dict(),
                "events": len(self._events),
                "last_event": last.to_dict() if last else None,
                "claim_attempts": self._claim_attempts,
                "claim_policy": self.claim_policy.to_dict(),
            }


class LegacyMessageAdapter:
    """Convert between modern MCP envelopes and legacy JSON-RPC 2.0 dicts."""

    @staticmethod
    def to_legacy(
        request_id: Any,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(method, str) or not method:
            raise ProtocolError("invalid_method", "method must be a non-empty string")
        return {
            "jsonrpc": JSONRPC_VERSION,
            "id": request_id,
            "method": method,
            "params": dict(params or {}),
        }

    @staticmethod
    def to_modern(message: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(message, Mapping):
            raise ProtocolError("invalid_message", "message must be a mapping")
        if message.get("jsonrpc") != JSONRPC_VERSION:
            raise ProtocolError("invalid_jsonrpc", "jsonrpc must be '2.0'")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            raise ProtocolError("invalid_method", "method must be a non-empty string")
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, Mapping):
            raise ProtocolError("invalid_params", "params must be an object")
        return {
            "id": message.get("id"),
            "method": method,
            "params": dict(params),
            "session_id": extract_session_id(params),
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
    "HandoverController",
    "HandoverOutcome",
    "HandoverReason",
    "HandoverStage",
    "HandoverState",
    "HandoverTransitionError",
    "LegacyConnected",
    "LegacyMessageAdapter",
    "LifecycleEvent",
    "LifecycleTelemetrySink",
    "Preparing",
    "Reclaiming",
    "Verifying",
]
