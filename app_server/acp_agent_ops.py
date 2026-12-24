"""ACP (Agent Client Protocol) entry point for DeepCode.

Speaks ACP over stdio so any ACP editor — Zed, JetBrains, Neovim, Emacs,
VS Code — can drive DeepCode the way it drives Gemini CLI or Copilot CLI.

Two modes:

    python -m app_server.acp_agent          # real: opens the Application
    python -m app_server.acp_agent --echo    # transport only, no model, no writes

The echo mode proves the wire without side effects; it is what the smoke test
uses by default. The real mode opens the same `DeepCodeApplication` that
`app_server/__main__.py` opens, creates one Thread per ACP session, starts a
Turn per prompt, and forwards the broker's live text deltas as
`session/update` chunks.

Sessions are DeepCode Threads, so an ACP client can list, load (with history
replayed as updates), resume, fork, rename, delete and close them. Each
session advertises permission modes (default, accept_edits, plan) and a model
selector grouped by the configured provider connections. Slash commands are
advertised and handled here — a command never reaches the model as literal
text — and enabled Skills become slash commands too.

Stream surface: answers, reasoning, tool calls (with a file diff when the
approval names one), plans, notices and token usage all map onto standard ACP
session updates.

Permission: each Turn runs with the session's permission mode, so a tool that
needs consent emits `approval.requested`. That becomes an ACP
`session/request_permission` back to the editor, and the editor's answer is
written to `approvals.respond`. Nothing is written or executed before the
editor picks an option — the Turn blocks in the approval waiter meanwhile.

Authentication: ``initialize`` advertises one Agent auth method keyed to the
provider already configured with ``deepcode provider set``; ``authenticate``
succeeds only when at least one enabled connection is fully configured.

Trust: a Project starts untrusted, and a Turn refuses to run in one. ACP has
no editor-visible trust prompt, so pass ``--trust`` when the editor itself is
the explicit grant (``deepcode acp --trust``); it trusts exactly the working
directory the ACP session names. Without it, ``session/prompt`` returns an
actionable error instead of silently running in an untrusted folder.

Run it as ``deepcode acp`` (or ``python -m app_server.acp_agent``); it needs
the optional dependency: ``pip install .[acp]``
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import uuid
from pathlib import Path
from typing import Any
import acp
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    AuthenticateResponse,
    AuthMethodAgent,
    AvailableCommand,
    AvailableCommandsUpdate,
    ConfigOptionUpdate,
    CurrentModeUpdate,
    Implementation,
    ListSessionsResponse,
    LoadSessionResponse,
    PromptCapabilities,
    PromptResponse,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionConfigSelectGroup,
    SessionConfigSelectOption,
    SessionDeleteCapabilities,
    SessionForkCapabilities,
    SessionInfo,
    SessionInfoUpdate,
    SessionListCapabilities,
    SessionOptionsCapabilities,
    SessionOptionsResponse,
    SessionResumeCapabilities,
    SessionStatusCapabilities,
    SessionStatusResponse,
    SessionTitleCapabilities,
    SetSessionConfigOptionResponse,
    SetSessionTitleResponse,
    TextContentBlock,
    UsageUpdate,
)
from app_server.acp_events import AcpEventBridge, history_updates
from app_server.acp_support import (
    BUILTIN_COMMANDS,
    DEFAULT_MODE_ID,
    MODE_BY_ID,
    PERMISSION_MODE_BY_ID,
    PROMPT_COMMAND_TEMPLATES,
    SKILL_NAME,
    expand_prompt_command,
)
from app_server.acp_support import (
    SessionState as _SessionState,
)
from app_server.acp_support import (
    cursor_offset as _cursor_offset,
)
from app_server.acp_support import (
    edit_content as _edit_content,
)
from app_server.acp_support import (
    history_snapshot as _history_snapshot,
)
from app_server.acp_support import (
    initial_model as _initial_model,
)
from app_server.acp_support import (
    mode_state as _mode_state,
)
from app_server.acp_support import (
    model_option as _model_option,
)
from app_server.acp_support import (
    model_value as _model_value,
)
from app_server.acp_support import (
    notice_update as _notice_update,
)
from app_server.acp_support import (
    parse_model_value as _parse_model_value,
)
from app_server.acp_support import (
    plan_entries as _plan_entries,
)
from app_server.acp_support import (
    prompt_parts as _prompt_parts,
)
from app_server.acp_support import (
    system_prompt_text as _system_prompt_text,
)
from app_server.acp_support import (
    usage_total as _usage_total,
)
from core.version import __version__
import sys as _sys


class DeepCodeAcpAgentOps:
    def _handle(
        self,
        event: Any,
        session_id: str,
        turn_id: str | None,
        application: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> str | None:
        """Delegate one broker message to the event bridge."""
        kind = str(getattr(event, "type", ""))
        if (
            getattr(event, "delta", None) is None
            and kind.startswith("turn.")
            and kind
            not in {
                "turn.plan.updated",
                "turn.usage.recorded",
                "turn.completed",
                "turn.failed",
                "turn.cancelled",
            }
        ):
            print(f"acp: event {kind}", flush=True)
        return self._events.handle(
            event,
            session_id,
            turn_id,
            emit=self._emit,
            state_for=self._sessions.get,
            client=self._client,
            application=application,
            loop=loop,
        )


    def _emit(
        self,
        session_id: str,
        update: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        try:
            asyncio.run_coroutine_threadsafe(
                self._update(session_id, update), loop
            ).result(timeout=10)
        except Exception as exc:  # noqa: BLE001 - dropped update is not fatal
            # A dropped update is not fatal; the turn continues.
            print(f"acp: could not deliver update: {exc}", flush=True)


    async def _notice(
        self,
        session_id: str,
        title: str,
        description: str,
        *,
        severity: str = "info",
    ) -> None:
        await self._update(
            session_id, _notice_update(title, description, severity)
        )


    async def _update(self, session_id: str, update: Any) -> None:
        if self._client is None:
            return
        await self._client.session_update(session_id, update)


    async def _send(self, session_id: str, text: str) -> None:
        """Backwards-compatible text helper (used by echo and older callers)."""
        if not text:
            return
        await self._update(
            session_id, AgentMessageChunk(content=TextContentBlock(text=text))
        )


    async def _ask_permission(self, *args: Any, **kwargs: Any) -> str:
        """Backwards-compatible wrapper around the event bridge helper."""
        from app_server.acp_events import ask_permission

        return await ask_permission(self._client, *args, **kwargs)


    def _resolve_approval(
        self,
        event: Any,
        session_id: str,
        application: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        """Backwards-compatible wrapper; the bridge owns approval handling."""
        self._events._resolve_approval(
            event,
            session_id,
            emit=self._emit,
            state_for=self._sessions.get,
            client=self._client,
            application=application,
            loop=loop,
        )
