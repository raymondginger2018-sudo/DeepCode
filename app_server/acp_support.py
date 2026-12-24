"""Pure helpers for the DeepCode ACP agent.

Kept separate from ``acp_agent.py`` so schema mapping, prompt decoding,
plan/usage folding and edit previews can be unit-tested and stay under the
file-size budget. Nothing here owns state or touches the network.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from acp.schema import (
    AvailableCommand,
    ContentToolCallContent,
    EmbeddedResourceContentBlock,
    FileEditToolCallContent,
    ImageContentBlock,
    PlanEntry,
    ResourceContentBlock,
    SessionConfigOptionSelect,
    SessionMode,
    SessionModeState,
    SessionUpdateNotice,
    TextContentBlock,
    ToolCallLocation,
)

MAX_PREVIEW_FILE_BYTES = 512_000
MAX_RESOURCE_TEXT_CHARS = 100_000
REPLAY_EVENT_LIMIT = 5000
# LiveDelta channels that carry the answer the user should see.
ANSWER_CHANNELS = frozenset({"assistant", "answer", "text"})
# ACP permission option id -> the durable decision it stands for.
DECISION_BY_OPTION = {
    "allow_once": "approved_once",
    "allow_session": "approved_session",
    "reject": "denied",
}

MODES = (
    SessionMode(
        id="default",
        name="Default",
        description="Ask before commands, edits and other side effects.",
    ),
    SessionMode(
        id="accept_edits",
        name="Accept edits",
        description="Apply file edits automatically; other tools still ask.",
    ),
    SessionMode(
        id="plan",
        name="Plan",
        description="Read-only planning; editing tools are refused.",
    ),
)
MODE_BY_ID = {mode.id: mode for mode in MODES}
# ACP mode id -> the durable execution policy it selects.
PERMISSION_MODE_BY_ID = {
    "default": "default",
    "accept_edits": "accept_edits",
    "plan": "plan",
}
DEFAULT_MODE_ID = "default"
SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
BUILTIN_COMMANDS = (
    AvailableCommand(name="help", description="Show the ACP command list."),
    AvailableCommand(name="status", description="Show the current session."),
    AvailableCommand(name="context", description="Show token usage so far."),
    AvailableCommand(
        name="model",
        description="Show the model picker; `/model <value>` switches it.",
    ),
    AvailableCommand(
        name="mode",
        description="Show permission modes; `/mode <id>` switches.",
    ),
    AvailableCommand(name="plan", description="Switch to plan mode."),
    AvailableCommand(name="skills", description="List enabled DeepCode Skills."),
    AvailableCommand(
        name="add-dir",
        description="Add a writable directory: `/add-dir <path>`.",
    ),
    AvailableCommand(
        name="review",
        description="Review a GitHub pull request and report findings.",
    ),
    AvailableCommand(
        name="security-review",
        description="Security-review a GitHub pull request.",
    ),
    AvailableCommand(
        name="pr-comments",
        description="Triage and address review comments on a pull request.",
    ),
)

# Built-in prompt commands expand to an ordinary prompt; the model runs ``gh``
# itself, so they work in any repository. Keep the templates in sync with
# ``tui/packages/core/src/common/slash-commands.ts``.
PROMPT_COMMAND_TEMPLATES = {
    "review": """Review the GitHub pull request for this repository.

PR selection: $ARGUMENTS
- If the selection above is empty, use the PR for the current branch
  (`gh pr view --json number,title,url`).
- Otherwise treat it as a PR number or URL.

Steps:
1. Run `gh pr view <pr> --json number,title,body,baseRefName,headRefName,files`
   and `gh pr diff <pr>`. If `gh` is missing or unauthenticated, say so
   plainly and stop.
2. Read the changed files as needed.
3. Review for correctness bugs, unhandled edge cases, security problems,
   missing tests, and regressions. Anchor findings at file:line; skip pure
   style opinions.
4. Report a short summary, then findings grouped by severity
   (blocking / important / nit). Do not modify code unless I ask.
""",
    "security-review": """Perform a security review of the GitHub pull
request for this repository.

PR selection: $ARGUMENTS
- If the selection above is empty, use the PR for the current branch
  (`gh pr view --json number,title,url`).
- Otherwise treat it as a PR number or URL.

Steps:
1. Run `gh pr view <pr> --json number,title,body,files` and
   `gh pr diff <pr>`. If `gh` is missing or unauthenticated, say so plainly
   and stop.
2. Inspect the diff for: injection (shell/SQL/template), path traversal,
   secret or credential exposure, missing authorization checks, unsafe
   deserialization, command execution, SSRF, and dependency/supply-chain
   risk. Read surrounding code where the diff alone is ambiguous.
3. Report findings with severity, file:line, the concrete attack path, and
   a suggested fix. If you find nothing, say what you checked and any
   residual risk. Do not modify code unless I ask.
""",
    "pr-comments": """Address the review comments on a GitHub pull request
in this repository.

PR selection: $ARGUMENTS
- If the selection above is empty, use the PR for the current branch
  (`gh pr view --json number,title,url`).
- Otherwise treat it as a PR number or URL.

Steps:
1. Read the discussion:
   `gh pr view <pr> --comments` and
   `gh api repos/{owner}/{repo}/pulls/<pr>/comments --paginate`
   (plus review threads if available). If `gh` is missing or
   unauthenticated, say so plainly and stop.
2. Triage every open comment: valid -> fix it; already fixed -> verify and
   note the evidence; question or disagreement -> draft a reply, do not
   silently ignore it.
3. Apply the fixes, then run the tests relevant to the changed files.
4. Summarize per comment: what changed, or why no change was made. Do not
   post replies or resolve threads unless I explicitly ask.
""",
}


def expand_prompt_command(template: str, argument: str) -> str:
    """Expand ``$ARGUMENTS`` (or append the argument when it is absent)."""
    argument = (argument or "").strip()
    if "$ARGUMENTS" in template:
        return template.replace("$ARGUMENTS", argument)
    return template if not argument else f"{template}\n\n{argument}"
TOOL_ITEM_KINDS = frozenset(
    {
        "tool_call",
        "command_execution",
        "file_change",
        "diff",
        "test_result",
    }
)


@dataclass
class SessionState:
    session_id: str
    cwd: str
    thread_id: str | None = None
    project_id: str | None = None
    title: str = ""
    mode_id: str = DEFAULT_MODE_ID
    connection_id: str | None = None
    model: str | None = None
    context_window: int = 0
    skill_commands: dict[str, tuple[str, str | None]] = field(
        default_factory=dict
    )


# Backwards-compatible private alias for tests and older callers.
_SessionState = SessionState


def mode_state(state: SessionState) -> SessionModeState:
    mode_id = (
        state.mode_id if state.mode_id in MODE_BY_ID else DEFAULT_MODE_ID
    )
    return SessionModeState(
        current_mode_id=mode_id, available_modes=list(MODES)
    )


_mode_state = mode_state


def notice_update(title: str, description: str, severity: str) -> Any:
    return SessionUpdateNotice(
        severity=severity, title=title, description=description
    )


_notice_update = notice_update


def model_value(connection_id: str | None, model: str | None) -> str:
    model_id = (model or "").strip()
    connection = (connection_id or "").strip()
    if not model_id:
        return ""
    return f"{connection}::{model_id}" if connection else model_id


_model_value = model_value


def parse_model_value(value: str) -> tuple[str | None, str | None]:
    text = (value or "").strip()
    if not text:
        return None, None
    connection, separator, model = text.partition("::")
    if separator:
        return (connection.strip() or None), (model.strip() or None)
    return None, text


_parse_model_value = parse_model_value


def initial_model(
    config_options: Any,
) -> tuple[str | None, str | None]:
    for option in config_options or ():
        if getattr(option, "config_id", None) == "model":
            value = getattr(option, "value", None)
            if isinstance(value, str):
                return parse_model_value(value)
    return None, None


_initial_model = initial_model


def model_option(
    options: list[Any], current: str
) -> SessionConfigOptionSelect:
    return SessionConfigOptionSelect(
        id="model",
        name="Model",
        category="model",
        current_value=current,
        options=options,
    )


_model_option = model_option


def system_prompt_text(system_prompt: Any) -> str | None:
    if system_prompt is None:
        return None
    mode = str(getattr(system_prompt, "mode", "append") or "append")
    if mode != "append":
        import acp

        raise acp.RequestError.invalid_params(
            {
                "hint": (
                    "DeepCode supports append-style system prompts over ACP; "
                    "use mode='append'."
                )
            }
        )
    parts = []
    for block in getattr(system_prompt, "content", ()) or ():
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip():
            parts.append(text)
    return "\n".join(parts).strip() or None


_system_prompt_text = system_prompt_text


def prompt_parts(prompt: Any) -> tuple[str, tuple[str, ...]]:
    texts: list[str] = []
    images: list[str] = []
    for block in prompt or ():
        if isinstance(block, TextContentBlock):
            if block.text:
                texts.append(block.text)
        elif isinstance(block, ImageContentBlock):
            images.append(f"data:{block.mime_type};base64,{block.data}")
        elif isinstance(block, ResourceContentBlock):
            texts.append(f"[Attached resource: {block.name} ({block.uri})]")
        elif isinstance(block, EmbeddedResourceContentBlock):
            resource = block.resource
            text = getattr(resource, "text", None)
            if isinstance(text, str):
                texts.append(
                    f'<attached-file uri="{resource.uri}">\n'
                    f"{text[:MAX_RESOURCE_TEXT_CHARS]}\n"
                    "</attached-file>"
                )
            else:
                texts.append(
                    f"[Attached binary resource: "
                    f"{getattr(resource, 'uri', '')}]"
                )
    return "\n".join(texts), tuple(images)


_prompt_parts = prompt_parts


def tool_kind(tool_name: str, item_kind: str) -> str:
    lowered = (tool_name or "").lower()
    if item_kind in {"file_change", "diff"}:
        return "edit"
    if item_kind in {"command_execution", "test_result"}:
        return "execute"
    if any(
        token in lowered
        for token in ("write", "edit", "apply_patch", "replace")
    ):
        return "edit"
    if any(token in lowered for token in ("read", "cat", "open", "view")):
        return "read"
    if any(token in lowered for token in ("glob", "grep", "search", "find")):
        return "search"
    if any(
        token in lowered
        for token in ("bash", "exec", "shell", "command", "run", "test")
    ):
        return "execute"
    if any(token in lowered for token in ("fetch", "http", "web")):
        return "fetch"
    if any(token in lowered for token in ("think", "reason")):
        return "think"
    return "other"


_tool_kind = tool_kind


def tool_status(status: str) -> str:
    if status == "declined":
        return "failed"
    if status in {"pending", "in_progress", "completed", "failed"}:
        return status
    return "pending"


_tool_status = tool_status


def tool_content(payload: dict[str, Any]) -> list[Any] | None:
    preview = payload.get("resultPreview")
    if not isinstance(preview, str) or not preview.strip():
        return None
    return [
        ContentToolCallContent(
            content=TextContentBlock(text=preview[:20_000])
        )
    ]


_tool_content = tool_content


def optional_str(value: Any) -> str | None:
    return str(value) if isinstance(value, str) and value else None


_optional_str = optional_str


def plan_entries(steps: Any) -> list[PlanEntry]:
    entries = []
    for step in steps or ():
        if not isinstance(step, dict):
            continue
        status = str(step.get("status") or "pending")
        if status not in {"pending", "in_progress", "completed"}:
            status = "pending"
        text = str(step.get("step") or step.get("content") or "").strip()
        if not text:
            continue
        entries.append(
            PlanEntry(content=text, status=status, priority="medium")
        )
    return entries


_plan_entries = plan_entries


def edit_content(
    tool_name: str, arguments: Any, cwd: str
) -> FileEditToolCallContent | None:
    """Full before/after content a write/edit would leave, if knowable."""
    if not isinstance(arguments, dict):
        return None
    name = (tool_name or "").lower().split(".")[-1]
    raw_path = arguments.get("file_path") or arguments.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    path = Path(raw_path)
    if not path.is_absolute():
        if not cwd:
            return None
        path = Path(cwd) / path
    if name == "write":
        content = arguments.get("content")
        if not isinstance(content, str):
            return None
        return FileEditToolCallContent(
            path=str(path),
            old_text=read_text(path),
            new_text=content,
        )
    if name == "edit":
        old_string = arguments.get("old_string", arguments.get("oldString"))
        new_string = arguments.get("new_string", arguments.get("newString"))
        if not isinstance(old_string, str) or not isinstance(new_string, str):
            return None
        current = read_text(path)
        if current is None or not old_string or old_string not in current:
            return None
        replace_all = bool(
            arguments.get("replace_all", arguments.get("replaceAll"))
        )
        after = (
            current.replace(old_string, new_string)
            if replace_all
            else current.replace(old_string, new_string, 1)
        )
        return FileEditToolCallContent(
            path=str(path), old_text=current, new_text=after
        )
    return None


_edit_content = edit_content


def read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_PREVIEW_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def tool_locations(
    tool_name: str, arguments: Any, cwd: str
) -> list[ToolCallLocation]:
    if not isinstance(arguments, dict):
        return []
    raw_path = arguments.get("file_path") or arguments.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return []
    path = Path(raw_path)
    if not path.is_absolute() and cwd:
        path = Path(cwd) / path
    line = arguments.get("line")
    return [
        ToolCallLocation(
            path=str(path),
            line=line if isinstance(line, int) and line > 0 else None,
        )
    ]


_tool_locations = tool_locations


def usage_total(usage: dict[str, Any]) -> int:
    """Prompt + completion tokens, without double-counting cached input."""
    total = usage.get("total_tokens")
    if isinstance(total, int) and total > 0:
        return total
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    if isinstance(prompt, int) and isinstance(completion, int):
        return prompt + completion
    return sum(
        value
        for key, value in usage.items()
        if isinstance(value, int)
        and not isinstance(value, bool)
        and key
        not in {"total_tokens", "cached_tokens", "cached_input_tokens"}
    )


_usage_total = usage_total


def cursor_offset(cursor: str | None) -> int:
    try:
        value = int(cursor or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, value)


_cursor_offset = cursor_offset


def history_snapshot(
    application: Any,
    thread_id: str,
    *,
    limit: int = REPLAY_EVENT_LIMIT,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Fold the thread's event log into ordered items, latest plan and usage.

    Usage is deduplicated by ``responseOrdinal`` so a replayed response is
    never counted twice.
    """
    events: list[Any] = []
    after = 0
    while len(events) < limit:
        page = application.events.replay_page(
            thread_id, after=after, limit=500
        )
        events.extend(page.events)
        if not page.has_more or page.next_after is None:
            break
        after = page.next_after
    items: dict[str, dict[str, Any]] = {}
    plan: list[dict[str, Any]] = []
    usage: dict[str, int] = {}
    seen_usage: set[int] = set()
    for event in events:
        kind = getattr(event, "type", "")
        payload = getattr(event, "payload", {}) or {}
        if kind in {"item.created", "item.updated"}:
            item = payload.get("item")
            if isinstance(item, dict) and item.get("id"):
                items[str(item["id"])] = item
        elif kind == "turn.plan.updated":
            steps = (payload.get("plan") or {}).get("steps") or []
            plan = [step for step in steps if isinstance(step, dict)]
        elif kind == "turn.usage.recorded":
            ordinal = payload.get("responseOrdinal")
            if (
                isinstance(ordinal, int)
                and not isinstance(ordinal, bool)
                and ordinal not in seen_usage
            ):
                seen_usage.add(ordinal)
                for key, value in (payload.get("usage") or {}).items():
                    if isinstance(value, int) and not isinstance(value, bool):
                        usage[str(key)] = usage.get(str(key), 0) + value
    ordered = sorted(
        items.values(), key=lambda item: int(item.get("ordinal") or 0)
    )
    return ordered, plan, usage


_history_snapshot = history_snapshot


__all__ = [
    "ANSWER_CHANNELS",
    "BUILTIN_COMMANDS",
    "DECISION_BY_OPTION",
    "DEFAULT_MODE_ID",
    "MAX_PREVIEW_FILE_BYTES",
    "MAX_RESOURCE_TEXT_CHARS",
    "MODES",
    "MODE_BY_ID",
    "PERMISSION_MODE_BY_ID",
    "PROMPT_COMMAND_TEMPLATES",
    "REPLAY_EVENT_LIMIT",
    "SKILL_NAME",
    "TOOL_ITEM_KINDS",
    "SessionState",
    "cursor_offset",
    "edit_content",
    "expand_prompt_command",
    "history_snapshot",
    "initial_model",
    "mode_state",
    "model_option",
    "model_value",
    "notice_update",
    "optional_str",
    "parse_model_value",
    "plan_entries",
    "prompt_parts",
    "read_text",
    "system_prompt_text",
    "tool_content",
    "tool_kind",
    "tool_locations",
    "tool_status",
    "usage_total",
]
