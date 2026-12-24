"""Maps DeepCode broker events onto ACP session updates.

The agent owns one :class:`AcpEventBridge` for the life of the process. It
keeps the per-channel bookkeeping that prevents duplicated assistant and
reasoning text, and it turns one approval request into an ACP permission
prompt and back. Emission is injected (``emit``) so this module never touches
the event loop or the client directly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from acp.schema import (
    AgentMessageChunk,
    AgentPlanUpdate,
    AgentThoughtChunk,
    PermissionOption,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    UsageUpdate,
    UserMessageChunk,
)

from app_server.acp_support import (
    ANSWER_CHANNELS,
    DECISION_BY_OPTION,
    TOOL_ITEM_KINDS,
    edit_content,
    notice_update,
    optional_str,
    plan_entries,
    tool_content,
    tool_kind,
    tool_locations,
    tool_status,
    usage_total,
)

TAG = "acp"


class AcpEventBridge:
    """Folds broker messages into ACP updates for one agent instance."""

    def __init__(self) -> None:
        self._seen_channels: set[str] = set()
        self._assistant_sent: dict[str, int] = {}
        self._thought_sent: dict[tuple[str, str], int] = {}

    def handle(
        self,
        event: Any,
        session_id: str,
        turn_id: str | None,
        *,
        emit: Callable[[str, Any, asyncio.AbstractEventLoop], None],
        state_for: Callable[[str], Any],
        client: Any,
        application: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> str | None:
        """Folds one broker message into ACP traffic. Returns a stop reason."""
        if getattr(event, "delta", None) is not None:
            self._on_live_delta(event, session_id, emit, loop)
            return None

        kind = getattr(event, "type", "")
        if kind in {"item.created", "item.updated"}:
            item = (getattr(event, "payload", None) or {}).get("item")
            if isinstance(item, dict):
                self._on_item(item, session_id, emit, loop)
            return None
        if kind == "turn.plan.updated":
            plan = (getattr(event, "payload", None) or {}).get("plan") or {}
            emit(
                session_id,
                AgentPlanUpdate(entries=plan_entries(plan.get("steps") or [])),
                loop,
            )
            return None
        if kind == "turn.usage.recorded":
            self._on_usage(event, session_id, emit, state_for, loop)
            return None
        if kind == "approval.requested":
            self._resolve_approval(
                event,
                session_id,
                emit=emit,
                state_for=state_for,
                client=client,
                application=application,
                loop=loop,
            )
            return None
        if kind == "turn.completed" and (
            turn_id is None or event.turn_id == turn_id
        ):
            return "end_turn"
        if kind in {"turn.failed", "turn.cancelled"}:
            return "cancelled" if kind == "turn.cancelled" else "refusal"
        return None

    def _on_live_delta(
        self,
        event: Any,
        session_id: str,
        emit: Callable[[str, Any, asyncio.AbstractEventLoop], None],
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        channel = str(getattr(event, "channel", ""))
        delta = getattr(event, "delta", "")
        item_id = str(getattr(event, "item_id", ""))
        if channel not in self._seen_channels:
            self._seen_channels.add(channel)
            print(f"{TAG}: live delta channel={channel!r}", flush=True)
        if not delta:
            return
        if channel in ANSWER_CHANNELS:
            self._assistant_sent[item_id] = (
                self._assistant_sent.get(item_id, 0) + len(delta)
            )
            emit(
                session_id,
                AgentMessageChunk(content=TextContentBlock(text=delta)),
                loop,
            )
            return
        key = (item_id, channel)
        self._thought_sent[key] = self._thought_sent.get(key, 0) + len(delta)
        emit(
            session_id,
            AgentThoughtChunk(content=TextContentBlock(text=delta)),
            loop,
        )

    def _on_item(
        self,
        item: dict[str, Any],
        session_id: str,
        emit: Callable[[str, Any, asyncio.AbstractEventLoop], None],
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        kind = str(item.get("kind") or "")
        status = str(item.get("status") or "")
        item_id = str(item.get("id") or "")
        payload = item.get("payload") or {}
        if not item_id:
            return
        if kind == "assistant_message":
            text = str(payload.get("text") or "")
            sent = self._assistant_sent.get(item_id, 0)
            if len(text) > sent:
                self._assistant_sent[item_id] = len(text)
                emit(
                    session_id,
                    AgentMessageChunk(
                        content=TextContentBlock(text=text[sent:])
                    ),
                    loop,
                )
            return
        if kind == "reasoning_summary":
            for channel, key in (
                ("summary", "summaryText"),
                ("provider_trace", "traceText"),
            ):
                text = str(payload.get(key) or "")
                sent = self._thought_sent.get((item_id, channel), 0)
                if len(text) > sent:
                    self._thought_sent[(item_id, channel)] = len(text)
                    emit(
                        session_id,
                        AgentThoughtChunk(
                            content=TextContentBlock(text=text[sent:])
                        ),
                        loop,
                    )
            return
        if kind in TOOL_ITEM_KINDS:
            tool_name = str(payload.get("name") or "")
            title = str(item.get("summary") or tool_name or "tool")
            body = {
                "tool_call_id": item_id,
                "title": title,
                "name": tool_name or None,
                "kind": tool_kind(tool_name, kind),
                "status": tool_status(status),
                "content": tool_content(payload),
            }
            update = (
                ToolCallStart(**body)
                if kind == "tool_call"
                else ToolCallProgress(**body)
            )
            emit(session_id, update, loop)
            return
        if kind == "error":
            text = str(payload.get("message") or item.get("summary") or "")
            if text:
                severity = "error" if status == "failed" else "warning"
                emit(
                    session_id,
                    notice_update("DeepCode", text, severity),
                    loop,
                )

    def _on_usage(
        self,
        event: Any,
        session_id: str,
        emit: Callable[[str, Any, asyncio.AbstractEventLoop], None],
        state_for: Callable[[str], Any],
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        payload = getattr(event, "payload", None) or {}
        total = usage_total(payload.get("usage") or {})
        state = state_for(session_id)
        emit(
            session_id,
            UsageUpdate(
                used=total,
                size=state.context_window if state is not None else 0,
            ),
            loop,
        )

    def _resolve_approval(
        self,
        event: Any,
        session_id: str,
        *,
        emit: Callable[[str, Any, asyncio.AbstractEventLoop], None],
        state_for: Callable[[str], Any],
        client: Any,
        application: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        """Turn one DeepCode approval into an ACP permission prompt."""
        from core.application.errors import (
            ApprovalAlreadyResolvedError,
            ApprovalNotFoundError,
            ConflictError,
        )
        from core.domain.approval import ApprovalStatus

        approval = (event.payload or {}).get("approval") or {}
        approval_id = approval.get("id")
        if not approval_id:
            return
        request = approval.get("request") or {}
        tool_name = str(request.get("toolName") or "tool")
        arguments = request.get("arguments")
        state = state_for(session_id)
        cwd = state.cwd if state is not None else ""
        diff = edit_content(tool_name, arguments, cwd)
        locations = tool_locations(tool_name, arguments, cwd)

        option_id = asyncio.run_coroutine_threadsafe(
            ask_permission(
                client,
                session_id,
                approval_id,
                tool_name,
                arguments,
                tool_kind(tool_name, ""),
                diff,
                locations,
            ),
            loop,
        ).result(timeout=300.0)

        decision = ApprovalStatus(
            DECISION_BY_OPTION.get(option_id, "denied")
        )
        print(f"{TAG}: {tool_name} {approval_id} -> {decision.value}", flush=True)
        try:
            application.approvals.respond(
                approval_id, decision=decision, message="answered over ACP"
            )
        except (
            ApprovalNotFoundError,
            ApprovalAlreadyResolvedError,
            ConflictError,
        ) as exc:
            # The Turn was cancelled while the editor was still deciding.
            print(
                f"{TAG}: could not record {decision.value}: {exc}",
                flush=True,
            )


def history_updates(
    items: list[dict[str, Any]],
    plan: list[dict[str, Any]],
    usage: dict[str, int],
    context_window: int,
) -> list[Any]:
    """Turn a folded history snapshot into the ACP updates a client replays."""
    updates: list[Any] = []
    for item in items:
        kind = str(item.get("kind") or "")
        payload = item.get("payload") or {}
        status = str(item.get("status") or "")
        if kind == "user_message":
            text = str(payload.get("text") or item.get("summary") or "")
            if text:
                updates.append(
                    UserMessageChunk(content=TextContentBlock(text=text))
                )
        elif kind == "assistant_message":
            text = str(payload.get("text") or "")
            if text:
                updates.append(
                    AgentMessageChunk(content=TextContentBlock(text=text))
                )
        elif kind == "reasoning_summary":
            text = str(
                payload.get("summaryText")
                or payload.get("summary_text")
                or payload.get("traceText")
                or item.get("summary")
                or ""
            )
            if text:
                updates.append(
                    AgentThoughtChunk(content=TextContentBlock(text=text))
                )
        elif kind in TOOL_ITEM_KINDS:
            updates.append(
                ToolCallStart(
                    tool_call_id=str(item.get("id")),
                    title=str(
                        item.get("summary") or payload.get("name") or "tool"
                    ),
                    name=optional_str(payload.get("name")),
                    kind=tool_kind(str(payload.get("name") or ""), kind),
                    status=tool_status(status),
                    content=tool_content(payload),
                )
            )
        elif kind == "error" and status == "failed":
            text = str(payload.get("message") or item.get("summary") or "")
            if text:
                updates.append(notice_update("Error", text, "error"))
    if plan:
        updates.append(AgentPlanUpdate(entries=plan_entries(plan)))
    if usage:
        updates.append(
            UsageUpdate(used=usage_total(usage), size=context_window or 0)
        )
    return updates


async def ask_permission(
    client: Any,
    session_id: str,
    approval_id: str,
    tool_name: str,
    arguments: Any,
    kind: str,
    diff: Any,
    locations: list[Any],
) -> str:
    if client is None:
        return "reject"
    response = await client.request_permission(
        session_id,
        ToolCallUpdate(
            tool_call_id=approval_id,
            kind=kind,
            status="pending",
            title=tool_name,
            name=tool_name,
            content=[diff] if diff is not None else None,
            locations=locations or None,
            raw_input=arguments,
        ),
        [
            PermissionOption(
                option_id="allow_once", name="Allow once", kind="allow_once"
            ),
            PermissionOption(
                option_id="allow_session",
                name="Allow for this session",
                kind="allow_always",
            ),
            PermissionOption(
                option_id="reject", name="Reject", kind="reject_once"
            ),
        ],
    )
    return getattr(response.outcome, "option_id", None) or "reject"
