"""Read-side Turn queries and TurnSnapshot extracted from TurnService."""

from __future__ import annotations

import time
from dataclasses import dataclass

from core.application.errors import (
    ConflictError,
    ThreadNotFoundError,
    TurnNotFoundError,
)
from core.application.turn_input_service import TurnInputReceipt
from core.domain.approval import Approval
from core.domain.item import Item, ItemKind
from core.domain.message_provenance import ClientSurface
from core.domain.turn import Turn
from core.persistence.execution_repository import (
    ApprovalRepository,
    ItemRepository,
    TurnRepository,
)
from core.persistence.thread_repository import ThreadRepository

_DURABLE_STATE_POLL_INTERVAL = 0.1


@dataclass(frozen=True, slots=True)
class TurnSnapshot:
    turn: Turn
    items: tuple[Item, ...]
    approvals: tuple[Approval, ...]


class TurnQueryMixin:
    def read(self, turn_id: str) -> TurnSnapshot:
        with self.database.read() as connection:
            turn = TurnRepository(connection).get(turn_id)
            if turn is None:
                raise TurnNotFoundError(f"turn not found: {turn_id}")
            items = ItemRepository(connection).list_for_turn(turn_id)
            approvals = ApprovalRepository(connection).list_for_turn(turn_id)
        return TurnSnapshot(
            turn,
            tuple(self.live_items.overlay(item) for item in items),
            tuple(approvals),
        )

    def active_for_thread(self, thread_id: str) -> Turn | None:
        with self.database.read() as connection:
            if ThreadRepository(connection).get(thread_id) is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            return TurnRepository(connection).active_for_thread(thread_id)

    def executing_for_thread(self, thread_id: str) -> Turn | None:
        with self.database.read() as connection:
            if ThreadRepository(connection).get(thread_id) is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            return TurnRepository(connection).executing_for_thread(thread_id)

    def list_for_thread(
        self,
        thread_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
        state: str = "all",
    ) -> tuple[Turn, ...]:
        """Return the durable Turn queue in ordinal order for client status UI."""

        with self.database.read() as connection:
            if ThreadRepository(connection).get(thread_id) is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            turns = TurnRepository(connection).list_for_thread(
                thread_id, limit=limit, offset=offset, state=state
            )
        return tuple(turns)

    def list_for_goal(self, thread_id: str, goal_id: str) -> tuple[Turn, ...]:
        with self.database.read() as connection:
            if ThreadRepository(connection).get(thread_id) is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            turns = TurnRepository(connection).list_for_goal(thread_id, goal_id)
        return tuple(turns)

    def may_resume_queued_after_restart(self, turn: Turn) -> bool:
        """Resume user Queue, never an automatic Goal continuation."""

        if turn.goal_id is None:
            return True
        with self.database.read() as connection:
            return any(
                item.kind is ItemKind.USER_MESSAGE
                and item.payload.get("source") == "queue"
                for item in ItemRepository(connection).list_for_turn(turn.id)
            )

    def read_input(self, thread_id: str, message_id: str) -> Item | None:
        return self.turn_inputs.read(thread_id, message_id)

    def steer(
        self,
        thread_id: str,
        *,
        expected_turn_id: str,
        prompt: str,
        message_id: str,
        client_surface: ClientSurface = ClientSurface.INTERNAL,
    ) -> TurnInputReceipt:
        """Deliver a follow-up to exactly one executing Turn."""

        return self.turn_inputs.steer(
            thread_id,
            expected_turn_id=expected_turn_id,
            prompt=prompt,
            message_id=message_id,
            client_surface=client_surface,
        )

    def wait_until_terminal(
        self,
        turn_id: str,
        *,
        timeout: float = 5.0,
    ) -> Turn | None:
        """Wait for one final-closing Turn without polling or changing it."""

        if timeout < 0:
            raise ValueError("timeout must not be negative")
        deadline = time.monotonic() + timeout
        with self._terminal_condition:
            while True:
                current = self.read(turn_id).turn
                if current.status.is_terminal:
                    return current
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._terminal_condition.wait(
                    min(remaining, _DURABLE_STATE_POLL_INTERVAL)
                )

    def inject_goal_update(
        self,
        turn_id: str,
        *,
        message_id: str,
        goal_id: str,
        objective: str,
    ) -> bool:
        return self.turn_inputs.inject_goal_update(
            turn_id,
            message_id=message_id,
            goal_id=goal_id,
            objective=objective,
        )

    def conversation_count(self, thread_id: str) -> int:
        with self.database.read() as connection:
            if ThreadRepository(connection).get(thread_id) is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            return ItemRepository(connection).conversation_count(thread_id)

    def clear_live_context(self, thread_id: str) -> None:
        """Clear resident model context without rewriting canonical Session data."""

        if self.active_for_thread(thread_id) is not None:
            raise ConflictError("cannot clear context while a Turn is active")
        self.session_runtimes.clear_live_history(thread_id)
