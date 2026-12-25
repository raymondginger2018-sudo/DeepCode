"""Slash command registry for the TUI — declarative, self-documenting.

Each command is a :class:`Command` row in ``REGISTRY``; ``/help`` renders
itself from the table, so adding a command is one entry + one handler and
nothing else (no if/elif ladder — the anti-hardcoding rule applied to UX).

Handlers receive the running :class:`~cli.tui.app.TuiApp` and the argument
string, and return an optional status line to print. They may mutate app
state (switch sessions, rebuild the agent) through the app's public methods.
"""

from __future__ import annotations

import os
import platform
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cli.execution_options import parse_context_window
from cli.transcript import TranscriptMode
from cli.tui import management, theme
from cli.tui.picker import Picker, PickerItem, PickerScope, PickerVariant
from cli.tui.text import effort_label, fit_head, short_path

Handler = Callable[[Any, str], Awaitable[str | None]]
# Candidate first arguments for tab completion: (app, typed prefix) -> values.
ArgumentProvider = Callable[[Any, str], "list[str]"]


@dataclass(frozen=True)
class Command:
    name: str
    usage: str
    help: str
    handler: Handler
    # Optional tab completion for the command's first argument — declared
    # per row so the input layer stays free of per-command knowledge.
    arguments: ArgumentProvider | None = None


_HELP_USAGE_COLUMN_CAP = 30


async def _cmd_reconnect(app, args: str) -> str:
    return await app.reconnect_service()


async def _cmd_help(app, args: str) -> str | None:
    """Aligned command table: the usage column fits the widest short usage,
    and an over-long usage moves its description to a wrapped second line
    instead of shattering the column for every row below it."""
    rows = [(cmd.usage, cmd.help) for cmd in REGISTRY.values()]
    rows.append(("@<path>", "attach a file's content to your message"))
    column = max(
        (len(usage) for usage, _ in rows if len(usage) <= _HELP_USAGE_COLUMN_CAP),
        default=_HELP_USAGE_COLUMN_CAP,
    )
    lines = ["", "commands:"]
    for usage, description in rows:
        if len(usage) <= column:
            lines.append(f"  {usage:<{column}}  {description}")
        else:
            lines.append(f"  {usage}")
            lines.append(f"  {'':<{column}}  {description}")
    lines.append("")
    return "\n".join(lines)


async def _cmd_status(app, args: str) -> str | None:
    """One-screen snapshot of the live Session (Claude Code `/status`)."""
    profile = app.thread_client.execution_profile
    return "\n".join(
        [
            f"session    {app.thread_client.session_id}",
            f"workspace  {app.workspace}",
            f"model      {profile.model_id}",
            f"effort     {effort_label(app.requested_reasoning_effort)}",
            f"access     {app._access_label()}",
            f"context    {app._context_usage_label()}",
        ]
    )


async def _cmd_doctor(app, args: str) -> str | None:
    """Best-effort local health check (Claude Code `/doctor`)."""
    workspace_ok = os.path.isdir(app.workspace) and os.access(app.workspace, os.W_OK)
    issues: list[str] = []
    if not workspace_ok:
        issues.append(f"workspace is missing or read-only: {app.workspace}")
    lines = [
        f"python     {platform.python_version()} ({platform.system()} {platform.release()})",
        f"workspace  {app.workspace} ({'writable' if workspace_ok else 'not writable'})",
        f"session    {app.thread_client.session_id}",
        f"model      {app.model}",
        f"access     {app._access_label()}",
        f"context    {app._context_usage_label()}",
    ]
    try:
        skills = app.thread_client.skills.list(app.thread_client.project.id).skills
        lines.append(f"skills     {len(skills)} discovered")
    except (OSError, RuntimeError, ValueError) as exc:
        lines.append("skills     unavailable")
        issues.append(f"skill discovery failed: {exc}")
    lines.append("")
    if issues:
        lines.append(f"Warnings ({len(issues)}):")
        lines.extend(f"  · {issue}" for issue in issues)
    else:
        lines.append("All checks passed.")
    return "\n".join(lines)


async def _cmd_export(app, args: str) -> str | None:
    """Write the visible conversation to a Markdown file in the workspace."""
    from core.sessions.transcript import is_compaction_checkpoint, is_context_note

    stored = app.bridge.store.get_session(app.thread_client.session_id)
    if stored is None:
        return "no active conversation to export"
    visible = [
        message
        for message in stored.messages
        if message.role in ("user", "assistant")
        and message.content
        and not is_context_note(message)
        and not is_compaction_checkpoint(message)
    ]
    now = datetime.now(UTC)
    lines = [
        "# Deep Code conversation",
        "",
        f"- Session: {stored.session_id}",
    ]
    if stored.title:
        lines.append(f"- Title: {stored.title}")
    lines.extend(
        [
            f"- Workspace: {app.workspace}",
            f"- Exported: {now.isoformat()}",
            "",
            "---",
            "",
        ]
    )
    for message in visible:
        lines.extend([f"## {message.role}", "", str(message.content).strip(), ""])
    filename = (
        f"deepcode-conversation-{stored.session_id[:12]}-"
        f"{now.strftime('%Y%m%d-%H%M%S')}.md"
    )
    target = Path(app.workspace) / filename
    try:
        target.write_text("\n".join(lines), encoding="utf-8")
    except OSError as exc:
        return f"export failed: {exc}"
    return f"exported {len(visible)} messages to {target}"


async def _cmd_new(app, args: str) -> str | None:
    try:
        app.new_conversation(title=args.strip())
    except (RuntimeError, ValueError) as exc:
        return str(exc)
    return "started a new conversation"


_RESUME_ROWS = 15
_RESUME_TITLE_CELLS = 44
_PREFIX_SCAN_LIMIT = 500  # threads.list pagination ceiling


def _age(moment: datetime) -> str:
    """Compact relative age for listing rows ('now', '5m ago', '3d ago')."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    seconds = max(0, int((datetime.now(UTC) - moment).total_seconds()))
    if seconds < 60:
        return "now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


# Cell fitting and ``~``-folding are shared with the event renderer
# (``cli.tui.text``): two copies of the same truncation drift, and a picker
# row that wraps is the same defect as a tool card that wraps.
_fit_cells = fit_head
_short_path = short_path


def _resume_row(listing, *, show_origin: bool) -> str:
    title = _fit_cells(listing.title or "(untitled)", _RESUME_TITLE_CELLS)
    line = (
        f"  {listing.session_id:<8}  {_age(listing.updated_at):>7}  "
        f"{listing.message_count:>3} msgs  {title}"
    )
    if listing.is_current:
        line += "  · current"
    if show_origin:
        line += f"  [{_short_path(listing.workspace)}]"
    return line


def _session_ids(app, prefix: str) -> list[str]:
    """Stored session ids starting with ``prefix`` (any workspace)."""
    rows = app.thread_client.list_recent(
        limit=_PREFIX_SCAN_LIMIT,
        include_all=True,
    )
    return [row.session_id for row in rows if row.session_id.startswith(prefix)]


def _session_id_completions(app, prefix: str) -> list[str]:
    """``_session_ids`` for the completer: same list, briefly cached."""
    ids = app.completion_candidates(
        "sessions",
        lambda: tuple(
            row.session_id
            for row in app.thread_client.list_recent(
                limit=_PREFIX_SCAN_LIMIT, include_all=True
            )
        ),
    )
    return [session_id for session_id in ids if session_id.startswith(prefix)]


def _transcript_modes(app, prefix: str) -> list[str]:
    return [m.value for m in TranscriptMode if m.value.startswith(prefix)]


def _on_off(app, prefix: str) -> list[str]:
    return [value for value in ("on", "off") if value.startswith(prefix)]


def _permission_presets(app, prefix: str) -> list[str]:
    return [name for name in _PERMISSION_CHOICES if name.startswith(prefix)]


def _effort_levels(app, prefix: str) -> list[str]:
    model = app.model
    published = app.completion_candidates(
        f"efforts:{model}", lambda: tuple(app.reasoning_options(model))
    )
    levels = ("auto", "none", *published)
    return [level for level in levels if level.startswith(prefix)]


def _context_windows(app, prefix: str) -> list[str]:
    return [
        value
        for value in ("auto", "32k", "64k", "128k", "256k", "512k", "1m")
        if value.startswith(prefix.lower())
    ]


def _resolve_session_prefix(app, target: str) -> str | list[str]:
    """Resolve an id prefix to a full session id.

    Returns the unique match, or the (possibly empty) list of ambiguous
    matches. The raw target is kept when nothing matches — the resume path
    reports unknown ids with the store's own error.
    """
    matches = _session_ids(app, target)
    if len(matches) == 1:
        return matches[0]
    return matches


def _resume_target(app, resolved: str) -> str:
    """Resume one session id: the shared tail of every resume entry point."""
    try:
        turns = app.resume_conversation(resolved)
    except (RuntimeError, ValueError) as exc:
        return str(exc)
    app.render_resume_tail()
    status = f"resumed {resolved} ({turns} messages restored)"
    origin = app.bridge.stored_workspace()
    if origin and origin != app.workspace:
        status += f"\nnote: this conversation was started in {origin}"
    return status


def _resume_picker_items(rows, *, show_origin: bool) -> list[PickerItem]:
    items = []
    for row in rows:
        detail = f"{_age(row.updated_at)} · {row.message_count} msgs · {row.session_id}"
        if show_origin:
            detail += f" · {_short_path(row.workspace)}"
        items.append(
            PickerItem(
                value=row.session_id,
                title=row.title or "(untitled)",
                detail=detail,
                disabled_reason="current Session" if row.is_current else None,
            )
        )
    return items


async def _resume_via_picker(app, *, prefer_all: bool) -> str | None:
    """The dsh grammar: pick a session by TITLE, ids stay on the detail line."""
    local = app.thread_client.list_recent(
        limit=_PREFIX_SCAN_LIMIT,
        include_all=False,
    )
    every = app.thread_client.list_recent(
        limit=_PREFIX_SCAN_LIMIT,
        include_all=True,
    )
    if not every:
        return "no stored Sessions yet"
    scopes = [
        PickerScope(
            f"this directory {_short_path(app.workspace)}",
            _resume_picker_items(local, show_origin=False),
        ),
        PickerScope(
            "all directories",
            _resume_picker_items(every, show_origin=True),
        ),
    ]
    initial = 1 if prefer_all or not local else 0
    chosen = await Picker(
        scopes,
        title="Resume Session",
        initial_scope=initial,
    ).run()
    if chosen is None:
        return None
    return _resume_target(app, str(chosen.value))


async def _cmd_resume(app, args: str) -> str | None:
    target = args.strip()
    if not target or target.lower() == "all":
        # Default view is scoped to the current directory (the Claude Code /
        # Codex convention); `all` lifts the filter and shows origins.
        show_all = target.lower() == "all"
        if app.reader.interactive:
            return await _resume_via_picker(app, prefer_all=show_all)
        rows = app.thread_client.list_recent(
            limit=_RESUME_ROWS,
            include_all=show_all,
        )
        if not rows:
            return (
                "no stored Sessions yet"
                if show_all
                else "no Sessions for this directory — try /resume all"
            )
        scope = "all Sessions" if show_all else f"Sessions in {app.workspace}"
        lines = ["", f"recent {scope} (resume with /resume <id or prefix>):"]
        lines.extend(_resume_row(row, show_origin=show_all) for row in rows)
        lines.append("")
        return "\n".join(lines)
    resolved = _resolve_session_prefix(app, target)
    if isinstance(resolved, list):
        if len(resolved) > 1:
            return f"ambiguous Session ID {target!r} — matches {', '.join(resolved)}"
        resolved = target  # no listed match; let the store answer for exact ids
    return _resume_target(app, resolved)


async def _switch_model_report(
    app,
    connection_id: str | None,
    model: str,
    *,
    reasoning_effort: str | None = None,
    change_effort: bool = False,
) -> str:
    """Switch and describe the outcome — shared by argument and picker paths."""
    kwargs = {"connection_id": connection_id}
    if change_effort:
        kwargs["reasoning_effort"] = reasoning_effort
    try:
        await app.switch_model(model, **kwargs)
    except (OSError, RuntimeError, ValueError) as exc:
        return f"model switch failed: {exc}"
    status = (
        f"model switched to {app.model} on connection "
        f"{app.thread_client.execution_profile.connection_id} · effort "
        f"{effort_label(app.requested_reasoning_effort)} (history preserved)"
    )
    if app.thread_client.has_active_turn():
        status += "\nnote: the active Turn keeps its model — applies from the next Turn"
    note = app.model_catalog_note()
    return f"{status}\n{note}" if note else status


def _effort_ladder(
    efforts: list[str],
    current: str | None,
) -> tuple[tuple[PickerVariant, ...], int]:
    """Shift+Tab ladder from published levels: auto plus the adapter's own
    values (the dsh rule) — no ladder at all when nothing is published."""
    if not efforts:
        return (), 0
    ladder = ("auto", *dict.fromkeys(efforts))
    variants = tuple(
        PickerVariant(value=level, label=effort_label(level)) for level in ladder
    )
    initial = ladder.index(current) if current in ladder else 0
    return variants, initial


def _route_item(
    connection_id: str,
    model: dict,
    *,
    current_route: tuple[str | None, str],
    requested_effort: str | None,
) -> PickerItem:
    """One picker row straight from a catalog entry — reasoning included,
    so a 400-model directory costs no per-row resolution."""
    model_id = str(model.get("id", ""))
    current = (connection_id, model_id) == current_route
    details: list[str] = []
    if current:
        details.append("current")
    name = str(model.get("name") or "")
    if name and name != model_id:
        details.append(name)
    context_window = model.get("contextWindow")
    if isinstance(context_window, int) and context_window > 0:
        details.append(f"{round(context_window / 1000)}K ctx")
    reasoning = model.get("reasoning") or {}
    efforts = [str(level) for level in reasoning.get("supportedEfforts") or []]
    variants, initial = _effort_ladder(efforts, requested_effort)
    return PickerItem(
        value=(connection_id, model_id),
        title=route_title(connection_id, model_id),
        detail=" · ".join(details),
        variants=variants,
        initial_variant=initial,
        selected=current,
    )


def route_title(connection_id: str, model_id: str) -> str:
    """``connection/model``, without naming the connection twice.

    A model id may already carry its provider (the built-in default is
    ``openai/gpt-4o-mini`` on the ``openai`` connection), which read as
    ``openai/openai/gpt-4o-mini``.
    """
    if not connection_id or model_id.startswith(f"{connection_id}/"):
        return model_id
    return f"{connection_id}/{model_id}"


async def _reasoning_via_picker(
    app,
    *,
    connection_id: str | None,
    model_id: str,
    current_effort: str | None,
) -> str | None:
    """The second dropdown step: the chosen model's reasoning ladder.

    lessweb asks for the thinking level right after the model. A model that
    publishes no levels has nothing to choose, so the step is skipped and
    the session's effort is kept — the pre-step behaviour.
    """
    capabilities = app.reasoning_capabilities(model_id, connection_id=connection_id)
    if capabilities is None or capabilities.mandatory:
        # No reasoning mode at all (or one that cannot be switched off):
        # there is nothing to choose, so keep the session's effort.
        return current_effort or "auto"
    efforts = [str(level) for level in capabilities.supported_efforts]
    # Off is always offered for a reasoning mode that is not mandatory —
    # lessweb's "No thinking" (DeepSeek V4 spells it ``none``).
    efforts.append("none")
    variants, initial = _effort_ladder(efforts, current_effort)
    if not variants:  # defensive: a capability with neither levels nor Off
        return current_effort or "auto"
    selected_value = str(variants[initial].value)
    items = [
        PickerItem(
            variant.value,
            variant.label,
            detail="current" if str(variant.value) == selected_value else "",
            selected=str(variant.value) == selected_value,
            keywords=str(variant.value),
        )
        for variant in variants
    ]
    # Pin the current level first, like the model list pins the current
    # route: the cursor then starts on the committed choice.
    items.insert(0, items.pop(initial))
    chosen = await Picker(
        [PickerScope("reasoning", items)],
        title="Select reasoning effort",
        variant_hint="effort",
        compact=True,
    ).run()
    return None if chosen is None else str(chosen.value)


async def _model_via_picker(app) -> str | None:
    """The dsh model selector over the REAL directory: every configured
    connection's catalog (remote snapshot or declarations), filterable,
    with the current route pinned first and shown even when no catalog
    advertises it (advisory catalogs never gate)."""
    app.console.print(
        f"[{theme.META_STYLE}]loading model directory…[/]",
        highlight=False,
    )
    profile = app.thread_client.execution_profile
    current_route = (profile.connection_id, profile.model_id)
    requested = app.requested_reasoning_effort
    items: list[PickerItem] = []
    current_item: PickerItem | None = None
    for connection_id, models in app.connection_model_catalog():
        for model in models:
            item = _route_item(
                connection_id,
                model,
                current_route=current_route,
                requested_effort=requested,
            )
            if item.value == current_route:
                current_item = item
            else:
                items.append(item)
    if current_item is None:
        efforts = list(
            app.reasoning_options(
                profile.model_id,
                connection_id=profile.connection_id,
            )
        )
        variants, initial = _effort_ladder(efforts, requested)
        current_item = PickerItem(
            value=current_route,
            title=route_title(profile.connection_id, profile.model_id),
            detail="current · not in any catalog",
            variants=variants,
            initial_variant=initial,
        )
    items.insert(0, current_item)
    chosen = await Picker(
        [PickerScope("model directory", items)],
        title="Select model",
        variant_hint="effort",
        compact=True,
    ).run()
    if chosen is None:
        return None
    connection_id, model_id = chosen.value
    # The row's Shift+Tab ladder is a shortcut that pre-answers this step;
    # the explicit dropdown is where the choice is confirmed.
    effort = await _reasoning_via_picker(
        app,
        connection_id=connection_id or None,
        model_id=model_id,
        current_effort=str(chosen.variant) if chosen.variant else "auto",
    )
    if effort is None:
        # Esc at the reasoning step cancels the whole switch, exactly like
        # closing the model dropdown did.
        return None
    # Commit model and effort together (dsh's pairing). A route without a
    # ladder resets to auto: carrying a named effort onto a model that
    # rejects it would fail the switch.
    return await _switch_model_report(
        app,
        connection_id or None,
        model_id,
        reasoning_effort=effort,
        change_effort=True,
    )


async def _cmd_model(app, args: str) -> str | None:
    failure = await app.refresh_execution_state()
    if failure is not None:
        return failure
    wanted = args.strip()
    if not wanted:
        if app.reader.interactive:
            return await _model_via_picker(app)
        return app.model_overview()
    connection, separator, model = wanted.partition(" ")
    if not separator:
        model = connection
        connection = ""
    return await _switch_model_report(app, connection.strip() or None, model.strip())


async def _effort_via_picker(app) -> str | None:
    profile = app.thread_client.execution_profile
    current = app.requested_reasoning_effort
    levels = [
        "auto",
        "none",
        *app.reasoning_options(
            profile.model_id,
            connection_id=profile.connection_id,
        ),
    ]
    items = [
        PickerItem(
            value=level,
            title=effort_label(level),
            detail="current" if level == current else "",
            keywords=level,
        )
        for level in dict.fromkeys(levels)
    ]
    chosen = await Picker(
        [PickerScope(f"reasoning effort · {profile.model_id}", items)],
        title="Reasoning effort",
    ).run()
    if chosen is None:
        return None
    try:
        await app.switch_reasoning_effort(str(chosen.value))
    except (OSError, RuntimeError, ValueError) as exc:
        return f"effort switch failed: {exc}"
    return _effort_switched(app)


async def _cmd_effort(app, args: str) -> str | None:
    failure = await app.refresh_execution_state()
    if failure is not None:
        return failure
    wanted = args.strip()
    if not wanted:
        if app.reader.interactive:
            return await _effort_via_picker(app)
        return (
            f"effort: {effort_label(app.requested_reasoning_effort)} · "
            f"effective: {_effective_effort(app)}"
        )
    try:
        await app.switch_reasoning_effort(wanted)
    except (OSError, RuntimeError, ValueError) as exc:
        return f"effort switch failed: {exc}"
    return _effort_switched(app)


def _effective_effort(app) -> str:
    """The effort the provider is sent, or that it decides itself."""
    effective = app.thread_client.execution_profile.reasoning_effort
    return effort_label(effective) if effective else "provider default"


def _effort_switched(app) -> str:
    return (
        f"effort switched to {effort_label(app.requested_reasoning_effort)} "
        f"(effective: {_effective_effort(app)}; history preserved)"
    )


async def _cmd_context(app, args: str) -> str | None:
    failure = await app.refresh_execution_state()
    if failure is not None:
        return failure
    wanted = args.strip()
    profile = app.thread_client.execution_profile
    if not wanted:
        return (
            f"context cap: {app.requested_context_window} · "
            f"effective: {profile.context_window} tokens"
        )
    try:
        requested = parse_context_window(wanted)
        await app.switch_context_window(requested)
    except (OSError, RuntimeError, ValueError) as exc:
        return f"context switch failed: {exc}"
    profile = app.thread_client.execution_profile
    return (
        f"context cap switched to {app.requested_context_window} "
        f"(effective: {profile.context_window} tokens; history preserved)"
    )


_PERMISSION_CHOICES: dict[str, str | None] = {
    "ask": "ask",
    "read-only": "read_only",
    "read_only": "read_only",
    "full-access": "full_access",
    "full_access": "full_access",
    "inherit": None,
    "default": None,
}


#: The picker's canonical spelling for each distinct permission choice.
_PERMISSION_PICKER_ROWS: tuple[tuple[str, str], ...] = (
    ("ask", "approvals required for sensitive tools"),
    ("read-only", "no writes, no execution"),
    ("full-access", "no approval gate — confirmed semantics"),
    ("inherit", "use the configured default"),
)


async def _permissions_via_picker(app) -> str | None:
    override = app.thread_client.access_preset_override
    current = override.value.replace("_", "-") if override is not None else "inherit"
    items = [
        PickerItem(
            value=name,
            title=name,
            detail=f"current · {description}" if name == current else description,
        )
        for name, description in _PERMISSION_PICKER_ROWS
    ]
    chosen = await Picker(
        [PickerScope("Session access", items)],
        title="Permissions",
    ).run()
    if chosen is None:
        return None
    try:
        return await app.set_access_preset(_PERMISSION_CHOICES[str(chosen.value)])
    except (OSError, RuntimeError, ValueError) as exc:
        return f"Session access update failed: {exc}"


async def _cmd_permissions(app, args: str) -> str | None:
    failure = await app.refresh_execution_state()
    if failure is not None:
        return failure
    wanted = args.strip().casefold()
    if not wanted:
        if app.reader.interactive:
            return await _permissions_via_picker(app)
        return app.access_status()
    if wanted not in _PERMISSION_CHOICES:
        return "usage: /permissions [ask|read-only|full-access|inherit]"
    try:
        return await app.set_access_preset(_PERMISSION_CHOICES[wanted])
    except (OSError, RuntimeError, ValueError) as exc:
        return f"Session access update failed: {exc}"


async def _preset_via_picker(app) -> str | None:
    from core.agent_presets import list_agent_presets

    current = app.thread_client.current_agent_preset_id()
    items: list[PickerItem] = [
        PickerItem(
            value=None,
            title="None · default composition",
            detail="current" if current is None else "",
        )
    ]
    for preset in list_agent_presets(app.thread_client.workspace):
        if preset.broken is not None:
            items.append(
                PickerItem(
                    value=preset.id,
                    title=preset.id,
                    detail=preset.broken,
                    disabled_reason="broken",
                )
            )
            continue
        face = ", ".join(preset.tools) if preset.tools is not None else "all tools"
        if preset.disallowed_tools:
            face = f"{face} except {', '.join(preset.disallowed_tools)}"
        detail = (
            f"[{preset.trust}] {preset.description or preset.display_name} ({face})"
        )
        if preset.id == current:
            detail = f"current · {detail}"
        items.append(PickerItem(value=preset.id, title=preset.id, detail=detail))
    chosen = await Picker(
        [PickerScope("agent presets", items)],
        title="Agent preset",
    ).run()
    if chosen is None:
        return None
    try:
        return app.set_agent_preset(
            str(chosen.value) if chosen.value is not None else None
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return str(exc)


async def _cmd_preset(app, args: str) -> str | None:
    wanted = args.strip()
    if not wanted:
        if app.reader.interactive:
            return await _preset_via_picker(app)
        return app.agent_preset_overview()
    try:
        return app.set_agent_preset(None if wanted == "clear" else wanted)
    except (OSError, RuntimeError, ValueError) as exc:
        return str(exc)


async def _transcript_via_picker(app) -> str | None:
    current = app.renderer.transcript_mode
    items = [
        PickerItem(
            value=mode.value,
            title=mode.value,
            detail="current" if mode is current else "",
        )
        for mode in TranscriptMode
    ]
    chosen = await Picker(
        [PickerScope("transcript detail", items)],
        title="Transcript",
    ).run()
    if chosen is None:
        return None
    return app.set_transcript_mode(str(chosen.value))


async def _cmd_transcript(app, args: str) -> str | None:
    wanted = args.strip()
    if not wanted:
        if app.reader.interactive:
            return await _transcript_via_picker(app)
        return f"transcript mode: {app.renderer.transcript_mode.value}"
    try:
        return app.set_transcript_mode(wanted)
    except ValueError as exc:
        return str(exc)


async def _cmd_raw(app, args: str) -> str | None:
    wanted = args.strip().lower()
    if wanted not in {"", "on", "off"}:
        return "usage: /raw [on|off]"
    enabled = (not app.renderer.raw_output) if not wanted else wanted == "on"
    return app.set_raw_output(enabled)


async def _cmd_rename(app, args: str) -> str | None:
    title = args.strip()
    if not title:
        return "usage: /rename <new title>"
    try:
        thread = app.thread_client.rename_thread(title)
    except (OSError, RuntimeError, ValueError) as exc:
        return f"rename failed: {exc}"
    return f"Session renamed to {thread.title}"


async def _cmd_delete(app, args: str) -> str | None:
    target = args.strip()
    if not target:
        return "usage: /delete <full Session ID> (see /resume all)"
    # Deletion is irreversible, so no prefix expansion here: the exact id
    # must be typed (tab completion fills it in).
    try:
        app.thread_client.delete_session(target)
    except (OSError, RuntimeError, ValueError) as exc:
        return str(exc)
    return f"deleted Session {target}"


async def _cmd_retry(app, args: str) -> str | None:
    if args.strip():
        return "usage: /retry (re-runs this Session's last finished Turn)"
    turn = app.thread_client.last_terminal_turn()
    if turn is None:
        return "no finished Turn to retry"
    try:
        app.thread_client.retry_turn(turn.id)
    except (OSError, RuntimeError, ValueError) as exc:
        return f"retry failed: {exc}"
    if not app.reader.interactive:
        # Piped runs drain the retried Turn before the next stdin line —
        # the same determinism plain messages get from the REPL loop.
        await app.thread_client.wait_until_idle()
    head = turn.prompt.strip().splitlines()[0] if turn.prompt.strip() else ""
    return f"retrying: {_fit_cells(head, _RESUME_TITLE_CELLS)}"


async def _cmd_clear(app, args: str) -> str | None:
    try:
        app.clear_conversation()
    except (RuntimeError, ValueError) as exc:
        return str(exc)
    return "context cleared"


async def _cmd_compact(app, args: str) -> str | None:
    if args.strip():
        return "usage: /compact (no arguments)"
    try:
        return await app.compact_conversation()
    except (RuntimeError, ValueError) as exc:
        return str(exc)


async def _cmd_skills(app, args: str) -> str | None:
    return app.list_skills()


async def _skill_via_picker(app) -> str | None:
    try:
        skills = app.thread_client.skills.list(app.thread_client.project.id).skills
    except (OSError, RuntimeError, ValueError) as exc:
        return f"Skill listing failed: {exc}"
    selected = set(app.selected_skill_ids)
    items = [
        PickerItem(
            value=skill.id,
            title=skill.name,
            detail=(
                f"selected · {skill.description}"
                if skill.id in selected
                else skill.description
            ),
        )
        for skill in skills
        if skill.status == "active"
    ]
    if not items:
        return "no active Skills discovered"
    chosen = await Picker(
        [PickerScope("next-Turn Skills", items)],
        title="Select Skill",
    ).run()
    if chosen is None:
        return None
    return app.select_skill(str(chosen.value))


async def _cmd_skill(app, args: str) -> str | None:
    action, _, target = args.strip().partition(" ")
    if not action:
        if app.reader.interactive:
            return await _skill_via_picker(app)
        return "usage: /skill <id|name> | remove <id|name> | clear"
    if action.lower() == "clear":
        return app.clear_skills()
    if action.lower() == "remove":
        if not target.strip():
            return "usage: /skill remove <id|name>"
        return app.remove_skill(target.strip())
    return app.select_skill(args.strip())


async def _cmd_memory(app, args: str) -> str | None:
    return await management.memory_command(app, args)


async def _cmd_hooks(app, args: str) -> str | None:
    return await management.hooks_command(app, args)


async def _cmd_tasks(app, args: str) -> str | None:
    return await management.tasks_command(app, args)


async def _cmd_usage(app, args: str) -> str | None:
    return await management.usage_command(app, args)


async def _cmd_plugin(app, args: str) -> str | None:
    return await management.plugin_command(app, args)


async def _cmd_plugins(app, args: str) -> str | None:
    if args.strip():
        return "usage: /plugins (use /plugin for installs and toggles)"
    return app.list_plugins()


async def _cmd_login(app, args: str) -> str | None:
    return await management.login_command(app, args)


async def _cmd_logout(app, args: str) -> str | None:
    return await management.logout_command(app, args)


async def _cmd_mcp(app, args: str) -> str | None:
    return await app.manage_mcp(args)


async def _cmd_goal(app, args: str) -> str | None:
    return await app.run_goal_command(args)


async def _cmd_queue(app, args: str) -> str | None:
    prompt = args.strip()
    if not prompt:
        return "usage: /queue <instruction>"
    return app.queue_turn(prompt)


async def _cmd_stop(app, args: str) -> str | None:
    return await app.stop_turn_async()


async def _cmd_exit(app, args: str) -> str | None:
    app.request_exit()
    return None


REGISTRY: dict[str, Command] = {
    c.name: c
    for c in (
        Command("help", "/help", "show this help", _cmd_help),
        Command(
            "status", "/status", "show session, model, and context status", _cmd_status
        ),
        Command(
            "doctor", "/doctor", "check this installation and workspace", _cmd_doctor
        ),
        Command(
            "reconnect", "/reconnect", "Reconnect to the shared service", _cmd_reconnect
        ),
        Command("new", "/new [title]", "start a new conversation", _cmd_new),
        Command(
            "resume",
            "/resume [id|all]",
            "list this directory's Sessions / resume one (id prefix ok)",
            _cmd_resume,
            arguments=_session_id_completions,
        ),
        Command(
            "rename",
            "/rename <title>",
            "rename this Session",
            _cmd_rename,
        ),
        Command(
            "delete",
            "/delete <id>",
            "permanently delete a stored Session",
            _cmd_delete,
            arguments=_session_id_completions,
        ),
        Command(
            "model",
            "/model [connection] [id]",
            "show or switch connection/model",
            _cmd_model,
        ),
        Command(
            "effort",
            "/effort [auto|off|level]",
            "show or switch reasoning effort",
            _cmd_effort,
            arguments=_effort_levels,
        ),
        Command(
            "context",
            "/context [auto|tokens]",
            "show or set this Session's context-window cap",
            _cmd_context,
            arguments=_context_windows,
        ),
        Command(
            "permissions",
            "/permissions [preset]",
            "show or set this Session's tool access",
            _cmd_permissions,
            arguments=_permission_presets,
        ),
        Command(
            "transcript",
            "/transcript [normal|verbose|summary]",
            "show or switch transcript detail (Ctrl+O cycles)",
            _cmd_transcript,
            arguments=_transcript_modes,
        ),
        Command(
            "raw",
            "/raw [on|off]",
            "print answers exactly as written, unwrapped, for copying",
            _cmd_raw,
            arguments=_on_off,
        ),
        Command(
            "preset",
            "/preset [id|clear]",
            "list agent presets or select one for this blank Session",
            _cmd_preset,
        ),
        Command("skills", "/skills", "list discovered Skills", _cmd_skills),
        Command(
            "skill",
            "/skill <id|name>",
            "select a Skill for the next Turn",
            _cmd_skill,
        ),
        Command(
            "memory",
            "/memory [list|read <name>|add <note>]",
            "show or update workspace memory (#<note> appends a bullet)",
            _cmd_memory,
        ),
        Command(
            "hooks",
            "/hooks [list|approve|add|remove]",
            "list, approve, add, or remove hooks",
            _cmd_hooks,
        ),
        Command(
            "tasks",
            "/tasks",
            "show the task board and background shells",
            _cmd_tasks,
        ),
        Command("todos", "/todos", "alias for /tasks", _cmd_tasks),
        Command("t", "/t", "alias for /tasks", _cmd_tasks),
        Command("bashes", "/bashes", "alias for /tasks (background shells)", _cmd_tasks),
        Command("usage", "/usage", "show this console's token usage", _cmd_usage),
        Command("plugins", "/plugins", "list installed Plugins", _cmd_plugins),
        Command(
            "plugin",
            "/plugin [action]",
            "list, install, enable, disable, or remove Plugins",
            _cmd_plugin,
        ),
        Command(
            "login",
            "/login [connection id|status|cancel]",
            "sign in to an OAuth provider",
            _cmd_login,
        ),
        Command(
            "logout",
            "/logout [connection id]",
            "sign out of an OAuth provider",
            _cmd_logout,
        ),
        Command(
            "mcp",
            "/mcp [action]",
            "list, add, test, authorize, review, or manage MCP servers",
            _cmd_mcp,
        ),
        Command(
            "goal",
            "/goal <text> | set <text> | show | edit <text> | pause | resume | continue | wait | reopen [text] | clear | checks [confirm | dismiss | clear | add <command>]",
            "run or manage this Session's durable, steerable Goal",
            _cmd_goal,
        ),
        Command(
            "queue",
            "/queue <instruction>",
            "send an instruction as the next durable Turn",
            _cmd_queue,
        ),
        Command("stop", "/stop", "interrupt the active Turn", _cmd_stop),
        Command(
            "retry",
            "/retry",
            "re-run the last finished Turn with the current model",
            _cmd_retry,
        ),
        Command("clear", "/clear", "clear the conversation context", _cmd_clear),
        Command(
            "compact",
            "/compact",
            "summarize older Turns to free context",
            _cmd_compact,
        ),
        Command(
            "export",
            "/export",
            "write the conversation to a Markdown file",
            _cmd_export,
        ),
        Command("exit", "/exit", "quit (Ctrl+D also works)", _cmd_exit),
    )
}


async def dispatch(app, line: str) -> str | None:
    """Route a ``/command args`` line; unknown commands get a hint."""
    body = line[1:].strip()
    name, _, args = body.partition(" ")
    cmd = REGISTRY.get(name.lower())
    if cmd is None:
        return f"unknown command: /{name} — try /help"
    return await cmd.handler(app, args)
