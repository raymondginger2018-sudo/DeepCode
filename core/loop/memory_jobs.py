"""Durable memory-maintenance job queue with leases and ownership tokens.

Codex runs memory consolidation and extraction as rows in a SQLite jobs table
rather than fire-and-forget coroutines: a worker claims a job under a time
lease, rows carry the worker id and an ownership token, a dead worker's lease
expires and another worker may take over, and retry attempts are bounded.

This module is the same pattern for DeepCode's canonical database
(``memory_jobs`` table, migration v20):

* :func:`enqueue_job` is idempotent on ``job_key`` (one row per logical job).
* :func:`claim_job` leases the oldest claimable job to a worker and returns
  the ownership token; expired leases are reclaimable, exhausted ones fail.
* :func:`heartbeat_job`, :func:`complete_job` and :func:`fail_job` only act for
  the current ownership token — a worker whose lease was taken over cannot
  overwrite the new owner's result.
* :func:`drain_memory_jobs` is a small async worker loop over injected
  handlers, useful from a scheduler or tests.

All connection-level functions expect the caller to hold a write transaction
(``BEGIN IMMEDIATE``); :func:`drain_memory_jobs` opens one per stage through
``Database.transaction()``.
"""

from __future__ import annotations

import inspect
import json
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "MemoryJob",
    "MemoryJobOutcome",
    "claim_job",
    "complete_job",
    "drain_memory_jobs",
    "enqueue_job",
    "fail_job",
    "heartbeat_job",
    "job_counts",
    "list_jobs",
]

JOB_KINDS = ("extract", "consolidate")
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_LEASE_SECONDS = 120.0
DEFAULT_RETRY_DELAY_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class MemoryJob:
    """One row of ``memory_jobs``."""

    job_id: str
    kind: str
    job_key: str
    workspace: str
    payload: dict[str, Any]
    status: str
    worker_id: str | None
    ownership_token: str | None
    lease_until: float | None
    attempts: int
    max_attempts: int
    retry_at: float | None
    last_error: str | None
    detail: str | None


@dataclass(frozen=True, slots=True)
class MemoryJobOutcome:
    """What :func:`drain_memory_jobs` observed for one claimed job."""

    job_id: str
    kind: str
    job_key: str
    status: str  # done | pending | failed | lost
    detail: str = ""


def _row_to_job(row: Any) -> MemoryJob:
    payload: dict[str, Any] = {}
    raw_payload = row["payload_json"]
    if raw_payload:
        try:
            decoded = json.loads(raw_payload)
        except (TypeError, ValueError):
            decoded = {}
        if isinstance(decoded, dict):
            payload = decoded
    return MemoryJob(
        job_id=str(row["job_id"]),
        kind=str(row["kind"]),
        job_key=str(row["job_key"]),
        workspace=str(row["workspace"]),
        payload=payload,
        status=str(row["status"]),
        worker_id=row["worker_id"],
        ownership_token=row["ownership_token"],
        lease_until=row["lease_until"],
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        retry_at=row["retry_at"],
        last_error=row["last_error"],
        detail=row["detail"],
    )


def _now(now: float | None) -> float:
    return time.time() if now is None else float(now)


def enqueue_job(
    connection: Any,
    *,
    kind: str,
    job_key: str,
    workspace: str,
    payload: Mapping[str, Any] | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    now: float | None = None,
) -> bool:
    """Insert a pending job unless ``job_key`` already exists.

    Returns ``True`` when a new row was inserted. Re-enqueueing the same
    logical job is a no-op, so callers can enqueue on every turn without
    multiplying work.
    """

    if kind not in JOB_KINDS:
        raise ValueError(f"unknown memory job kind: {kind!r}")
    if not job_key.strip():
        raise ValueError("job_key must not be empty")
    if not workspace.strip():
        raise ValueError("workspace must not be empty")
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    timestamp = _now(now)
    cursor = connection.execute(
        """
        INSERT OR IGNORE INTO memory_jobs
            (job_id, kind, job_key, workspace, payload_json, status,
             attempts, max_attempts, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
        """,
        (
            uuid.uuid4().hex,
            kind,
            job_key,
            workspace,
            json.dumps(dict(payload), ensure_ascii=False)
            if payload is not None
            else None,
            int(max_attempts),
            timestamp,
            timestamp,
        ),
    )
    return cursor.rowcount == 1


def _reap_exhausted_leases(connection: Any, timestamp: float) -> None:
    connection.execute(
        """
        UPDATE memory_jobs
        SET status = 'failed',
            ownership_token = NULL,
            lease_until = NULL,
            completed_at = ?,
            updated_at = ?,
            last_error = COALESCE(last_error, 'lease expired')
        WHERE status = 'leased'
          AND lease_until IS NOT NULL
          AND lease_until <= ?
          AND attempts >= max_attempts
        """,
        (timestamp, timestamp, timestamp),
    )


def claim_job(
    connection: Any,
    *,
    worker_id: str,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    kinds: Sequence[str] | None = None,
    workspace: str | None = None,
    now: float | None = None,
) -> MemoryJob | None:
    """Lease the oldest claimable job to ``worker_id``.

    Claimable means pending and due (``retry_at`` is null or passed), or
    leased with an expired lease. Each claim mints a fresh ownership token and
    increments ``attempts``; a job that has used all attempts is not claimed
    (expired exhausted leases are marked ``failed`` first).
    """

    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    if not worker_id.strip():
        raise ValueError("worker_id must not be empty")
    timestamp = _now(now)
    _reap_exhausted_leases(connection, timestamp)

    clauses = [
        "attempts < max_attempts",
        "("
        "(status = 'pending' AND (retry_at IS NULL OR retry_at <= ?))"
        " OR (status = 'leased' AND lease_until IS NOT NULL AND lease_until <= ?)"
        ")",
    ]
    params: list[Any] = [timestamp, timestamp]
    if kinds:
        placeholders = ", ".join("?" for _ in kinds)
        clauses.append(f"kind IN ({placeholders})")
        params.extend(kinds)
    if workspace:
        clauses.append("workspace = ?")
        params.append(workspace)
    row = connection.execute(
        f"""
        SELECT * FROM memory_jobs
        WHERE {' AND '.join(clauses)}
        ORDER BY COALESCE(retry_at, created_at), job_id
        LIMIT 1
        """,
        params,
    ).fetchone()
    if row is None:
        return None

    token = uuid.uuid4().hex
    lease_until = timestamp + float(lease_seconds)
    updated = connection.execute(
        """
        UPDATE memory_jobs
        SET status = 'leased',
            worker_id = ?,
            ownership_token = ?,
            lease_until = ?,
            attempts = attempts + 1,
            retry_at = NULL,
            updated_at = ?
        WHERE job_id = ?
          AND attempts < max_attempts
          AND (
              (status = 'pending' AND (retry_at IS NULL OR retry_at <= ?))
              OR (
                  status = 'leased' AND lease_until IS NOT NULL
                  AND lease_until <= ?
              )
          )
        """,
        (worker_id, token, lease_until, timestamp, row["job_id"], timestamp, timestamp),
    )
    if updated.rowcount != 1:
        return None
    claimed = connection.execute(
        "SELECT * FROM memory_jobs WHERE job_id = ?", (row["job_id"],)
    ).fetchone()
    return _row_to_job(claimed) if claimed is not None else None


def heartbeat_job(
    connection: Any,
    job_id: str,
    ownership_token: str,
    *,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    now: float | None = None,
) -> bool:
    """Extend a held lease; ``False`` when the caller no longer owns the job."""

    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    timestamp = _now(now)
    cursor = connection.execute(
        """
        UPDATE memory_jobs
        SET lease_until = ?, updated_at = ?
        WHERE job_id = ? AND ownership_token = ? AND status = 'leased'
        """,
        (timestamp + float(lease_seconds), timestamp, job_id, ownership_token),
    )
    return cursor.rowcount == 1


def complete_job(
    connection: Any,
    job_id: str,
    ownership_token: str,
    *,
    detail: str = "",
    now: float | None = None,
) -> bool:
    """Mark a held job done; refuses if the ownership token is stale."""

    timestamp = _now(now)
    cursor = connection.execute(
        """
        UPDATE memory_jobs
        SET status = 'done',
            ownership_token = NULL,
            lease_until = NULL,
            detail = ?,
            last_error = NULL,
            completed_at = ?,
            updated_at = ?
        WHERE job_id = ? AND ownership_token = ? AND status = 'leased'
        """,
        (detail or None, timestamp, timestamp, job_id, ownership_token),
    )
    return cursor.rowcount == 1


def fail_job(
    connection: Any,
    job_id: str,
    ownership_token: str,
    *,
    error: str,
    retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
    now: float | None = None,
) -> str | None:
    """Release a held job after a failure.

    Returns the new status (``pending`` for a retry, ``failed`` when attempts
    are exhausted), or ``None`` when the ownership token is stale.
    """

    timestamp = _now(now)
    row = connection.execute(
        """
        SELECT attempts, max_attempts FROM memory_jobs
        WHERE job_id = ? AND ownership_token = ? AND status = 'leased'
        """,
        (job_id, ownership_token),
    ).fetchone()
    if row is None:
        return None
    if int(row["attempts"]) >= int(row["max_attempts"]):
        status = "failed"
        cursor = connection.execute(
            """
            UPDATE memory_jobs
            SET status = 'failed',
                ownership_token = NULL,
                lease_until = NULL,
                last_error = ?,
                completed_at = ?,
                updated_at = ?
            WHERE job_id = ? AND ownership_token = ? AND status = 'leased'
            """,
            (error[:2000], timestamp, timestamp, job_id, ownership_token),
        )
    else:
        status = "pending"
        cursor = connection.execute(
            """
            UPDATE memory_jobs
            SET status = 'pending',
                worker_id = NULL,
                ownership_token = NULL,
                lease_until = NULL,
                retry_at = ?,
                last_error = ?,
                updated_at = ?
            WHERE job_id = ? AND ownership_token = ? AND status = 'leased'
            """,
            (
                timestamp + max(0.0, float(retry_delay_seconds)),
                error[:2000],
                timestamp,
                job_id,
                ownership_token,
            ),
        )
    return status if cursor.rowcount == 1 else None


def job_counts(connection: Any) -> dict[str, int]:
    """Count rows per status (only statuses present in the table)."""

    return {
        str(row["status"]): int(row["total"])
        for row in connection.execute(
            "SELECT status, COUNT(*) AS total FROM memory_jobs GROUP BY status"
        )
    }


def list_jobs(
    connection: Any,
    *,
    status: str | None = None,
    workspace: str | None = None,
) -> list[MemoryJob]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if workspace:
        clauses.append("workspace = ?")
        params.append(workspace)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = connection.execute(
        f"SELECT * FROM memory_jobs {where} ORDER BY created_at, job_id",
        params,
    ).fetchall()
    return [_row_to_job(row) for row in rows]


JobHandler = Callable[[MemoryJob], Any | Awaitable[Any]]


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


async def drain_memory_jobs(
    database: Any,
    handlers: Mapping[str, JobHandler],
    *,
    worker_id: str | None = None,
    max_jobs: int = 10,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
    kinds: Sequence[str] | None = None,
    workspace: str | None = None,
    now_fn: Callable[[], float] | None = None,
) -> list[MemoryJobOutcome]:
    """Claim and run up to ``max_jobs`` due jobs with injected handlers.

    Each handler receives the leased :class:`MemoryJob` (including its
    ownership token) and may be sync or async. A returned value becomes the
    job detail; an exception fails the job (retry until attempts run out).
    If another worker took the lease over while the handler ran, the stale
    completion is refused and reported as ``lost``.
    """

    worker = worker_id or default_worker_id()
    clock = now_fn or time.time
    outcomes: list[MemoryJobOutcome] = []
    for _ in range(max(0, max_jobs)):
        with database.transaction() as connection:
            job = claim_job(
                connection,
                worker_id=worker,
                lease_seconds=lease_seconds,
                kinds=kinds,
                workspace=workspace,
                now=clock(),
            )
        if job is None:
            break
        token = job.ownership_token or ""
        handler = handlers.get(job.kind)
        if handler is None:
            error = f"no handler registered for kind {job.kind!r}"
            with database.transaction() as connection:
                new_status = fail_job(
                    connection,
                    job.job_id,
                    token,
                    error=error,
                    retry_delay_seconds=0.0,
                    now=clock(),
                )
            outcomes.append(
                MemoryJobOutcome(
                    job.job_id, job.kind, job.job_key, new_status or "lost", error
                )
            )
            continue
        try:
            result = handler(job)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # noqa: BLE001 - a handler failure is job data
            error = f"{type(exc).__name__}: {exc}"
            with database.transaction() as connection:
                new_status = fail_job(
                    connection,
                    job.job_id,
                    token,
                    error=error,
                    retry_delay_seconds=retry_delay_seconds,
                    now=clock(),
                )
            outcomes.append(
                MemoryJobOutcome(
                    job.job_id, job.kind, job.job_key, new_status or "lost", error
                )
            )
            continue
        detail = result if isinstance(result, str) else ""
        with database.transaction() as connection:
            completed = complete_job(
                connection, job.job_id, token, detail=detail, now=clock()
            )
        outcomes.append(
            MemoryJobOutcome(
                job.job_id,
                job.kind,
                job.job_key,
                "done" if completed else "lost",
                detail,
            )
        )
    return outcomes
