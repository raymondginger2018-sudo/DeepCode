"""Agent lifecycle helpers: retry classification, ensemble quiescence, and
pre-call prompt hooks.

Borrowed from OpenHands ``rate-limit-retry.ts`` (classify retryable errors,
jittered 429 backoff), oss-crs lifecycle sidecar (wait for all producers to
exit before signaling ready, record start time first), and oss-crs
``oss_crs_mcp_hook.py`` (idempotent system-prompt hook with sentinel).
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
BASE_RETRY_DELAY_MS = 1000
MAX_RETRY_DELAY_MS = 30_000
DEFAULT_MAX_RETRIES = 3
RATE_LIMIT_MULTIPLIER = 2


def is_retryable_status(status: int | None, *, network_error: bool = False) -> bool:
    if network_error or status is None:
        return True
    return int(status) in RETRYABLE_STATUS


def retry_delay_ms(
    attempt: int,
    *,
    status: int | None = None,
    base_ms: int = BASE_RETRY_DELAY_MS,
    max_ms: int = MAX_RETRY_DELAY_MS,
    jitter: float | None = None,
) -> int:
    """Exponential delay with jitter; 429 gets an extra multiplier."""

    n = max(0, int(attempt))
    delay = base_ms * (2**n)
    if status == 429:
        delay *= RATE_LIMIT_MULTIPLIER
    capped = min(max_ms, delay)
    r = random.random() if jitter is None else max(0.0, min(1.0, jitter))
    return int(capped * (0.5 + r * 0.5))


def retry_delay_seconds(
    attempt: int,
    *,
    base_s: float = 30.0,
    cap_s: float | None = None,
    jitter: int = 0,
    rng: random.Random | None = None,
) -> float:
    """Shared exponential retry delay (R4 bench / R6 fuzzgen converge here)."""

    delay = float(base_s) * (2 ** max(0, int(attempt)))
    if jitter:
        chooser = rng or random
        delay += float(chooser.randint(1, max(1, int(jitter))))
    if cap_s is not None:
        delay = min(delay, float(cap_s))
    return delay


@dataclass
class RetryPolicy:
    max_retries: int = DEFAULT_MAX_RETRIES
    base_ms: int = BASE_RETRY_DELAY_MS
    max_ms: int = MAX_RETRY_DELAY_MS

    def attempt(self, attempt: int, status: int | None = None) -> dict[str, Any]:
        attempt = int(attempt)
        if status is not None and not is_retryable_status(status):
            return {"retry": False, "delay_ms": 0, "reason": f"non-retryable status {status}"}
        if attempt >= self.max_retries:
            return {"retry": False, "delay_ms": 0, "reason": "max_retries reached"}
        return {
            "retry": True,
            "delay_ms": retry_delay_ms(attempt, status=status, base_ms=self.base_ms, max_ms=self.max_ms),
            "reason": "retryable",
        }


@dataclass
class QuiescenceGate:
    """Signals ready only after every watched producer has stopped."""

    watched: tuple[str, ...] = ()
    running: set[str] = field(default_factory=set)
    exited: set[str] = field(default_factory=set)
    started_at: float | None = None
    ready: bool = False

    def __post_init__(self) -> None:
        self.running = set(self.watched)
        self.exited = set()

    def mark_started(self, timestamp: float) -> None:
        self.started_at = timestamp
        self._refresh()

    def mark_exited(self, name: str) -> None:
        if name in self.watched:
            self.running.discard(name)
            self.exited.add(name)
        self._refresh()

    def _refresh(self) -> None:
        if self.started_at is not None and not self.running:
            self.ready = True

    def state(self) -> dict[str, Any]:
        return {
            "ready": self.ready and self.started_at is not None,
            "running": sorted(self.running),
            "exited": sorted(self.exited),
            "started_at": self.started_at,
        }


@dataclass
class PreCallHook:
    """Idempotent system-prompt injection guarded by a sentinel string."""

    instruction: str
    sentinel: str
    applied: int = 0

    def apply(self, system_prompt: str) -> str:
        base = system_prompt or ""
        if self.sentinel and self.sentinel in base:
            return base
        self.applied += 1
        return f"{base}\n\n{self.instruction}".strip()

    def apply_to_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        injected = False
        for msg in messages:
            if msg.get("role") == "system" and not injected:
                out.append({**msg, "content": self.apply(str(msg.get("content", "")))})
                injected = True
            else:
                out.append(dict(msg))
        if not injected:
            out.insert(0, {"role": "system", "content": self.apply("")})
        return out


# ---------------------------------------------------------------------------
# Scan-agent retry backoff and stall timeout
# ---------------------------------------------------------------------------
# Design pattern re-implemented for DEEPCODE after studying Claude Security
# plugin ideas (proprietary; ideas only): delegated scan agents retry with a
# fixed escalating backoff table (8s, 25s, 90s, 180s) with hash jitter, and a
# stalled agent is timed out after 10 minutes.

SCAN_RETRY_BACKOFF_MS: tuple[int, ...] = (8000, 25000, 90000, 180000)
SCAN_STALL_TIMEOUT_S = 600


def scan_retry_backoff_ms(attempt: int, *, key: str = "", jitter_ratio: float = 0.15) -> int:
    """Backoff for retry ``attempt`` (0-based) with deterministic FNV-hash jitter."""

    table = SCAN_RETRY_BACKOFF_MS
    base = table[max(0, min(len(table) - 1, int(attempt)))]
    if not key or jitter_ratio <= 0:
        return base
    digest = 2166136261
    for byte in str(key).encode("utf-8"):
        digest = ((digest ^ byte) * 16777619) & 0xFFFFFFFF
    fraction = (digest % 1000) / 1000.0
    return int(base * (1.0 + jitter_ratio * fraction))


def is_stalled(elapsed_s: float, *, timeout_s: float = SCAN_STALL_TIMEOUT_S) -> bool:
    """A delegated agent with no progress for the stall window is timed out."""

    return float(elapsed_s) >= float(timeout_s)
