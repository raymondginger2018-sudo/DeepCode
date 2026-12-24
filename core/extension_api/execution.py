"""Pausable task and request execution engines (Burp execution model).

``TaskExecutionEngine`` holds the global RUNNING/PAUSED switch; a
``RequestExecutionEngine`` drains a queue of items through a bounded
``ResourcePool``, applies per-item timeouts, streams each result to an
optional handler, and records only what the configured ``Retention`` policy
keeps (the same "keep everything / failures only / none" trade-off Burp's
request engine exposes).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, Self


class ExecutionState(StrEnum):
    RUNNING = "running"
    PAUSED = "paused"


class TaskExecutionEngine:
    """Global pause/resume gate shared by request engines."""

    def __init__(self, state: ExecutionState = ExecutionState.RUNNING) -> None:
        self._state = state
        self._waiters: list[asyncio.Event] = []
        self._lock = asyncio.Lock()

    @property
    def state(self) -> ExecutionState:
        return self._state

    def pause(self) -> None:
        self._state = ExecutionState.PAUSED

    def resume(self) -> None:
        self._state = ExecutionState.RUNNING
        for event in self._waiters:
            event.set()
        self._waiters.clear()

    async def wait_running(self) -> None:
        while self._state is ExecutionState.PAUSED:
            event = asyncio.Event()
            self._waiters.append(event)
            await event.wait()


class Retention(StrEnum):
    KEEP_ALL = "keep_all"
    FAILURES_ONLY = "failures_only"
    SUCCESS_ONLY = "success_only"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class ItemResult[T, R]:
    item: T
    label: str
    response: R | None = None
    ok: bool = True
    error: str | None = None
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "ok": self.ok,
            "error": self.error,
            "duration_ms": round(self.duration_ms, 3),
        }


@dataclass(frozen=True, slots=True)
class ExecutionStats:
    queued: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "queued": self.queued,
            "completed": self.completed,
            "failed": self.failed,
            "cancelled": self.cancelled,
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


@dataclass(slots=True)
class ExecutionRun[T, R]:
    """Handle returned by ``send_all``; carries kept results and stats."""

    results: list[ItemResult[T, R]] = field(default_factory=list)
    stats: ExecutionStats = field(default_factory=ExecutionStats)

    @property
    def ok(self) -> bool:
        return self.stats.failed == 0 and self.stats.cancelled == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "stats": self.stats.to_dict(),
            "results": [r.to_dict() for r in self.results],
        }


class ResponseHandler[T, R](Protocol):
    def on_response(self, result: ItemResult[T, R]) -> Any: ...


class ResourcePool:
    """Bounded concurrency slot pool (async context manager)."""

    def __init__(self, capacity: int) -> None:
        if capacity < 1:
            raise ValueError("ResourcePool capacity must be >= 1")
        self.capacity = capacity
        self._semaphore: asyncio.Semaphore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _sem(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._loop is not loop:
            self._semaphore = asyncio.Semaphore(self.capacity)
            self._loop = loop
        return self._semaphore

    async def __aenter__(self) -> Self:
        await self._sem().acquire()
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._sem().release()


class RequestExecutionEngine[T, R]:
    """Queue items, send them through ``sender`` with bounded concurrency."""

    def __init__(
        self,
        sender: Callable[[T], Awaitable[R]],
        *,
        pool: ResourcePool | None = None,
        task_engine: TaskExecutionEngine | None = None,
        retention: Retention = Retention.KEEP_ALL,
        default_timeout: float | None = None,
    ) -> None:
        if default_timeout is not None and default_timeout <= 0:
            raise ValueError("default_timeout must be positive")
        self._sender = sender
        self._pool = pool or ResourcePool(4)
        self._task_engine = task_engine or TaskExecutionEngine()
        self.retention = retention
        self.default_timeout = default_timeout
        self._queue: list[tuple[T, str]] = []

    @property
    def queued_count(self) -> int:
        return len(self._queue)

    @property
    def task_engine(self) -> TaskExecutionEngine:
        return self._task_engine

    def queue(self, item: T, label: str = "") -> None:
        self._queue.append((item, label or f"item-{len(self._queue)}"))

    def clear_queue(self) -> None:
        self._queue.clear()

    def _keep(self, result: ItemResult[T, R]) -> bool:
        if self.retention is Retention.NONE:
            return False
        if self.retention is Retention.FAILURES_ONLY:
            return not result.ok
        if self.retention is Retention.SUCCESS_ONLY:
            return result.ok
        return True

    async def _notify(
        self, handler: ResponseHandler[T, R] | None, result: ItemResult[T, R]
    ) -> None:
        if handler is None:
            return
        maybe = handler.on_response(result)
        if asyncio.iscoroutine(maybe):
            await maybe

    async def _process_one(
        self,
        item: T,
        label: str,
        timeout: float | None,
        handler: ResponseHandler[T, R] | None,
    ) -> ItemResult[T, R]:
        await self._task_engine.wait_running()
        async with self._pool:
            await self._task_engine.wait_running()
            started = time.perf_counter()
            try:
                if timeout is not None:
                    response = await asyncio.wait_for(self._sender(item), timeout)
                else:
                    response = await self._sender(item)
                result: ItemResult[T, R] = ItemResult(
                    item=item,
                    label=label,
                    response=response,
                    ok=True,
                    duration_ms=(time.perf_counter() - started) * 1000,
                )
            except TimeoutError:
                result = ItemResult(
                    item=item,
                    label=label,
                    ok=False,
                    error=f"timed out after {timeout}s",
                    duration_ms=(time.perf_counter() - started) * 1000,
                )
            except asyncio.CancelledError:
                result = ItemResult(
                    item=item,
                    label=label,
                    ok=False,
                    error="cancelled",
                    duration_ms=(time.perf_counter() - started) * 1000,
                )
                raise
            except Exception as exc:  # noqa: BLE001 - one item failure is data
                result = ItemResult(
                    item=item,
                    label=label,
                    ok=False,
                    error=f"{type(exc).__name__}: {exc}",
                    duration_ms=(time.perf_counter() - started) * 1000,
                )
        try:
            await self._notify(handler, result)
        except Exception:  # noqa: BLE001 - handler failures must not fail the batch
            from loguru import logger

            logger.exception("response handler failed for {}", label)
        return result

    async def send_all(
        self,
        handler: ResponseHandler[T, R] | None = None,
        timeout: float | None = None,
        items: Iterable[tuple[T, str]] | None = None,
    ) -> ExecutionRun[T, R]:
        """Send queued (or supplied) items, preserving input order in results."""
        if items is None:
            batch = list(self._queue)
            self._queue.clear()
        else:
            batch = [
                (item, label or f"item-{i}") for i, (item, label) in enumerate(items)
            ]
        effective_timeout = timeout if timeout is not None else self.default_timeout
        if effective_timeout is not None and effective_timeout <= 0:
            raise ValueError("timeout must be positive")
        started = time.perf_counter()
        tasks = [
            asyncio.create_task(
                self._process_one(item, label, effective_timeout, handler)
            )
            for item, label in batch
        ]
        cancelled = 0
        try:
            raw = await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                if not task.done():
                    task.cancel()
            cancelled = sum(1 for task in tasks if task.cancelled())
            raise
        kept = [r for r in raw if self._keep(r)]
        failed = sum(1 for r in raw if not r.ok)
        stats = ExecutionStats(
            queued=len(batch),
            completed=len(raw) - failed,
            failed=failed,
            cancelled=cancelled,
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )
        return ExecutionRun(results=kept, stats=stats)


__all__ = [
    "ExecutionRun",
    "ExecutionState",
    "ExecutionStats",
    "ItemResult",
    "RequestExecutionEngine",
    "ResourcePool",
    "ResponseHandler",
    "Retention",
    "TaskExecutionEngine",
]
