"""Typed ``exec`` event stream (v2), projected from the durable event queue.

The legacy ``--json`` shape is ``{id, msg}``: a consumer can read one event but
cannot tell which Turn or item it belongs to, and there is no usage total. This
projection adds a thread/turn/item lifecycle without changing the engine: the
runner's events stay authoritative and this module only shapes them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ExecEventProjection:
    """Project runner events into the v2 JSONL contract."""

    thread_id: str
    turn_id: str
    _item_seq: int = 0
    _tool_items: dict[str, str] = field(default_factory=dict)
    _message_items: dict[str, str] = field(default_factory=dict)
    _open_items: dict[str, dict[str, Any]] = field(default_factory=dict)
    _usage: dict[str, int] = field(default_factory=dict)
    _final_text: str | None = None
    completed: bool = False

    def _next_item_id(self) -> str:
        self._item_seq += 1
        return f"item_{self._item_seq}"

    def _envelope(self, event_type: str, **payload: Any) -> dict[str, Any]:
        return {
            "type": event_type,
            "threadId": self.thread_id,
            "turnId": self.turn_id,
            **payload,
        }

    def start(self) -> list[dict[str, Any]]:
        return [
            self._envelope("thread.started"),
            self._envelope("turn.started"),
        ]

    def _open(self, item: dict[str, Any]) -> dict[str, Any]:
        self._open_items[item["id"]] = item
        return self._envelope("item.started", item=item)

    def _complete(self, item_id: str, **changes: Any) -> dict[str, Any] | None:
        item = self._open_items.pop(item_id, None)
        if item is None:
            return None
        item = {**item, "status": "completed", **changes}
        return self._envelope("item.completed", item=item)

    def project(self, event: Any) -> list[dict[str, Any]]:
        msg = getattr(event, "msg", event)
        event_type = getattr(msg, "type", "")
        if event_type == "turn_started":
            return []
        if event_type == "model_usage_recorded":
            for key, value in (getattr(msg, "usage", None) or {}).items():
                try:
                    self._usage[str(key)] = self._usage.get(str(key), 0) + int(value)
                except (TypeError, ValueError):
                    continue
            return []
        if event_type == "tool_started":
            item = {
                "id": self._next_item_id(),
                "type": "tool_call",
                "callId": getattr(msg, "call_id", ""),
                "name": getattr(msg, "name", ""),
                "status": "in_progress",
                "detail": getattr(msg, "detail", ""),
            }
            self._tool_items[item["callId"]] = item["id"]
            return [self._open(item)]
        if event_type == "tool_completed":
            call_id = getattr(msg, "call_id", "")
            item_id = self._tool_items.pop(call_id, None)
            if item_id is None:
                return []
            status = (
                "denied"
                if getattr(msg, "denied", False)
                else "failed"
                if getattr(msg, "is_error", False)
                else "completed"
            )
            completed = self._complete(
                item_id,
                status=status,
                resultPreview=getattr(msg, "result_preview", ""),
            )
            return [completed] if completed is not None else []
        if event_type == "agent_message_delta":
            message_id = getattr(msg, "message_id", None) or "final"
            item_id = self._message_items.get(message_id)
            payloads: list[dict[str, Any]] = []
            if item_id is None:
                item_id = self._next_item_id()
                self._message_items[message_id] = item_id
                payloads.append(
                    self._open(
                        {
                            "id": item_id,
                            "type": "message",
                            "messageId": message_id,
                            "status": "in_progress",
                        }
                    )
                )
            payloads.append(
                self._envelope(
                    "item.updated",
                    itemId=item_id,
                    delta=getattr(msg, "delta", ""),
                )
            )
            return payloads
        if event_type in ("agent_message", "agent_message_completed"):
            if event_type == "agent_message":
                message_id = getattr(msg, "message_id", None) or "final"
            else:
                message_id = getattr(msg, "message_id", None) or "final"
            item_id = self._message_items.pop(message_id, None)
            phase = getattr(msg, "phase", None)
            phase_value = getattr(phase, "value", phase)
            payloads = []
            if item_id is None:
                item_id = self._next_item_id()
                payloads.append(
                    self._open(
                        {
                            "id": item_id,
                            "type": "message",
                            "messageId": message_id,
                            "phase": phase_value,
                            "status": "in_progress",
                        }
                    )
                )
            completed = self._complete(
                item_id,
                text=getattr(msg, "text", ""),
                phase=phase_value,
            )
            if phase_value == "final_answer":
                self._final_text = getattr(msg, "text", "") or self._final_text
            if completed is not None:
                payloads.append(completed)
            return payloads
        if event_type == "error":
            return [
                self._envelope(
                    "error",
                    message=getattr(msg, "message", ""),
                    warning=bool(getattr(msg, "warning", False)),
                    willRetry=False,
                )
            ]
        if event_type == "task_complete":
            return self.finish(
                stop_reason=getattr(msg, "stop_reason", "completed"),
                final_text=getattr(msg, "final_text", None),
            )
        return []

    def finish(
        self, *, stop_reason: str = "completed", final_text: str | None = None
    ) -> list[dict[str, Any]]:
        """Close every open item and complete the Turn exactly once."""
        if self.completed:
            return []
        payloads = []
        for item_id in list(self._open_items):
            completed = self._complete(item_id, status="cancelled")
            if completed is not None:
                payloads.append(completed)
        self.completed = True
        payloads.append(
            self._envelope(
                "turn.completed",
                stopReason=stop_reason,
                finalText=final_text if final_text is not None else self._final_text,
                usage=dict(self._usage),
            )
        )
        return payloads

    def failure(self, message: str) -> list[dict[str, Any]]:
        """Close the Turn after an exception, matching the v2 contract."""
        if self.completed:
            return []
        payloads = []
        for item_id in list(self._open_items):
            completed = self._complete(item_id, status="cancelled")
            if completed is not None:
                payloads.append(completed)
        self.completed = True
        payloads.append(
            self._envelope(
                "turn.failed",
                error={"message": message},
                usage=dict(self._usage),
            )
        )
        return payloads


__all__ = ["ExecEventProjection"]
