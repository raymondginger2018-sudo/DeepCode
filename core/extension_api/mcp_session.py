"""Stateful MCP connection handover machine (Burp ``ConnectionHandoverState``).

An MCP session is an explicitly managed lifecycle: prepare → verify →
accept → connect → active → drain → closed, with a reclaim path for
reconnects. Every transition is validated, emitted as an event, and offered
to telemetry/subscribers. Authentication headers are built from a small set
of modes and are never copied into events or logs.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, Self, runtime_checkable

from loguru import logger

from core.extension_api.registration import Registration


class HandoverPhase(StrEnum):
    PREPARING = "preparing"
    VERIFYING = "verifying"
    ACCEPTED = "accepted"
    CONNECTING = "connecting"
    ACTIVE = "active"
    DRAINING = "draining"
    CLOSED = "closed"
    RECLAIMING = "reclaiming"
    LEGACY_CONNECTED = "legacy_connected"


_ALLOWED: dict[HandoverPhase, frozenset[HandoverPhase]] = {
    HandoverPhase.PREPARING: frozenset({HandoverPhase.VERIFYING, HandoverPhase.CLOSED}),
    HandoverPhase.VERIFYING: frozenset({HandoverPhase.ACCEPTED, HandoverPhase.CLOSED}),
    HandoverPhase.ACCEPTED: frozenset({HandoverPhase.CONNECTING, HandoverPhase.CLOSED}),
    HandoverPhase.CONNECTING: frozenset(
        {HandoverPhase.ACTIVE, HandoverPhase.LEGACY_CONNECTED, HandoverPhase.CLOSED}
    ),
    HandoverPhase.LEGACY_CONNECTED: frozenset(
        {HandoverPhase.ACTIVE, HandoverPhase.DRAINING, HandoverPhase.CLOSED}
    ),
    HandoverPhase.ACTIVE: frozenset({HandoverPhase.DRAINING, HandoverPhase.CLOSED}),
    HandoverPhase.DRAINING: frozenset({HandoverPhase.CLOSED, HandoverPhase.RECLAIMING}),
    HandoverPhase.RECLAIMING: frozenset(
        {HandoverPhase.CONNECTING, HandoverPhase.CLOSED}
    ),
    HandoverPhase.CLOSED: frozenset({HandoverPhase.PREPARING}),
}


class HandoverError(RuntimeError):
    """Connection handover could not complete in the allotted attempts."""

    def __init__(self, message: str, *, phase: HandoverPhase, attempts: int) -> None:
        self.phase = phase
        self.attempts = attempts
        super().__init__(message)


class HandoverStateError(RuntimeError):
    """An illegal phase transition was requested."""


class HandoverAuthError(RuntimeError):
    """Authentication material required by the chosen mode is unavailable."""


class AuthMode(StrEnum):
    NONE = "none"
    BEARER = "bearer"
    FORWARD = "forward"


@dataclass(frozen=True, slots=True)
class AuthConfig:
    mode: AuthMode = AuthMode.NONE
    header_name: str = "Authorization"
    token_env: str = ""
    forward_header_name: str = "X-Forwarded-Authorization"
    token_provider: Callable[[], str] | None = field(default=None, repr=False)

    def build_headers(
        self,
        *,
        incoming_headers: Mapping[str, str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        if self.mode is AuthMode.NONE:
            return {}
        source = os.environ if env is None else env
        if self.mode is AuthMode.BEARER:
            token = ""
            if self.token_provider is not None:
                token = self.token_provider() or ""
            elif self.token_env:
                token = source.get(self.token_env, "")
            if not token:
                raise HandoverAuthError(
                    "bearer auth requires token_provider or a populated token_env"
                )
            return {self.header_name: f"Bearer {token}"}
        # FORWARD: pass through the caller-supplied header (or env fallback).
        headers = {str(k).lower(): str(v) for k, v in (incoming_headers or {}).items()}
        token = headers.get(self.forward_header_name.lower()) or headers.get(
            self.header_name.lower()
        )
        if not token and self.token_env:
            token = source.get(self.token_env, "")
        if not token:
            raise HandoverAuthError("forward auth requires an incoming auth header")
        return {self.header_name: token}


@dataclass(frozen=True, slots=True)
class HandoverPolicy:
    max_attempts: int = 3
    base_backoff_s: float = 0.5
    multiplier: float = 2.0
    max_backoff_s: float = 8.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_backoff_s < 0 or self.max_backoff_s < 0:
            raise ValueError("backoff values must be non-negative")
        if self.multiplier < 1:
            raise ValueError("multiplier must be >= 1")

    def delay_for(self, attempt: int) -> float:
        """Backoff after 1-based ``attempt`` (attempt=1 → base)."""
        delay = self.base_backoff_s * (self.multiplier ** max(0, attempt - 1))
        return float(min(self.max_backoff_s, delay))


@dataclass(frozen=True, slots=True)
class HandoverEvent:
    phase: HandoverPhase
    previous: HandoverPhase
    reason: str = ""
    attempt: int = 0
    detail: str = ""
    at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase.value,
            "previous": self.previous.value,
            "reason": self.reason,
            "attempt": self.attempt,
            "detail": self.detail,
            "at": self.at,
        }


@runtime_checkable
class McpSessionDriver(Protocol):
    async def open(self, headers: Mapping[str, str]) -> None: ...

    async def close(self) -> None: ...

    def is_open(self) -> bool: ...


@runtime_checkable
class HandoverTelemetrySink(Protocol):
    def record_event(self, event: HandoverEvent) -> None: ...


@dataclass
class ListTelemetrySink:
    events: list[HandoverEvent] = field(default_factory=list)

    def record_event(self, event: HandoverEvent) -> None:
        self.events.append(event)


async def _default_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


class ConnectionHandoverManager:
    """Drives one MCP session through the validated handover lifecycle."""

    def __init__(
        self,
        *,
        session_id: str,
        driver: McpSessionDriver,
        account_id: str = "",
        auth: AuthConfig | None = None,
        policy: HandoverPolicy | None = None,
        telemetry: HandoverTelemetrySink | None = None,
        sleep: Callable[[float], Any] | None = None,
    ) -> None:
        if not session_id:
            raise ValueError("session_id is required")
        self.session_id = session_id
        self.account_id = account_id
        self.driver = driver
        self.auth = auth or AuthConfig()
        self.policy = policy or HandoverPolicy()
        self.telemetry = telemetry
        self._sleep = sleep or _default_sleep
        self._phase = HandoverPhase.CLOSED
        self._history: list[HandoverEvent] = []
        self._subscribers: dict[int, Callable[[HandoverEvent], None]] = {}
        self._next_sub = 0
        self._lock = asyncio.Lock()

    @property
    def phase(self) -> HandoverPhase:
        return self._phase

    @property
    def history(self) -> tuple[HandoverEvent, ...]:
        return tuple(self._history)

    def subscribe(self, callback: Callable[[HandoverEvent], None]) -> Registration:
        key = self._next_sub
        self._next_sub += 1
        self._subscribers[key] = callback

        def _revoke() -> None:
            self._subscribers.pop(key, None)

        return Registration(_revoke=_revoke, name="handover-subscriber")

    def _transition(
        self,
        target: HandoverPhase,
        reason: str = "",
        *,
        attempt: int = 0,
        detail: str = "",
    ) -> HandoverEvent:
        if target not in _ALLOWED[self._phase]:
            raise HandoverStateError(
                f"illegal handover transition {self._phase.value} -> {target.value}"
            )
        previous, self._phase = self._phase, target
        event = HandoverEvent(
            phase=target,
            previous=previous,
            reason=reason,
            attempt=attempt,
            detail=detail,
            at=time.monotonic(),
        )
        self._history.append(event)
        if self.telemetry is not None:
            try:
                self.telemetry.record_event(event)
            except Exception:  # noqa: BLE001 - telemetry must not break handover
                logger.exception("handover telemetry sink failed")
        for callback in list(self._subscribers.values()):
            try:
                callback(event)
            except Exception:  # noqa: BLE001
                logger.exception("handover subscriber failed")
        return event

    async def _sleep_backoff(self, attempt: int) -> None:
        delay = self.policy.delay_for(attempt)
        if delay <= 0:
            return
        maybe = self._sleep(delay)
        if asyncio.iscoroutine(maybe):
            await maybe

    async def _safe_close_driver(self) -> None:
        try:
            await self.driver.close()
        except Exception:  # noqa: BLE001 - best effort during failure/reclaim
            logger.debug("MCP driver close failed during handover", exc_info=True)

    async def connect(
        self,
        *,
        incoming_headers: Mapping[str, str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        headers = self.auth.build_headers(incoming_headers=incoming_headers, env=env)
        async with self._lock:
            if self._phase is HandoverPhase.ACTIVE:
                return
            if self._phase is not HandoverPhase.CLOSED:
                raise HandoverStateError(
                    f"connect requires closed session, currently {self._phase.value}"
                )
            last_error = ""
            for attempt in range(1, self.policy.max_attempts + 1):
                self._transition(HandoverPhase.PREPARING, "connect", attempt=attempt)
                self._transition(
                    HandoverPhase.VERIFYING, "verify configuration", attempt=attempt
                )
                self._transition(
                    HandoverPhase.ACCEPTED, "session accepted", attempt=attempt
                )
                self._transition(
                    HandoverPhase.CONNECTING, "opening transport", attempt=attempt
                )
                try:
                    await self.driver.open(headers)
                except Exception as exc:  # noqa: BLE001 - retried then surfaced
                    last_error = f"{type(exc).__name__}: {exc}"
                    await self._safe_close_driver()
                    self._transition(
                        HandoverPhase.CLOSED,
                        "connect failed",
                        attempt=attempt,
                        detail=last_error,
                    )
                    if attempt >= self.policy.max_attempts:
                        break
                    await self._sleep_backoff(attempt)
                    continue
                self._transition(HandoverPhase.ACTIVE, "connected", attempt=attempt)
                return
            raise HandoverError(
                f"MCP handover failed after {self.policy.max_attempts} attempts: {last_error}",
                phase=self._phase,
                attempts=self.policy.max_attempts,
            )

    async def reconnect(
        self,
        *,
        incoming_headers: Mapping[str, str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        headers = self.auth.build_headers(incoming_headers=incoming_headers, env=env)
        async with self._lock:
            if self._phase in (HandoverPhase.ACTIVE, HandoverPhase.LEGACY_CONNECTED):
                self._transition(HandoverPhase.DRAINING, "reconnect requested")
            if self._phase is HandoverPhase.DRAINING:
                await self._safe_close_driver()
                self._transition(HandoverPhase.RECLAIMING, "session reclaimed")
            if self._phase not in (HandoverPhase.CLOSED, HandoverPhase.RECLAIMING):
                raise HandoverStateError(
                    f"reconnect not allowed from {self._phase.value}"
                )
            last_error = ""
            for attempt in range(1, self.policy.max_attempts + 1):
                if self._phase is HandoverPhase.CLOSED:
                    self._transition(
                        HandoverPhase.PREPARING, "reconnect", attempt=attempt
                    )
                    self._transition(
                        HandoverPhase.VERIFYING, "verify configuration", attempt=attempt
                    )
                    self._transition(
                        HandoverPhase.ACCEPTED, "session accepted", attempt=attempt
                    )
                    self._transition(
                        HandoverPhase.CONNECTING, "opening transport", attempt=attempt
                    )
                else:
                    self._transition(
                        HandoverPhase.CONNECTING,
                        "reclaiming transport",
                        attempt=attempt,
                    )
                try:
                    await self.driver.open(headers)
                except Exception as exc:  # noqa: BLE001
                    last_error = f"{type(exc).__name__}: {exc}"
                    await self._safe_close_driver()
                    self._transition(
                        HandoverPhase.CLOSED,
                        "reconnect failed",
                        attempt=attempt,
                        detail=last_error,
                    )
                    if attempt >= self.policy.max_attempts:
                        break
                    await self._sleep_backoff(attempt)
                    continue
                self._transition(HandoverPhase.ACTIVE, "reconnected", attempt=attempt)
                return
            raise HandoverError(
                f"MCP reconnect failed after {self.policy.max_attempts} attempts: {last_error}",
                phase=self._phase,
                attempts=self.policy.max_attempts,
            )

    async def close(self) -> None:
        async with self._lock:
            if self._phase is HandoverPhase.CLOSED:
                return
            if self._phase in (HandoverPhase.ACTIVE, HandoverPhase.LEGACY_CONNECTED):
                self._transition(HandoverPhase.DRAINING, "close requested")
            if self._phase is HandoverPhase.DRAINING:
                await self._safe_close_driver()
                self._transition(HandoverPhase.CLOSED, "closed")
                return
            if self._phase is HandoverPhase.RECLAIMING:
                self._transition(HandoverPhase.CLOSED, "closed")
                return
            self._transition(HandoverPhase.CLOSED, "closed")

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def snapshot(self) -> dict[str, Any]:
        last = self._history[-1] if self._history else None
        return {
            "session_id": self.session_id,
            "account_id": self.account_id,
            "phase": self._phase.value,
            "auth_mode": self.auth.mode.value,
            "events": len(self._history),
            "last_event": last.to_dict() if last else None,
        }


__all__ = [
    "AuthConfig",
    "AuthMode",
    "ConnectionHandoverManager",
    "HandoverAuthError",
    "HandoverError",
    "HandoverEvent",
    "HandoverPhase",
    "HandoverPolicy",
    "HandoverStateError",
    "HandoverTelemetrySink",
    "ListTelemetrySink",
    "McpSessionDriver",
]
