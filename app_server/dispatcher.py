"""JSON-RPC method dispatch; transport validation ends at this boundary."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app_server.connection import ConnectionState
from app_server.handlers.automation import AutomationHandlers
from app_server.handlers.catalog import CatalogHandlers
from app_server.handlers.extensions import ExtensionHandlers
from app_server.handlers.goals import GoalHandlers
from app_server.handlers.operations import OperationHandlers
from app_server.handlers.settings import SettingsHandlers
from app_server.handlers.threads import ThreadHandlers
from app_server.handlers.workspace import WorkspaceHandlers
from app_server.params import Params
from app_server.errors import (
    InvalidParams,
    MethodNotFound,
    NotInitialized,
    ProtocolMismatch,
)
from app_server.protocol import methods as rpc_methods
from app_server.protocol.codec import DEFAULT_MAX_MESSAGE_BYTES
from app_server.protocol.models import Request
from app_server.protocol.retry import retry_capabilities
from app_server.protocol.timeouts import timeout_capabilities
from core.application.application import DeepCodeApplication
from core.application.views import (
    directory_listing_view,
    project_view,
)
from core.domain.message_provenance import ClientSurface
from core.domain.project import TrustState
from core.version import __version__

PROTOCOL_VERSION = "1.0"
SERVER_VERSION = __version__


Handler = Callable[[Params], Any]


class Dispatcher(
    CatalogHandlers,
    GoalHandlers,
    WorkspaceHandlers,
    SettingsHandlers,
    ExtensionHandlers,
    AutomationHandlers,
    ThreadHandlers,
    OperationHandlers,
):
    def __init__(
        self,
        application: DeepCodeApplication,
        connection: ConnectionState,
        *,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        service_info: dict[str, Any] | None = None,
    ) -> None:
        self.application = application
        self.connection = connection
        self.max_message_bytes = max_message_bytes
        self.service_info = service_info
        self._handlers: dict[str, Handler] = {
            rpc_methods.INITIALIZE: self._initialize,
            rpc_methods.SHUTDOWN: self._shutdown,
            rpc_methods.PROJECT_LIST: self._project_list,
            rpc_methods.PROJECT_ADD: self._project_add,
            rpc_methods.PROJECT_READ: self._project_read,
            rpc_methods.PROJECT_UPDATE: self._project_update,
            rpc_methods.PROJECT_REMOVE: self._project_remove,
            rpc_methods.DIRECTORY_LIST: self._directory_list,
            rpc_methods.SETTINGS_READ: self._settings_read,
            rpc_methods.SETTINGS_UPDATE: self._settings_update,
            rpc_methods.PROVIDER_LIST: self._provider_list,
            rpc_methods.PROVIDER_UPSERT: self._provider_upsert,
            rpc_methods.PROVIDER_REMOVE: self._provider_remove,
            rpc_methods.PROVIDER_TEST: self._provider_test,
            rpc_methods.PROVIDER_LOGIN_START: self._provider_login_start,
            rpc_methods.PROVIDER_LOGIN_POLL: self._provider_login_poll,
            rpc_methods.PROVIDER_LOGIN_CANCEL: self._provider_login_cancel,
            rpc_methods.PROVIDER_LOGOUT: self._provider_logout,
            rpc_methods.PROVIDER_DISCOVER: self._provider_discover,
            rpc_methods.MODEL_LIST: self._model_list,
            rpc_methods.PRESET_LIST: self._preset_list,
            rpc_methods.PRESET_CURRENT: self._preset_current,
            rpc_methods.PRESET_SELECT: self._preset_select,
            rpc_methods.OUTPUT_STYLE_LIST: self._output_style_list,
            rpc_methods.OUTPUT_STYLE_SELECT: self._output_style_select,
            rpc_methods.SKILLS_LIST: self._skills_list,
            rpc_methods.SKILL_READ: self._skill_read,
            rpc_methods.SKILLS_IMPORT: self._skills_import,
            rpc_methods.SKILLS_SET_ENABLED: self._skills_set_enabled,
            rpc_methods.SKILLS_DELETE: self._skills_delete,
            rpc_methods.SKILLS_RELOAD: self._skills_reload,
            rpc_methods.PLUGINS_LIST: self._plugins_list,
            rpc_methods.PLUGINS_ADD: self._plugins_add,
            rpc_methods.PLUGINS_SET_ENABLED: self._plugins_set_enabled,
            rpc_methods.PLUGINS_REMOVE: self._plugins_remove,
            rpc_methods.PLUGINS_INSTALL: self._plugins_install,
            rpc_methods.PLUGIN_MARKETPLACES: self._plugin_marketplaces,
            rpc_methods.PLUGIN_MARKETPLACE_ADD: self._plugin_marketplace_add,
            rpc_methods.PLUGIN_MARKETPLACE_REMOVE: self._plugin_marketplace_remove,
            rpc_methods.HOOKS_LIST: self._hooks_list,
            rpc_methods.HOOKS_APPROVE: self._hooks_approve,
            rpc_methods.HOOKS_UPSERT: self._hooks_upsert,
            rpc_methods.HOOKS_REMOVE: self._hooks_remove,
            rpc_methods.TASKS_LIST: self._tasks_list,
            rpc_methods.AGENTS_LIST: self._agents_list,
            rpc_methods.MEMORY_LIST: self._memory_list,
            rpc_methods.MEMORY_READ: self._memory_read,
            rpc_methods.MEMORY_WRITE: self._memory_write,
            rpc_methods.MCP_LIST: self._mcp_list,
            rpc_methods.MCP_UPSERT: self._mcp_upsert,
            rpc_methods.MCP_REMOVE: self._mcp_remove,
            rpc_methods.MCP_PRESETS: self._mcp_presets,
            rpc_methods.MCP_PRESET_ADD: self._mcp_preset_add,
            rpc_methods.MCP_SET_ENABLED: self._mcp_set_enabled,
            rpc_methods.MCP_PROBE: self._mcp_probe,
            rpc_methods.MCP_DESCRIBE: self._mcp_describe,
            rpc_methods.MCP_PROMPT_GET: self._mcp_prompt_get,
            rpc_methods.MCP_RESOURCE_READ: self._mcp_resource_read,
            rpc_methods.MCP_TOOL_CHANGES_ACCEPT: self._mcp_tool_changes_accept,
            rpc_methods.MCP_OAUTH_START: self._mcp_oauth_start,
            rpc_methods.MCP_OAUTH_CANCEL: self._mcp_oauth_cancel,
            rpc_methods.MCP_OAUTH_LOGOUT: self._mcp_oauth_logout,
            rpc_methods.DIAGNOSTICS_READ: self._diagnostics_read,
            rpc_methods.SANDBOX_STATUS: self._sandbox_status,
            rpc_methods.AUTOMATION_LIST: self._automation_list,
            rpc_methods.AUTOMATION_CREATE: self._automation_create,
            rpc_methods.AUTOMATION_UPDATE: self._automation_update,
            rpc_methods.AUTOMATION_REMOVE: self._automation_remove,
            rpc_methods.AUTOMATION_RUN: self._automation_run,
            rpc_methods.AUTOMATION_RUNS: self._automation_runs,
            rpc_methods.THREAD_START: self._thread_start,
            rpc_methods.THREAD_RESUME: self._thread_resume,
            rpc_methods.THREAD_LIST: self._thread_list,
            rpc_methods.THREAD_READ: self._thread_read,
            rpc_methods.THREAD_EXECUTION_READ: self._thread_execution_read,
            rpc_methods.THREAD_CONTEXT_CLEAR: self._thread_context_clear,
            rpc_methods.THREAD_CONTEXT_COMPACT: self._thread_context_compact,
            rpc_methods.THREAD_CONTEXT_TRUNCATE: self._thread_context_truncate,
            rpc_methods.THREAD_MESSAGE_EDIT: self._thread_message_edit,
            rpc_methods.THREAD_CHECKPOINT_RESTORE: self._thread_checkpoint_restore,
            rpc_methods.TURN_LIST: self._turn_list,
            rpc_methods.MODEL_REASONING: self._model_reasoning,
            rpc_methods.THREAD_RENAME: self._thread_rename,
            rpc_methods.THREAD_MODEL: self._thread_model,
            rpc_methods.THREAD_EXECUTION_UPDATE: self._thread_execution_update,
            rpc_methods.THREAD_ADDITIONAL_DIRECTORIES: self._thread_add_directory,
            rpc_methods.THREAD_PERMISSION_UPDATE: self._thread_permission_update,
            rpc_methods.THREAD_ARCHIVE: self._thread_archive,
            rpc_methods.THREAD_DELETE: self._thread_delete,
            rpc_methods.THREAD_FORK: self._thread_fork,
            rpc_methods.THREAD_GOAL_GET: self._thread_goal_get,
            rpc_methods.THREAD_GOAL_SET: self._thread_goal_set,
            rpc_methods.THREAD_GOAL_PAUSE: self._thread_goal_pause,
            rpc_methods.THREAD_GOAL_RESUME: self._thread_goal_resume,
            rpc_methods.THREAD_GOAL_CONTINUE: self._thread_goal_continue,
            rpc_methods.THREAD_GOAL_CLEAR: self._thread_goal_clear,
            rpc_methods.THREAD_GOAL_CHECKS_CONFIRM: self._thread_goal_checks_confirm,
            rpc_methods.THREAD_GOAL_CHECKS_DISMISS: self._thread_goal_checks_dismiss,
            rpc_methods.TURN_START: self._turn_start,
            rpc_methods.TURN_ENQUEUE: self._turn_enqueue,
            rpc_methods.TURN_STEER: self._turn_steer,
            rpc_methods.TURN_READ: self._turn_read,
            rpc_methods.TURN_INPUT_READ: self._turn_input_read,
            rpc_methods.TURN_INTERRUPT: self._turn_interrupt,
            rpc_methods.TURN_RETRY: self._turn_retry,
            rpc_methods.WORKFLOW_START: self._workflow_start,
            rpc_methods.WORKFLOW_READ: self._workflow_read,
            rpc_methods.WORKFLOW_LIST: self._workflow_list,
            rpc_methods.WORKFLOW_RUNS_LIST: self._workflow_runs_list,
            rpc_methods.WORKFLOW_INTERRUPT: self._workflow_interrupt,
            rpc_methods.WORKFLOW_RETRY: self._workflow_retry,
            rpc_methods.WORKFLOW_RESPOND: self._workflow_respond,
            rpc_methods.ARTIFACT_LIST: self._artifact_list,
            rpc_methods.ARTIFACT_READ: self._artifact_read,
            rpc_methods.APPROVAL_RESPOND: self._approval_respond,
            rpc_methods.USERINPUT_RESPOND: self._userinput_respond,
            rpc_methods.PROCESS_LIST: self._process_list,
            rpc_methods.PROCESS_ADJUST_TIMEOUT: self._process_adjust_timeout,
            rpc_methods.PROCESS_BACKGROUND: self._process_background,
            rpc_methods.PROCESS_BACKGROUND_LIST: self._process_background_list,
            rpc_methods.PERMISSION_GRANT: self._permission_grant,
            rpc_methods.EVENT_REPLAY: self._event_replay,
            rpc_methods.FILE_LIST: self._file_list,
            rpc_methods.FILE_READ: self._file_read,
            rpc_methods.FILE_WRITE: self._file_write,
            rpc_methods.GIT_STATUS: self._git_status,
            rpc_methods.GIT_DIFF: self._git_diff,
            rpc_methods.GIT_DISCARD: self._git_discard,
            rpc_methods.GIT_WORKTREE_CREATE: self._git_worktree_create,
            rpc_methods.GIT_WORKTREE_REMOVE: self._git_worktree_remove,
            rpc_methods.TERMINAL_CREATE: self._terminal_create,
            rpc_methods.TERMINAL_LIST: self._terminal_list,
            rpc_methods.TERMINAL_READ: self._terminal_read,
            rpc_methods.TERMINAL_WRITE: self._terminal_write,
            rpc_methods.TERMINAL_RESIZE: self._terminal_resize,
            rpc_methods.TERMINAL_CLOSE: self._terminal_close,
            rpc_methods.TEST_DISCOVER: self._test_discover,
            rpc_methods.TEST_RUN: self._test_run,
            rpc_methods.DICTATION_STATUS: self._dictation_status,
            rpc_methods.DICTATION_TRANSCRIBE: self._dictation_transcribe,
        }

    @property
    def methods(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers))

    @property
    def client_surface(self) -> ClientSurface:
        value = getattr(self.connection, "client_surface", ClientSurface.APP_SERVER)
        return value if isinstance(value, ClientSurface) else ClientSurface(str(value))

    def dispatch(self, request: Request) -> Any:
        handler = self._handlers.get(request.method)
        if handler is None:
            raise MethodNotFound(request.method)
        if request.method != rpc_methods.INITIALIZE and not self.connection.initialized:
            raise NotInitialized()
        return handler(Params(request.params))

    def _initialize(self, params: Params) -> dict[str, Any]:
        params.only("protocolVersion", "clientInfo")
        requested = params.string("protocolVersion")
        if requested != PROTOCOL_VERSION:
            raise ProtocolMismatch(str(requested), PROTOCOL_VERSION)
        client_info = Params(params.object("clientInfo") or {}).only(
            "name",
            "version",
            "surface",
        )
        client_name = client_info.string("name")
        client_version = client_info.string("version")
        surface_value = client_info.string("surface", required=False)
        try:
            client_surface = (
                ClientSurface(str(surface_value))
                if surface_value is not None
                else ClientSurface.APP_SERVER
            )
        except ValueError as exc:
            raise InvalidParams(f"unsupported client surface: {surface_value}") from exc
        self.connection.initialize(str(client_name), client_surface)
        return {
            "protocolVersion": PROTOCOL_VERSION,
            **(
                {"serviceInfo": self.service_info}
                if self.service_info is not None
                else {}
            ),
            "serverInfo": {"name": "deepcode-app-server", "version": SERVER_VERSION},
            "clientInfo": {
                "name": client_name,
                "version": client_version,
                "surface": client_surface.value,
            },
            "capabilities": {
                "methods": list(self.methods),
                "eventReplay": True,
                "liveEvents": True,
                "maxMessageBytes": self.max_message_bytes,
                "requestTimeouts": timeout_capabilities(),
                **(
                    {"requestRetry": retry_capabilities()}
                    if self.service_info is not None
                    else {}
                ),
            },
        }

    def _shutdown(self, params: Params) -> dict[str, bool]:
        params.only()
        self.connection.shutting_down = True
        return {"accepted": True}

    def _project_list(self, params: Params) -> dict[str, Any]:
        params.only("limit", "offset")
        # No reconcile here: it is a repair pass that reads every Session, and
        # a client lists projects on startup. Recovery reconciles once at
        # open; thread reads still reconcile, so this stays eventual-consistent
        # without putting the session scan on the launch path.
        projects = self.application.projects.list(
            limit=params.integer("limit", default=100, minimum=1, maximum=500),
            offset=params.integer("offset", default=0, maximum=1_000_000),
        )
        return {"projects": [project_view(project) for project in projects]}

    def _project_add(self, params: Params) -> dict[str, Any]:
        params.only("path", "displayName", "trustState")
        raw_trust = params.string("trustState", required=False) or TrustState.UNTRUSTED
        try:
            trust = TrustState(raw_trust)
        except ValueError as exc:
            raise InvalidParams("trustState must be untrusted or trusted") from exc
        project = self.application.projects.add(
            str(params.string("path")),
            display_name=params.string("displayName", required=False),
            trust_state=trust,
        )
        return {"project": project_view(project)}

    def _directory_list(self, params: Params) -> dict[str, Any]:
        params.only("path")
        listing = self.application.projects.list_directories(
            params.string("path", required=False, allow_empty=True)
        )
        return directory_listing_view(listing)

    def _project_read(self, params: Params) -> dict[str, Any]:
        params.only("projectId")
        project = self.application.projects.read(str(params.string("projectId")))
        return {"project": project_view(project)}

    def _project_update(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "displayName", "trustState", "settings")
        raw_trust = params.string("trustState", required=False)
        try:
            trust = TrustState(raw_trust) if raw_trust is not None else None
        except ValueError as exc:
            raise InvalidParams("trustState must be untrusted or trusted") from exc
        project = self.application.projects.update(
            str(params.string("projectId")),
            display_name=params.string("displayName", required=False),
            trust_state=trust,
            settings=params.object("settings", required=False),
        )
        return {"project": project_view(project)}

    def _project_remove(self, params: Params) -> dict[str, bool]:
        params.only("projectId")
        return {
            "removed": self.application.projects.remove(str(params.string("projectId")))
        }
