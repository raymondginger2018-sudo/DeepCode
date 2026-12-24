"""Shared value types and helpers for TurnService and its mixins."""

from __future__ import annotations

import os
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from core.application.turn_queries import TurnSnapshot
from core.domain.event import DomainEvent
from core.domain.item import Item, ItemKind
from core.domain.message_provenance import (
    ClientSurface,
    TurnInputSource,
)
from core.domain.runtime_coordination import ExecutionClass
from core.domain.thread import Thread
from core.domain.turn import Turn
from core.events import Event


TurnSettledListener = Callable[[Turn], None]
ParticipantResultT = TypeVar("ParticipantResultT")
_DURABLE_STATE_POLL_INTERVAL = 0.1
# Waits between attempts to finish a Turn the database refused to finish;
# the last one repeats until it lands. Each attempt already waits out
# SQLite's busy timeout.
_FINISH_RETRY_DELAYS_S = (0.5, 2.0, 10.0)
# One prompt may carry a few screenshots, not an album.
MAX_TURN_IMAGES = 8


def _checkpoints_enabled() -> bool:
    """Per-file code checkpoints; on unless explicitly disabled."""
    value = os.environ.get("DEEPCODE_CHECKPOINTS", "").strip().lower()
    return value not in {"0", "false", "no", "off"}


logger = logging.getLogger(__name__)
# Readable reasons for the agent's own stops, kept on the failed Turn.
_AGENT_STOP_MESSAGES = {
    "no_progress": (
        "The agent stopped: its recent tool calls kept bringing nothing new."
    ),
    "budget_usd": ("The agent stopped: the session's max_budget_usd cap was reached."),
}


def _user_error_text(exc: BaseException) -> str:
    """An exception as a user reads it: its message, not its class."""

    text = str(exc).strip()
    return text or "An unexpected error stopped this turn; see the service log."


@dataclass(frozen=True, slots=True)
class TurnAdmissionContext:
    """One proposed Turn, inspected inside its write transaction.

    ``reservation_id`` is an internal, unforgeable-by-transport capability
    supplied by an owning application service. Admission guards may use the
    shared connection to enforce durable ownership without teaching
    ``TurnService`` about Automation, Workflow, or any future owner type.
    """

    connection: sqlite3.Connection
    thread: Thread
    goal_id: str | None
    goal_turn_settlement_ids: frozenset[str]
    input_source: TurnInputSource
    reservation_id: str | None
    queue_if_busy: bool


TurnAdmissionGuard = Callable[[TurnAdmissionContext], None]


@dataclass(frozen=True, slots=True)
class TurnTransactionContext:
    """Core records visible to a participant inside the Turn transaction.

    The connection is valid only for the duration of the participant callback.
    Participants must use it for every durable sidecar write so an exception can
    roll back the complete submission.
    """

    connection: sqlite3.Connection
    turn: Turn
    user_item: Item
    thread: Thread


@dataclass(frozen=True, slots=True)
class TurnTransactionContribution(Generic[ParticipantResultT]):
    """A participant value plus DomainEvents already appended in its transaction."""

    value: ParticipantResultT
    events: tuple[DomainEvent, ...] = ()


TurnTransactionParticipant = Callable[
    [TurnTransactionContext],
    TurnTransactionContribution[ParticipantResultT],
]


@dataclass(frozen=True, slots=True)
class TurnSubmissionResult(Generic[ParticipantResultT]):
    """A committed Turn snapshot and its durable participant result."""

    snapshot: TurnSnapshot
    participant_result: ParticipantResultT


@dataclass(frozen=True, slots=True)
class _TurnSubmission(Generic[ParticipantResultT]):
    snapshot: TurnSnapshot
    participant: TurnTransactionContribution[ParticipantResultT] | None = None
    duplicate: bool = False
    events: tuple[DomainEvent, ...] = ()
    schedule_now: bool = False
    event_observer: Callable[[Event], None] | None = None


def _retry_origin(snapshot: TurnSnapshot) -> dict[str, str]:
    """Where a retried Turn's prompt came from.

    A retry reuses the prompt but is its own input (``source: retry``), so
    without this a client cannot tell a retried Goal instruction from words
    the user typed. A retry of a retry points at the first Turn retried.
    """
    prompt = next(
        (
            item
            for item in snapshot.items
            if item.kind is ItemKind.USER_MESSAGE and item.ordinal == 1
        ),
        None,
    )
    payload = prompt.payload if prompt is not None else {}
    if payload.get("source") == TurnInputSource.RETRY.value and isinstance(
        payload.get("retryOf"), dict
    ):
        return dict(payload["retryOf"])
    return {
        "turnId": snapshot.turn.id,
        **{
            key: value
            for key in ("source", "client")
            if isinstance(value := payload.get(key), str)
        },
    }


def _execution_class_for(source: TurnInputSource) -> ExecutionClass:
    if source is TurnInputSource.GOAL_CONTINUATION:
        return ExecutionClass.GOAL_CONTINUATION
    return ExecutionClass.INTERACTIVE


def _client_surface_value(value: object) -> str:
    try:
        return ClientSurface(value).value
    except (TypeError, ValueError):
        return ClientSurface.INTERNAL.value
