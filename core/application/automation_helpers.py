"""Pure helpers and bounds shared by AutomationService.

Extracted from :mod:`core.application.automation_service` (2026-09-06).  The
service re-imports these names, so behaviour and external imports are
unchanged.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from core.application.errors import InvalidArgumentError
from core.domain.automation import (
    AutomationActivationStatus,
    AutomationRun,
    AutomationRunStatus,
    AutomationScheduleKind,
    AutomationStatus,
)
from core.domain.common import new_id, utc_now
from core.domain.turn import Turn, TurnStatus
from core.persistence.serde import dump_datetime

MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 366 * 24 * 60 * 60
MAX_AUTOMATION_NAME = 120
MAX_AUTOMATION_PROMPT = 16_384
MAX_OCCURRENCE_KEY = 255
MAX_AUTOMATION_PAGE_SIZE = 500


def _run_from_turn(
    run: AutomationRun,
    turn: Turn,
    *,
    terminal_from_turn: bool = True,
) -> AutomationRun:
    if turn.status is TurnStatus.QUEUED:
        status = AutomationRunStatus.QUEUED
    elif turn.status is TurnStatus.RUNNING:
        status = AutomationRunStatus.RUNNING
    elif turn.status is TurnStatus.WAITING_APPROVAL:
        status = AutomationRunStatus.WAITING
    elif not terminal_from_turn:
        status = AutomationRunStatus.BLOCKED
    elif turn.status is TurnStatus.COMPLETED:
        status = AutomationRunStatus.COMPLETED
    elif turn.status is TurnStatus.INTERRUPTED:
        status = AutomationRunStatus.INTERRUPTED
    else:
        status = AutomationRunStatus.FAILED
    detail = (
        ""
        if status
        in {
            AutomationRunStatus.QUEUED,
            AutomationRunStatus.RUNNING,
            AutomationRunStatus.WAITING,
        }
        else turn.error_message or turn.stop_reason or run.detail
    )
    return replace(
        run,
        status=status,
        started_at=run.started_at
        or (
            max(run.created_at, turn.started_at)
            if turn.started_at is not None
            else None
        ),
        completed_at=(
            max(run.created_at, turn.completed_at)
            if status.is_terminal
            and terminal_from_turn
            and turn.completed_at is not None
            else None
        ),
        detail=detail[:2_000],
        updated_at=max(
            run.updated_at,
            turn.completed_at or turn.started_at or run.updated_at,
        ),
    )


def _clean_name(value: str) -> str:
    clean = value.strip()
    if not clean:
        raise InvalidArgumentError("automation name must not be empty")
    if len(clean) > MAX_AUTOMATION_NAME:
        raise InvalidArgumentError(
            f"automation name must be at most {MAX_AUTOMATION_NAME} characters"
        )
    return clean


def _clean_prompt(value: str) -> str:
    clean = value.strip()
    if not clean:
        raise InvalidArgumentError("automation prompt must not be empty")
    if len(clean) > MAX_AUTOMATION_PROMPT:
        raise InvalidArgumentError(
            f"automation prompt must be at most {MAX_AUTOMATION_PROMPT} characters"
        )
    return clean


def _validated_interval(
    kind: AutomationScheduleKind,
    interval_seconds: int | None,
) -> int | None:
    if kind is AutomationScheduleKind.MANUAL:
        return None
    if (
        isinstance(interval_seconds, bool)
        or not isinstance(interval_seconds, int)
        or not MIN_INTERVAL_SECONDS <= interval_seconds <= MAX_INTERVAL_SECONDS
    ):
        raise InvalidArgumentError("intervalSeconds must be between 60 and 31622400")
    return interval_seconds


def _validate_page(*, limit: int, offset: int) -> None:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_AUTOMATION_PAGE_SIZE
    ):
        raise InvalidArgumentError("automation page limit must be 1-500")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise InvalidArgumentError("automation page offset must be non-negative")


def _validated_activation_status(
    status: AutomationActivationStatus | None,
) -> AutomationStatus | None:
    if status is None:
        return None
    try:
        activation_status = AutomationActivationStatus(status)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError("status must be enabled or paused") from exc
    return AutomationStatus(activation_status.value)


def _manual_occurrence_key(request_id: str | None) -> str:
    if request_id is None:
        return new_id("areq")
    clean = request_id.strip()
    if not clean:
        raise InvalidArgumentError("requestId must not be empty")
    if len(clean) > MAX_OCCURRENCE_KEY:
        raise InvalidArgumentError(
            f"requestId must be at most {MAX_OCCURRENCE_KEY} characters"
        )
    return clean


def _scheduled_occurrence_key(scheduled_for: datetime) -> str:
    normalized = scheduled_for.astimezone(UTC)
    return f"scheduled:{dump_datetime(normalized)}"


def _not_before(value: datetime) -> datetime:
    """Return a wall-clock timestamp without moving durable state backwards."""

    return max(value, utc_now())
