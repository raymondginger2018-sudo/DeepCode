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

PROTOCOL_VERSION = 1
AGENT_INFO = Implementation(name="deepcode", title="DeepCode", version=__version__)
AUTH_METHOD_ID = "deepcode-provider"
AUTH_METHOD = AuthMethodAgent(
    id=AUTH_METHOD_ID,
    name="DeepCode provider",
    description=(
        "Use a provider already configured by `deepcode provider set`. "
        "Editors do not need to send a key over ACP."
    ),
)
TURN_TIMEOUT_SECONDS = 300.0
MAX_MODELS_PER_CONNECTION = 100
MODEL_CACHE_SECONDS = 120.0

__all__ = [
    "AUTH_METHOD_ID",
    "DeepCodeAcpAgent",
    # Re-exported helpers keep `from app_server.acp_agent import _edit_content`
    # and friends working for tests and older callers.
    "_edit_content",
    "_parse_model_value",
    "_plan_entries",
    "_prompt_parts",
    "_usage_total",
    "main",
]


class DeepCodeAcpAgent(acp.Agent):
    def __init__(
        self,
        *,
        echo: bool = False,
        database: str | None = None,
        trust_workspace: bool = False,
    ) -> None:
        self.echo = echo
        self.database = database
        self.trust_workspace = trust_workspace
        self._client: acp.Client | None = None
        self._application: Any = None
        self._threads: dict[str, str] = {}
        self._sessions: dict[str, _SessionState] = {}
        self._cancelled: dict[str, asyncio.Event] = {}
        self._events = AcpEventBridge()
        self._model_groups: list[Any] | None = None
        self._model_groups_at = 0.0

    # -- ACP surface ------------------------------------------------------

    def on_connect(self, client: acp.Client) -> None:
        self._client = client

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: Any = None,
        client_info: Any = None,
        **kwargs: Any,
    ) -> acp.InitializeResponse:
        return acp.InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_capabilities=AgentCapabilities(
                load_session=True,
                prompt_capabilities=PromptCapabilities(
                    image=True, audio=False, embedded_context=True
                ),
                session_capabilities=SessionCapabilities(
                    list=SessionListCapabilities(),
                    delete=SessionDeleteCapabilities(),
                    resume=SessionResumeCapabilities(),
                    fork=SessionForkCapabilities(),
                    status=SessionStatusCapabilities(),
                    options=SessionOptionsCapabilities(),
                    title=SessionTitleCapabilities(),
                    close=SessionCloseCapabilities(),
                ),
            ),
            auth_methods=[] if self.echo else [AUTH_METHOD],
            agent_info=AGENT_INFO,
        )

    async def authenticate(
        self, method_id: str, **kwargs: Any
    ) -> AuthenticateResponse:
        """Confirm the provider the editor selected is actually usable.

        No secret crosses ACP: the key stays in DeepCode's credential store,
        and this only checks that one enabled connection is configured.
        """
        if method_id != AUTH_METHOD_ID:
            raise acp.RequestError.invalid_params(
                {"methodId": method_id, "supported": [AUTH_METHOD_ID]}
            )
        if not self._provider_configured():
            raise acp.RequestError.auth_required(
                {
                    "hint": (
                        "No enabled provider is configured. Run "
                        "`deepcode provider list` and `deepcode provider set`."
                    )
                }
            )
        return AuthenticateResponse()

    @staticmethod
    def _provider_configured() -> bool:
        from core.application.llm_configuration_service import (
            LLMConfigurationService,
        )

        service = LLMConfigurationService()
        try:
            view = service.list_connections()
        finally:
            service.close()
        return any(
            connection.get("configured") and connection.get("enabled", True)
            for connection in view.get("connections", ())
        )

    async def new_session(
        self,
        cwd: str,
        additional_directories: Any = None,
        mcp_servers: Any = None,
        system_prompt: Any = None,
        config_options: Any = None,
        **kwargs: Any,
    ) -> acp.NewSessionResponse:
        if mcp_servers:
            print(
                "acp: per-session mcpServers are not supported; "
                "configure MCP in ~/.deepcode instead",
                file=sys.stderr,
            )
        append_prompt = _system_prompt_text(system_prompt)
        connection_id, model = _initial_model(config_options)
        if self.echo:
            session_id = f"deepcode_{uuid.uuid4().hex[:12]}"
            state = _SessionState(
                session_id=session_id,
                cwd=cwd,
                title=Path(cwd).name or "workspace",
                connection_id=connection_id,
                model=model,
            )
        else:
            thread = await asyncio.to_thread(
                self._open_session_thread,
                cwd,
                append_prompt,
                connection_id,
                model,
                tuple(additional_directories or ()),
            )
            session_id = thread.id
            state = await asyncio.to_thread(self._state_for_thread, thread)
        self._remember(state)
        if not self.echo:
            await self._send_commands(session_id)
        return acp.NewSessionResponse(
            session_id=session_id,
            modes=_mode_state(state),
            config_options=await self._config_options(session_id),
        )

    async def list_sessions(
        self,
        cwd: str | None = None,
        cursor: str | None = None,
        archived: str | None = None,
        **kwargs: Any,
    ) -> ListSessionsResponse:
        if self.echo:
            return ListSessionsResponse(sessions=[])
        offset = _cursor_offset(cursor)
        include_archived = archived in {"include", "only"}
        threads = await asyncio.to_thread(
            lambda: self._app().threads.list(
                cwd=cwd or None,
                include_archived=include_archived,
                limit=100,
                offset=offset,
            )
        )
        sessions = []
        for thread in threads:
            is_archived = getattr(thread, "archived_at", None) is not None
            if archived == "only" and not is_archived:
                continue
            if archived in {None, "exclude"} and is_archived:
                continue
            updated = getattr(thread, "updated_at", None)
            sessions.append(
                SessionInfo(
                    session_id=thread.id,
                    cwd=thread.workspace_path,
                    title=thread.title,
                    archived=is_archived,
                    updated_at=updated.isoformat() if updated else None,
                )
            )
        next_cursor = str(offset + 100) if len(sessions) == 100 else None
        return ListSessionsResponse(sessions=sessions, next_cursor=next_cursor)

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: Any = None,
        additional_directories: Any = None,
        system_prompt: Any = None,
        config_options: Any = None,
        **kwargs: Any,
    ) -> LoadSessionResponse:
        thread = await asyncio.to_thread(self._thread_for, session_id)
        state = await asyncio.to_thread(self._state_for_thread, thread)
        self._remember(state)
        await self._replay_history(state)
        await self._send_commands(session_id)
        await self._update(session_id, SessionInfoUpdate(title=state.title))
        return LoadSessionResponse(
            modes=_mode_state(state),
            config_options=await self._config_options(session_id),
        )

    async def resume_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: Any = None,
        mcp_servers: Any = None,
        system_prompt: Any = None,
        config_options: Any = None,
        **kwargs: Any,
    ) -> acp.ResumeSessionResponse:
        thread = await asyncio.to_thread(
            lambda: self._app().threads.resume(
                session_id, workspace_path=cwd
            )
        )
        state = await asyncio.to_thread(self._state_for_thread, thread)
        self._remember(state)
        await self._send_commands(session_id)
        return acp.ResumeSessionResponse(
            modes=_mode_state(state),
            config_options=await self._config_options(session_id),
        )

    async def fork_session(
        self,
        session_id: str,
        cwd: str,
        cursor_id: str | None = None,
        additional_directories: Any = None,
        mcp_servers: Any = None,
        system_prompt: Any = None,
        config_options: Any = None,
        **kwargs: Any,
    ) -> acp.ForkSessionResponse:
        source = self._sessions.get(session_id)
        forked = await asyncio.to_thread(
            lambda: self._app().threads.fork(session_id, title=None)
        )
        state = await asyncio.to_thread(
            self._state_for_thread,
            forked,
            source.mode_id if source else DEFAULT_MODE_ID,
        )
        self._remember(state)
        await self._send_commands(forked.id)
        return acp.ForkSessionResponse(
            session_id=forked.id,
            modes=_mode_state(state),
            config_options=await self._config_options(forked.id),
        )

    async def delete_session(
        self, session_id: str, **kwargs: Any
    ) -> acp.DeleteSessionResponse:
        await asyncio.to_thread(self._app().deletions.delete, session_id)
        self._forget(session_id)
        return acp.DeleteSessionResponse()

    async def close_session(
        self, session_id: str, **kwargs: Any
    ) -> acp.CloseSessionResponse | None:
        self._forget(session_id)
        return None

    async def set_session_title(
        self, session_id: str, title: str, **kwargs: Any
    ) -> SetSessionTitleResponse:
        thread = await asyncio.to_thread(
            self._app().threads.rename, session_id, title
        )
        state = self._require_session(session_id)
        state.title = thread.title
        await self._update(session_id, SessionInfoUpdate(title=thread.title))
        return SetSessionTitleResponse(title=thread.title)

    async def session_status(
        self, session_id: str, **kwargs: Any
    ) -> SessionStatusResponse:
        if session_id in self._sessions:
            return SessionStatusResponse(status="open")
        await asyncio.to_thread(self._thread_for, session_id)
        return SessionStatusResponse(status="saved")

    async def session_options(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        session_id: str | None = None,
        **kwargs: Any,
    ) -> SessionOptionsResponse:
        state = self._sessions.get(session_id or "")
        if state is None:
            state = _SessionState(session_id=session_id or "", cwd=cwd)
        return SessionOptionsResponse(
            modes=_mode_state(state),
            config_options=await self._config_options(
                session_id or "", cwd=cwd
            ),
        )

    async def set_session_mode(
        self, session_id: str, mode_id: str, **kwargs: Any
    ) -> None:
        state = self._require_session(session_id)
        if mode_id not in MODE_BY_ID:
            raise acp.RequestError.invalid_params(
                {"modeId": mode_id, "supported": list(MODE_BY_ID)}
            )
        state.mode_id = mode_id
        await self._update(
            session_id, CurrentModeUpdate(current_mode_id=mode_id)
        )

    async def set_config_option(
        self, config_id: str, session_id: str, value: str | bool, **kwargs: Any
    ) -> SetSessionConfigOptionResponse | None:
        if config_id != "model":
            raise acp.RequestError.invalid_params(
                {"configId": config_id, "supported": ["model"]}
            )
        state = self._require_session(session_id)
        connection_id, model = _parse_model_value(str(value))
        if state.thread_id is not None:
            thread = await asyncio.to_thread(
                self._app().threads.set_execution_selection,
                state.thread_id,
                connection_id=connection_id,
                model=model,
            )
            state.connection_id = thread.connection_id
            state.model = thread.model
        else:
            state.connection_id = connection_id
            state.model = model
        options = await self._config_options(session_id)
        await self._update(
            session_id, ConfigOptionUpdate(config_options=options)
        )
        return SetSessionConfigOptionResponse(config_options=options)

    async def prompt(
        self,
        session_id: str,
        prompt: Any,
        **kwargs: Any,
    ) -> PromptResponse:
        cancelled = self._cancelled.setdefault(session_id, asyncio.Event())
        text, images = _prompt_parts(prompt)

        if self.echo:
            await self._update(
                session_id,
                AgentMessageChunk(
                    content=TextContentBlock(
                        text=(
                            f"DeepCode ACP echo received {len(text)} characters "
                            f"and {len(images)} image(s) in {session_id}.\n"
                            "Read-only: no file was read, no command ran, "
                            "no model was called."
                        )
                    )
                ),
            )
            return PromptResponse(stop_reason="end_turn")

        state = self._sessions.get(session_id)
        if state is None:
            raise acp.RequestError.resource_not_found(session_id)
        handled, text, skill_ids = await self._dispatch_command(state, text)
        if handled:
            return PromptResponse(stop_reason="end_turn")
        if not text.strip() and not images:
            raise acp.RequestError.invalid_params(
                {"hint": "the prompt contains no text or image"}
            )
        thread_id = self._threads.get(session_id)
        if thread_id is None:
            raise acp.RequestError.resource_not_found(session_id)

        stop_reason = await asyncio.to_thread(
            self._run_turn,
            session_id,
            thread_id,
            text,
            cancelled,
            asyncio.get_running_loop(),
            images=images,
            skill_ids=skill_ids,
            mode_id=state.mode_id,
        )
        return PromptResponse(stop_reason=stop_reason)

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        self._cancelled.setdefault(session_id, asyncio.Event()).set()

    # -- Application plumbing --------------------------------------------

    def _app(self) -> Any:
        if self._application is None:
            from core.application.application import DeepCodeApplication

            self._application = DeepCodeApplication.open(
                self.database,
                host_surface="app_server",
                run_automation_scheduler=False,
            )
        return self._application

    def _open_thread(self, cwd: str) -> str:
        """One Project and one Thread for this ACP session."""
        return self._open_session_thread(cwd, None, None, None, ()).id

    def _open_session_thread(
        self,
        cwd: str,
        append_system_prompt: str | None,
        connection_id: str | None,
        model: str | None,
        additional_directories: tuple[str, ...],
    ) -> Any:
        from core.domain.project import TrustState

        application = self._app()
        project = self._existing_project(application, cwd)
        trust_state = (
            TrustState.TRUSTED if self.trust_workspace else TrustState.UNTRUSTED
        )
        if project is None:
            project = application.projects.add(
                str(cwd), trust_state=trust_state
            )
        elif self.trust_workspace and project.trust_state is not TrustState.TRUSTED:
            project = application.projects.update(
                project.id, trust_state=TrustState.TRUSTED
            )
        return application.threads.start(
            project.id,
            title=f"ACP: {Path(str(cwd)).name or 'workspace'}",
            workspace_path=str(cwd),
            connection_id=connection_id,
            model=model,
            additional_directories=additional_directories,
            append_system_prompt=append_system_prompt,
        )

    @staticmethod
    def _existing_project(application: Any, cwd: str) -> Any:
        """Reuse the Project already registered for this directory, if any."""
        for project in application.projects.list(limit=500):
            if project.canonical_path == str(cwd):
                return project
        return None

    def _thread_for(self, session_id: str) -> Any:
        try:
            return self._app().threads.read(session_id)
        except Exception as exc:
            raise acp.RequestError.resource_not_found(session_id) from exc

    def _state_for_thread(
        self, thread: Any, mode_id: str = DEFAULT_MODE_ID
    ) -> _SessionState:
        context_window = getattr(thread, "context_window", None) or 0
        try:
            from core.domain.execution_profile import ExecutionSelection

            profile = self._app().llm.resolve(
                thread.workspace_path,
                ExecutionSelection(
                    connection_id=thread.connection_id,
                    model_id=thread.model,
                ),
            )
            context_window = profile.context_window or context_window
        except Exception as exc:  # noqa: BLE001 - menu must open unconfigured
            # A provider may be unconfigured; the menu must still open.
            print(f"acp: could not resolve profile: {exc}", flush=True)
        return _SessionState(
            session_id=thread.id,
            cwd=thread.workspace_path,
            thread_id=thread.id,
            project_id=thread.project_id,
            title=thread.title,
            mode_id=mode_id,
            connection_id=getattr(thread, "connection_id", None),
            model=getattr(thread, "model", None),
            context_window=context_window,
        )

    def _remember(self, state: _SessionState) -> None:
        self._sessions[state.session_id] = state
        if state.thread_id is not None:
            self._threads[state.session_id] = state.thread_id
        self._cancelled.setdefault(state.session_id, asyncio.Event())

    def _forget(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        self._threads.pop(session_id, None)
        self._cancelled.pop(session_id, None)

    def _require_session(self, session_id: str) -> _SessionState:
        state = self._sessions.get(session_id)
        if state is None:
            if self.echo:
                state = _SessionState(session_id=session_id, cwd="")
                self._remember(state)
                return state
            raise acp.RequestError.resource_not_found(session_id)
        return state

    # -- model and command surfaces --------------------------------------

    async def _config_options(
        self, session_id: str = "", *, cwd: str | None = None
    ) -> list[Any]:
        state = self._sessions.get(session_id)
        workspace = cwd or (state.cwd if state is not None else "")
        if self.echo or not workspace:
            current = _model_value(
                state.connection_id if state else None,
                state.model if state else None,
            )
            return [_model_option([], current)]
        return await asyncio.to_thread(
            self._config_options_sync,
            workspace,
            state.connection_id if state else None,
            state.model if state else None,
        )

    def _config_options_sync(
        self,
        workspace: str,
        connection_id: str | None,
        model: str | None,
    ) -> list[Any]:
        groups = self._model_groups_cached()
        current = _model_value(connection_id, model)
        if not current:
            try:
                from core.domain.execution_profile import ExecutionSelection

                profile = self._app().llm.resolve(
                    workspace,
                    ExecutionSelection(
                        connection_id=connection_id, model_id=model
                    ),
                )
                current = _model_value(profile.connection_id, profile.model_id)
            except Exception as exc:  # noqa: BLE001 - empty picker is fine
                # An empty picker beats a failed session.
                print(f"acp: could not resolve model: {exc}", flush=True)
                current = model or ""
        return [_model_option(groups, current)]

    def _model_groups_cached(self) -> list[Any]:
        now = time.monotonic()
        if (
            self._model_groups is not None
            and now - self._model_groups_at < MODEL_CACHE_SECONDS
        ):
            return self._model_groups
        groups: list[Any] = []
        try:
            connections = self._app().llm.list_connections().get(
                "connections", ()
            )
        except Exception as exc:  # noqa: BLE001 - picker is optional
            print(f"acp: could not list connections: {exc}", flush=True)
            connections = ()
        for connection in connections:
            if not (
                connection.get("configured")
                and connection.get("enabled", True)
            ):
                continue
            try:
                catalog = self._app().llm.list_models(connection["id"])
            except Exception as exc:  # noqa: BLE001 - one bad provider only
                # One bad provider must not hide the others.
                print(
                    f"acp: could not list models for "
                    f"{connection.get('id')}: {exc}",
                    flush=True,
                )
                continue
            options = [
                SessionConfigSelectOption(
                    value=_model_value(connection["id"], item.get("id")),
                    name=str(item.get("name") or item.get("id")),
                )
                for item in catalog.get("models", ())[:MAX_MODELS_PER_CONNECTION]
                if item.get("id")
            ]
            if options:
                groups.append(
                    SessionConfigSelectGroup(
                        group=str(connection["id"]),
                        name=str(
                            connection.get("label") or connection["id"]
                        ),
                        options=options,
                    )
                )
        self._model_groups = groups
        self._model_groups_at = now
        return groups

    async def _send_commands(self, session_id: str) -> None:
        if self.echo:
            return
        state = self._sessions.get(session_id)
        if state is None or state.project_id is None:
            return
        commands, skills = await asyncio.to_thread(
            self._commands_for, state.project_id
        )
        state.skill_commands = skills
        await self._update(
            session_id,
            AvailableCommandsUpdate(available_commands=commands),
        )

    def _commands_for(
        self, project_id: str
    ) -> tuple[list[AvailableCommand], dict[str, tuple[str, str | None]]]:
        commands = list(BUILTIN_COMMANDS)
        skills: dict[str, tuple[str, str | None]] = {}
        try:
            discovery = self._app().skills.list(project_id)
        except Exception as exc:  # noqa: BLE001 - commands must still list
            print(f"acp: could not list skills: {exc}", flush=True)
            return commands, skills
        used = {command.name for command in commands}
        for skill in discovery.skills:
            if not getattr(skill, "enabled", True) or not getattr(
                skill, "selectable", True
            ):
                continue
            name = str(getattr(skill, "name", "") or "")
            if not SKILL_NAME.match(name) or name in used:
                continue
            description = (
                getattr(skill, "short_description", None)
                or getattr(skill, "description", "")
                or f"Skill {skill.id}"
            )
            commands.append(
                AvailableCommand(name=name, description=str(description)[:200])
            )
            skills[name] = (
                str(skill.id),
                getattr(skill, "default_prompt", None),
            )
            used.add(name)
        return commands, skills

    async def _dispatch_command(
        self, state: _SessionState, text: str
    ) -> tuple[bool, str, tuple[str, ...]]:
        raw = text.lstrip()
        if not raw.startswith("/"):
            return False, text, ()
        head, _, rest = raw.partition(" ")
        name = head[1:].strip()
        if not name:
            return False, text, ()
        lowered = name.lower()
        argument = rest.strip()

        if lowered == "help":
            await self._notice(
                state.session_id,
                "DeepCode ACP",
                "Commands: "
                + ", ".join(command.name for command in BUILTIN_COMMANDS)
                + ". Enabled Skills also appear in the slash menu.",
            )
            return True, "", ()
        if lowered == "status":
            lines = [
                f"Session: {state.title or state.session_id}",
                f"Thread: {state.thread_id or state.session_id}",
                f"Workspace: {state.cwd}",
                f"Mode: {state.mode_id}",
                f"Model: {_model_value(state.connection_id, state.model) or 'default'}",
            ]
            await self._notice(state.session_id, "Session", "\n".join(lines))
            return True, "", ()
        if lowered == "context":
            usage: dict[str, Any] = {}
            if state.thread_id:
                usage = await asyncio.to_thread(
                    self._thread_usage, state.thread_id
                )
            total = _usage_total(usage)
            await self._update(
                state.session_id,
                UsageUpdate(used=total, size=state.context_window or 0),
            )
            await self._notice(
                state.session_id,
                "Context",
                f"{total} tokens used"
                + (
                    f" of {state.context_window}"
                    if state.context_window
                    else ""
                ),
            )
            return True, "", ()
        if lowered == "model":
            if argument:
                await self.set_config_option(
                    "model", state.session_id, argument
                )
            else:
                await self._update(
                    state.session_id,
                    ConfigOptionUpdate(
                        config_options=await self._config_options(
                            state.session_id
                        )
                    ),
                )
            return True, "", ()
        if lowered == "mode":
            if argument:
                await self.set_session_mode(state.session_id, argument)
            else:
                await self._notice(
                    state.session_id,
                    "Mode",
                    f"Current: {state.mode_id}. Available: "
                    + ", ".join(MODE_BY_ID),
                )
            return True, "", ()
        if lowered == "plan":
            await self.set_session_mode(state.session_id, "plan")
            return True, "", ()
        if lowered == "skills":
            skills: dict[str, tuple[str, str | None]] = {}
            if state.project_id is not None:
                _, skills = await asyncio.to_thread(
                    self._commands_for, state.project_id
                )
            if not skills:
                await self._notice(
                    state.session_id, "Skills", "No enabled Skills found."
                )
            else:
                await self._notice(
                    state.session_id,
                    "Skills",
                    "\n".join(f"/{name}" for name in sorted(skills)),
                )
            return True, "", ()
        if lowered == "add-dir":
            thread_id = state.thread_id
            if thread_id is None:
                await self._notice(
                    state.session_id,
                    "Add directory",
                    "Open a session before adding directories.",
                    severity="warning",
                )
                return True, "", ()
            directory = argument.strip().strip('"').strip("'").strip()
            if not directory:
                await self._notice(
                    state.session_id,
                    "Add directory",
                    "Usage: /add-dir <path>",
                    severity="warning",
                )
                return True, "", ()
            from core.application.errors import InvalidArgumentError

            try:
                directories = await asyncio.to_thread(
                    self._app().threads.add_additional_directories,
                    thread_id,
                    (directory,),
                )
            except InvalidArgumentError as exc:
                await self._notice(
                    state.session_id,
                    "Add directory",
                    str(exc),
                    severity="warning",
                )
                return True, "", ()
            await self._notice(
                state.session_id,
                "Add directory",
                "Writable roots: "
                + ", ".join(directories)
                + " (applies from the next turn).",
            )
            return True, "", ()

        template = PROMPT_COMMAND_TEMPLATES.get(lowered)
        if template is not None:
            return False, expand_prompt_command(template, argument), ()

        skill = state.skill_commands.get(name)
        if skill is not None:
            skill_id, default_prompt = skill
            prompt = argument or (default_prompt or "").strip()
            if not prompt:
                await self._notice(
                    state.session_id,
                    "Skill",
                    f"/{name} needs a request after the command.",
                    severity="warning",
                )
                return True, "", ()
            return False, prompt, (skill_id,)

        await self._notice(
            state.session_id,
            "Unknown command",
            f"/{name} is not available. Type /help for the list.",
            severity="warning",
        )
        return True, "", ()

    # -- history replay ---------------------------------------------------

    async def _replay_history(self, state: _SessionState) -> None:
        if state.thread_id is None:
            return
        items, plan, usage = await asyncio.to_thread(
            self._history_snapshot, state.thread_id
        )
        for update in history_updates(
            items, plan, usage, state.context_window
        ):
            await self._update(state.session_id, update)

    def _history_snapshot(
        self, thread_id: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
        return _history_snapshot(self._app(), thread_id)

    def _thread_usage(self, thread_id: str) -> dict[str, int]:
        _, _, usage = self._history_snapshot(thread_id)
        return usage

    # -- turns ------------------------------------------------------------

    def _run_turn(
        self,
        session_id: str,
        thread_id: str,
        text: str,
        cancelled: asyncio.Event,
        loop: asyncio.AbstractEventLoop,
        *,
        images: tuple[str, ...] = (),
        skill_ids: tuple[str, ...] = (),
        mode_id: str = DEFAULT_MODE_ID,
    ) -> str:
        """Blocking; runs in a worker thread. Returns the ACP stop reason."""
        from core.application.errors import ProjectNotTrustedError
        from core.domain.execution_permission import ExecutionPermissionMode
        from core.domain.message_provenance import ClientSurface

        application = self._app()
        broker = application.broker
        token = broker.subscribe()
        state = self._sessions.get(session_id)

        try:
            try:
                snapshot = application.turns.start(
                    thread_id,
                    prompt=text,
                    message_id=f"msg_{uuid.uuid4().hex[:12]}",
                    images=images,
                    skill_ids=skill_ids,
                    connection_id=state.connection_id if state else None,
                    model=state.model if state else None,
                    client_surface=ClientSurface.APP_SERVER,
                    execution_permission_mode=ExecutionPermissionMode(
                        PERMISSION_MODE_BY_ID.get(mode_id, "default")
                    ),
                )
            except ProjectNotTrustedError as exc:
                # ACP has no editor trust prompt; tell the editor how to grant
                # it rather than surfacing a bare internal error.
                raise acp.RequestError.invalid_params(
                    {
                        "hint": (
                            "This workspace is not trusted. Restart the agent "
                            "as `deepcode acp --trust` (the editor launch is "
                            "the grant), or trust it once with the CLI."
                        ),
                        "threadId": str(thread_id),
                    }
                ) from exc
            turn_id = getattr(snapshot.turn, "id", None)
            deadline = time.monotonic() + TURN_TIMEOUT_SECONDS

            while time.monotonic() < deadline:
                if cancelled.is_set():
                    self._interrupt_turn(application, thread_id, turn_id)
                    return "cancelled"
                broker.wait_for_events(token, timeout=0.25)
                for event in broker.drain(token).events:
                    outcome = self._handle(
                        event, session_id, turn_id, application, loop
                    )
                    if outcome is not None:
                        return outcome
            return "max_tokens"
        finally:
            broker.unsubscribe(token)

    @staticmethod
    def _interrupt_turn(
        application: Any, thread_id: str, turn_id: str | None
    ) -> None:
        """Stop the Turn the editor cancelled; harmless if it already ended."""
        if not turn_id:
            return
        try:
            application.turns.interrupt(thread_id, turn_id)
        except Exception as exc:  # noqa: BLE001 - terminal Turn is harmless
            # A terminal Turn needs no cleanup.
            print(f"acp: could not interrupt {turn_id}: {exc}", flush=True)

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="DeepCode ACP agent over stdio"
    )
    parser.add_argument(
        "--echo",
        action="store_true",
        help="answer locally instead of opening the Application",
    )
    parser.add_argument(
        "--database", default=None, help="override the SQLite path"
    )
    parser.add_argument(
        "--trust",
        action="store_true",
        help=(
            "trust the ACP session's working directory "
            "(the editor launch is the grant)"
        ),
    )
    arguments = parser.parse_args(argv)
    agent = DeepCodeAcpAgent(
        echo=arguments.echo,
        database=arguments.database,
        trust_workspace=arguments.trust,
    )
    asyncio.run(acp.run_agent(agent, use_unstable_protocol=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
