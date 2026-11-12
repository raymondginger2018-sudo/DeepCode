"""Interactive Feishu card construction for approval prompts.

The card is deliberately minimal: a header colour encodes urgency, the body
summarises the pending tool call, and three action buttons carry the decision.
Only ``approval_id`` rides along in the button ``value`` — never secrets or
full arguments — so a leaked card cannot leak more than the opaque id.

Card JSON follows the Feishu "card 1.0" schema (``config.wide_screen_mode``,
``header.template``, ``elements`` with ``tag: "action"`` + ``button``).  The
bridge never imports the SDK here so the card can be unit-tested offline.
"""

from __future__ import annotations

from typing import Any

# ``approval_view`` category -> Feishu header colour.  Unknown categories fall
# back to the neutral "blue".  Colours are cosmetic only; authorization is
# decided by the open_id allowlist, never by the card colour.
_CATEGORY_COLORS: dict[str, str] = {
    # Canonical ApprovalCategory values written by core's approval service.
    "command": "orange",
    "file_write": "blue",
    "network": "red",
    "external_tool": "orange",
    "destructive": "red",
    # Legacy/alternate spellings kept so older payloads still colour sensibly.
    "file": "blue",
    "secret": "red",
    "permission": "orange",
}

# Button ``value.action`` -> decision string accepted by the ``approval/respond``
# RPC.  Kept explicit (not derived) so an accidental rename is caught by tests.
DECISIONS: dict[str, str] = {
    "approve_once": "approved_once",
    "approve_session": "approved_session",
    "deny": "denied",
}


def _truncate(text: str, limit: int = 600) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _button(value: dict[str, str], text: str, style: str | None) -> dict[str, Any]:
    button: dict[str, Any] = {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": "primary" if style is None else "default",
        "value": value,
    }
    if style is not None:
        button["type"] = style
    return button


def _timeout_note(timeout_seconds: int, timeout_action: str) -> str:
    """Human-readable auto-resolution note shown in the card footer."""
    if timeout_seconds <= 0:
        return "No auto-resolution."
    if timeout_action == "approve_session":
        return f"Auto-approved for this session in {timeout_seconds}s if unanswered."
    if timeout_action == "approve_once":
        return f"Auto-approved once in {timeout_seconds}s if unanswered."
    return f"Auto-denied in {timeout_seconds}s."


def build_prompt_card(
    approval: dict[str, Any],
    *,
    timeout_seconds: int,
    timeout_action: str = "deny",
) -> dict[str, Any]:
    """Build the interactive approval card.

    ``approval`` is the ``approval_view`` payload from the ``approval.requested``
    event (``{id, category, status, request, ...}``).  ``request`` is expected to
    be a dict with ``toolName`` (core's canonical camelCase; ``tool_name`` is
    accepted as a legacy fallback) / ``arguments`` / ``reason``.
    """
    approval_id = str(approval.get("id", ""))
    request = approval.get("request") or {}
    category = str(approval.get("category", "unknown"))
    tool_name = str(
        request.get("toolName") or request.get("tool_name") or "unknown tool"
    )
    arguments = request.get("arguments") or {}
    reason = str(request.get("reason") or "").strip()

    # Pretty-print arguments compactly; a long JSON blob is truncated so the
    # card stays readable on a phone screen.
    import json

    try:
        args_text = json.dumps(arguments, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        args_text = str(arguments)
    args_text = _truncate(args_text, 500)

    timeout_note = _timeout_note(timeout_seconds, timeout_action)
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**Tool:** `{_truncate(tool_name, 120)}`\n**Category:** `{category}`",
            },
        },
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**Arguments:**\n`{_truncate(args_text, 500)}`",
            },
        },
    ]
    if reason:
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**Reason:** {_truncate(reason, 400)}",
                },
            }
        )
    elements.append({"tag": "hr"})
    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": f"{timeout_note} Only allowlisted open_ids count.",
                },
            ],
        }
    )
    elements.append(
        {
            "tag": "action",
            "actions": [
                _button(
                    {"approval_id": approval_id, "action": "approve_once"},
                    "Approve once",
                    "primary",
                ),
                _button(
                    {"approval_id": approval_id, "action": "approve_session"},
                    "Approve for session",
                    None,
                ),
                _button(
                    {"approval_id": approval_id, "action": "deny"}, "Deny", "danger"
                ),
            ],
        }
    )

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": _CATEGORY_COLORS.get(category, "blue"),
            "title": {"tag": "plain_text", "content": "DeepCode approval required"},
        },
        "elements": elements,
    }


# Item status -> phone-friendly glyph for the live activity feed.
_STATUS_ICONS: dict[str, str] = {
    "in_progress": "▶",
    "completed": "✓",
    "failed": "✗",
    "queued": "⏳",
    "cancelled": "⊗",
}

# Item kinds worth showing on the live card (same set the stats line counts).
LIVE_ACTIVITY_KINDS: frozenset[str] = frozenset(
    {"tool_call", "command_execution", "file_change", "test_result"}
)


def build_running_card(
    prompt: str,
    *,
    turn_id: str,
    activities: list[str] | None = None,
    text_preview: str = "",
    stats: str = "",
    elapsed_seconds: float = 0.0,
) -> dict[str, Any]:
    """Build the live "executing" card that is patched in place until settle.

    Kept deliberately cheap: the bridge throttles patches to one per few
    seconds, and every field here is rebuilt from the accumulated live state
    on each flush.  The stop button carries only the opaque ``turn_id`` —
    same no-secrets discipline as the approval buttons.
    """
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**指令:** {_truncate(prompt, 400)}",
            },
        },
    ]
    if activities:
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "**活动:**\n" + "\n".join(activities),
                },
            }
        )
    if text_preview:
        clipped = text_preview[-600:]
        prefix = "…" if len(text_preview) > 600 else ""
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**输出预览:**\n{prefix}{clipped}",
                },
            }
        )
    elements.append({"tag": "hr"})
    elapsed = f" · 已运行 {int(elapsed_seconds)}s" if elapsed_seconds >= 1 else ""
    note_text = f"{stats}{elapsed}".strip(" ·")
    if note_text:
        elements.append(
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": note_text}],
            }
        )
    elements.append(
        {
            "tag": "action",
            "actions": [
                _button(
                    {"action": "interrupt", "turn_id": turn_id},
                    "⏹ 停止",
                    "danger",
                ),
            ],
        }
    )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": "DeepCode 执行中"},
        },
        "elements": elements,
    }


def build_report_card(
    turn: dict[str, Any],
    *,
    prompt: str,
    answer: str,
    stats: str,
) -> dict[str, Any]:
    """Build the turn-completion report card sent back to the phone.

    ``turn`` is the ``turn_view`` from the ``turn.completed`` event (``status``,
    ``stopReason``, ``errorCode``/``errorMessage`` are read defensively).  The
    card reports what happened and asks for the next instruction — the reply
    text *is* the next step (or ``新任务 …`` / ``中断``).
    """
    status = str(turn.get("status") or "unknown")
    ok = status == "completed"
    error = str(turn.get("errorMessage") or turn.get("stopReason") or "").strip()

    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**指令:** {_truncate(prompt, 400)}",
            },
        },
    ]
    body = answer.strip() if ok else (error or answer.strip())
    if body:
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**结果:**\n{_truncate(body, 1500)}",
                },
            }
        )
    elements.append({"tag": "hr"})
    elements.append(
        {
            "tag": "note",
            "elements": [
                {"tag": "plain_text", "content": stats},
            ],
        }
    )
    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": (
                        "下一步做什么？直接回复消息继续当前会话；"
                        "发「新任务 任务描述」开启新会话；发「中断」停止执行。"
                    ),
                },
            ],
        }
    )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "green" if ok else "red",
            "title": {
                "tag": "plain_text",
                "content": "DeepCode 任务完成"
                if ok
                else f"DeepCode 任务失败（{status}）",
            },
        },
        "elements": elements,
    }


def build_resolved_card(approval_id: str, *, decision: str, by: str) -> dict[str, Any]:
    """Build the follow-up card shown after a decision is recorded."""
    label = {
        "approved_once": "Approved (once)",
        "approved_session": "Approved (session)",
        "denied": "Denied",
    }.get(decision, decision)
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "green" if decision.startswith("approved") else "red",
            "title": {"tag": "plain_text", "content": f"DeepCode approval: {label}"},
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"Decision: **{label}**\nBy: `{by}`",
                },
            },
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"Approval `{approval_id}` · decision `{decision}`",
                    }
                ],
            },
        ],
    }


def build_diag_card(
    snapshot: dict[str, Any], *, remote_text: str = ""
) -> dict[str, Any]:
    """``/diag`` health card: process, connections, counters, recent events.

    ``snapshot`` is ``BridgeDiag.snapshot()`` (camelCase).  An empty dict —
    a bridge started without a diag instance — degrades to placeholders
    instead of failing, so the command always answers something.
    """
    pid = snapshot.get("pid", "?")
    uptime = snapshot.get("uptimeText", "?")
    ws_state = snapshot.get("wsState", "?")
    rpc_state = snapshot.get("rpcState", "?")
    reconnects = snapshot.get("rpcReconnects", 0)
    counters = snapshot.get("counters") or {}
    events = snapshot.get("events") or []
    errors = snapshot.get("errors") or []

    counter_text = (
        " · ".join(f"{key} {value}" for key, value in sorted(counters.items()))
        or "（无）"
    )
    events_text = "\n".join(events[-5:]) or "（无）"
    errors_text = "\n".join(f"⚠️ {line}" for line in errors[-3:]) or "无"

    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"**进程:** pid {pid} · 已运行 {uptime}\n"
                    f"**飞书长连接(ws):** {ws_state}\n"
                    f"**RPC(app_server):** {rpc_state} · 重连 {reconnects} 次"
                ),
            },
        },
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**计数:**\n{_truncate(counter_text, 800)}",
            },
        },
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**最近事件:**\n{_truncate(events_text, 600)}",
            },
        },
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**最近错误:**\n{_truncate(errors_text, 400)}",
            },
        },
    ]
    if remote_text:
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**遥控状态:**\n{_truncate(remote_text, 400)}",
                },
            }
        )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "teal",
            "title": {"tag": "plain_text", "content": "🩺 桥诊断"},
        },
        "elements": elements,
    }
