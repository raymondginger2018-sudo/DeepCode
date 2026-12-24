"""Turn checkpoint, rewind, edit, and compaction mixin for TurnService."""

from __future__ import annotations

from __future__ import annotations

from dataclasses import replace
from typing import Any

from core.application.errors import (
    ConflictError,
    InvalidArgumentError,
    ThreadNotFoundError,
)
from core.application.execution_registry import (
    ExecutionRegistryClosed,
)
from core.application.views import (
    item_view,
)
from core.domain.common import utc_now
from core.domain.execution_profile import ExecutionSelection
from core.domain.item import ItemKind, ItemStatus
from core.domain.thread import ThreadStatus
from core.persistence.execution_repository import (
    ItemRepository,
    TurnRepository,
)
from core.persistence.thread_repository import ThreadRepository


class TurnContextMixin:
    def restore_checkpoint(self, thread_id: str, snapshot_id: str) -> dict[str, int]:
        """Revert workspace files to a Turn's per-file checkpoint.

        ``snapshot_id`` is the Turn id (what the user item carries). A legacy
        short git revision is still accepted for workspaces that used the old
        whole-tree snapshots.
        """
        if self.active_for_thread(thread_id) is not None:
            raise ConflictError("cannot restore code while a Turn is active")
        with self.database.read() as connection:
            thread = ThreadRepository(connection).get(thread_id)
        if thread is None:
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        if snapshot_id.startswith("turn_"):
            from core.harness import checkpoints

            return {"restored": checkpoints.restore(thread_id, snapshot_id)}
        from core.harness.snapshot import Snapshotter

        Snapshotter(thread.workspace_path).restore(snapshot_id)
        return {"restored": -1}

    def truncate_context(
        self, thread_id: str, before_message_id: str
    ) -> dict[str, int]:
        """Rewind a thread to just before one of its user messages.

        Deletes the target Turn and everything after it (items, approvals,
        workflows cascade), truncates the canonical Session transcript to the
        matching prefix, and clears the resident model context. Code files are
        untouched — use ``restore_checkpoint`` for those.
        """
        with self.database.read() as connection:
            thread = ThreadRepository(connection).get(thread_id)
            if thread is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            item = ItemRepository(connection).get(before_message_id)
            if (
                item is None
                or item.thread_id != thread_id
                or item.kind is not ItemKind.USER_MESSAGE
            ):
                raise InvalidArgumentError(
                    "undo target must be a user message in this thread"
                )
            target = TurnRepository(connection).get(item.turn_id)
            if target is None:
                raise InvalidArgumentError("undo target Turn is missing")
        if self.active_for_thread(thread_id) is not None:
            raise ConflictError("cannot rewind while a Turn is active")

        with self.database.transaction() as connection:
            removed_ids = {
                str(row[0])
                for row in connection.execute(
                    "SELECT id FROM turns WHERE thread_id = ? AND ordinal >= ?",
                    (thread_id, target.ordinal),
                ).fetchall()
            }
            if not removed_ids:
                return {"removedTurns": 0, "keptMessages": 0}
            placeholders = ",".join("?" for _ in removed_ids)
            connection.execute(
                f"UPDATE resource_leases SET holder_turn_id = NULL, "
                f"holder_turn_epoch = NULL WHERE holder_turn_id IN ({placeholders})",
                tuple(removed_ids),
            )
            connection.execute(
                "DELETE FROM turns WHERE thread_id = ? AND ordinal >= ?",
                (thread_id, target.ordinal),
            )
            threads = ThreadRepository(connection)
            current = threads.get(thread_id)
            if current is not None:
                threads.update(
                    replace(current, status=ThreadStatus.IDLE, updated_at=utc_now())
                )

        keep_messages = 0
        canonical = self.session_store.get_session(thread_id)
        if canonical is not None:
            for message in canonical.messages:
                metadata = message.metadata or {}
                if metadata.get("turnId") in removed_ids:
                    break
                keep_messages += 1
            self.session_store.truncate_history(thread_id, keep_messages)
        try:
            self.session_runtimes.clear_live_history(thread_id)
        except ConflictError:
            pass
        return {"removedTurns": len(removed_ids), "keptMessages": keep_messages}

    def edit_message(self, thread_id: str, item_id: str, text: str) -> dict[str, Any]:
        """Edit the text of one historical assistant message.

        Rewrites the canonical Session record (so the next Turn reads the
        edited text) and the item the UI renders. Only final assistant text is
        editable: thinking and tool-call payloads are not part of the canonical
        transcript, and user prompts are immutable.
        """
        with self.database.read() as connection:
            thread = ThreadRepository(connection).get(thread_id)
            if thread is None:
                raise ThreadNotFoundError(f"thread not found: {thread_id}")
            item = ItemRepository(connection).get(item_id)
            if item is None or item.thread_id != thread_id:
                raise InvalidArgumentError("message not found in this thread")
        if item.kind is not ItemKind.ASSISTANT_MESSAGE:
            raise InvalidArgumentError("only assistant messages can be edited")
        if item.status is not ItemStatus.COMPLETED:
            raise InvalidArgumentError("only completed messages can be edited")
        if self.active_for_thread(thread_id) is not None:
            raise ConflictError("cannot edit history while a Turn is active")
        previous = item.payload.get("text")
        if not self.session_store.edit_message_content(
            thread_id,
            turn_id=item.turn_id,
            role="assistant",
            content=text,
            previous_content=previous if isinstance(previous, str) else None,
        ):
            raise InvalidArgumentError(
                "this message has no canonical transcript record to edit"
            )
        updated = replace(
            item,
            payload={**item.payload, "text": text},
            updated_at=utc_now(),
        )
        with self.database.transaction() as connection:
            ItemRepository(connection).update(updated)
        try:
            self.session_runtimes.mark_stale(thread_id)
        except ConflictError:
            pass
        return {"item": item_view(updated)}

    async def compact_live_context(
        self, thread_id: str, instructions: str | None = None
    ) -> dict[str, Any]:
        """Summarize resident model context on demand (`/compact`).

        Canonical Session data is never rewritten — this is `/clear`'s gentler
        sibling: older turns collapse into a model-written handoff summary
        while recent user input survives verbatim.

        ``instructions`` is the optional focus text from ``/compact <focus>``:
        it is appended to the summarization prompt, not treated as a new turn.
        """
        if self.active_for_thread(thread_id) is not None:
            raise ConflictError("Compaction is unavailable while a Turn is active.")
        with self.database.read() as connection:
            thread = ThreadRepository(connection).get(thread_id)
        if thread is None:
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        # Resolve the Thread's CURRENT selection exactly like a Turn does, so
        # compaction summarizes with the model the user selected — not with
        # whatever the resident runtime was built with before a switch.
        execution_profile = self.llm_configuration.resolve(
            thread.workspace_path,
            ExecutionSelection(
                connection_id=thread.connection_id,
                model_id=thread.model,
                reasoning_effort=thread.reasoning_effort,
                context_window=thread.context_window,
            ),
        )
        return await self.session_runtimes.compact_live_history(
            thread_id,
            execution_profile=execution_profile,
            instructions=instructions,
        )

    def run_compaction(
        self, thread_id: str, instructions: str | None = None
    ) -> dict[str, Any]:
        """`/compact` from a request thread, run on the Turn worker loop.

        The resident agent's provider connections belong to that loop.
        Summarizing on a throwaway loop (``asyncio.run`` on the RPC thread)
        failed its first request on a connection from the worker loop, and
        the retry left a dead connection that failed the next Turn's first
        request too.
        """
        try:
            return self.registry.call(
                lambda: self.compact_live_context(thread_id, instructions)
            )
        except ExecutionRegistryClosed as exc:
            raise ConflictError(
                "Compaction is unavailable while DeepCode is shutting down."
            ) from exc
