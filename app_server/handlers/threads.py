"""Thread, turn, dictation, and model-reasoning RPC handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app_server.errors import InvalidParams
from core.application.errors import (
    NoActiveTurnError,
    TurnNotSteerableError,
)
from core.application.views import item_view, thread_view, turn_view
from core.domain.execution_permission import ExecutionPermissionMode
from core.domain.execution_profile import (
    MAX_CONTEXT_WINDOW_TOKENS,
    MIN_CONTEXT_WINDOW_TOKENS,
    ExecutionSelection,
)
from core.domain.execution_security import ExecutionAccessPreset
from core.domain.message_provenance import ClientSurface
from core.domain.thread import ThreadMode
from core.skills.models import MAX_SELECTED_SKILLS

if TYPE_CHECKING:
    from app_server.params import Params


class ThreadHandlers:
    def _thread_start(self, params: Params) -> dict[str, Any]:
        params.only(
            "projectId",
            "title",
            "mode",
            "connectionId",
            "model",
            "reasoningEffort",
            "contextWindow",
            "workspacePath",
            "parentThreadId",
            "agentPreset",
            "additionalDirectories",
            "allowedTools",
            "disallowedTools",
            "appendSystemPrompt",
            "outputStyle",
            "autoCompactWindow",
            "maxIterations",
        )
        raw_mode = params.string("mode", required=False) or ThreadMode.CODE
        try:
            mode = ThreadMode(raw_mode)
        except ValueError as exc:
            raise InvalidParams("unsupported thread mode") from exc
        project_id = str(params.string("projectId"))
        connection_id = params.string("connectionId", required=False)
        model = params.string("model", required=False)
        reasoning_effort = params.string("reasoningEffort", required=False)
        context_window = params.optional_integer(
            "contextWindow",
            minimum=MIN_CONTEXT_WINDOW_TOKENS,
            maximum=MAX_CONTEXT_WINDOW_TOKENS,
        )
        workspace_path = params.string("workspacePath", required=False)
        auto_compact_window = (
            params.values.get("autoCompactWindow")
            if "autoCompactWindow" in params.values
            else None
        )
        if auto_compact_window is not None and (
            isinstance(auto_compact_window, bool)
            or not isinstance(auto_compact_window, (int, str))
        ):
            raise InvalidParams("autoCompactWindow must be a token count or 'auto'")
        max_iterations = params.optional_integer(
            "maxIterations",
            minimum=1,
            maximum=100_000,
        )
        if context_window is not None:
            # Validate an explicit cap against the model's published window
            # before the thread is persisted, the same way
            # thread/execution/update does; otherwise the first Turn would be
            # the one to reject it.
            project = self.application.projects.read(project_id)
            self.application.llm.resolve(
                workspace_path or project.canonical_path,
                ExecutionSelection(
                    connection_id=connection_id,
                    model_id=model,
                    reasoning_effort=reasoning_effort,
                    context_window=context_window,
                ),
            )
        thread = self.application.threads.start(
            project_id,
            title=str(params.string("title")),
            mode=mode,
            session_kind="tui"
            if self.client_surface is ClientSurface.CLI
            else "headless"
            if self.client_surface is ClientSurface.HEADLESS
            else "desktop",
            inherit_default_preset=self.client_surface is not ClientSurface.HEADLESS,
            connection_id=connection_id,
            model=model,
            reasoning_effort=reasoning_effort,
            context_window=context_window,
            workspace_path=workspace_path,
            parent_thread_id=params.string("parentThreadId", required=False),
            agent_preset=params.string("agentPreset", required=False),
            additional_directories=params.string_array(
                "additionalDirectories", maximum=50
            ),
            allowed_tools=params.string_array("allowedTools", maximum=500)
            if "allowedTools" in params.values
            else None,
            disallowed_tools=params.string_array("disallowedTools", maximum=500)
            if "disallowedTools" in params.values
            else None,
            append_system_prompt=params.string(
                "appendSystemPrompt", required=False, allow_empty=True
            ),
            output_style=params.string("outputStyle", required=False),
            auto_compact_window=auto_compact_window,
            max_iterations=max_iterations,
        )
        return {"thread": thread_view(thread)}

    def _thread_list(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "cwd", "includeArchived", "limit", "offset")
        threads = self.application.threads.list(
            params.string("projectId", required=False),
            cwd=params.string("cwd", required=False),
            include_archived=params.boolean("includeArchived"),
            limit=params.integer("limit", default=100, minimum=1, maximum=500),
            offset=params.integer("offset", default=0, maximum=1_000_000),
        )
        return {"threads": [thread_view(thread) for thread in threads]}

    def _thread_resume(self, params: Params) -> dict[str, Any]:
        params.only("sessionId", "workspacePath")
        thread = self.application.threads.resume(
            str(params.string("sessionId")),
            workspace_path=params.string("workspacePath", required=False),
        )
        return {"thread": thread_view(thread)}

    def _thread_execution_read(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        thread = self.application.threads.read(str(params.string("threadId")))
        profile = self.application.llm.resolve(
            thread.workspace_path,
            ExecutionSelection(
                connection_id=thread.connection_id,
                model_id=thread.model,
                reasoning_effort=thread.reasoning_effort,
                context_window=thread.context_window,
            ),
        )
        security = self.application.turns.execution_security_policy.resolve(thread)
        return {
            "executionProfile": profile.to_dict(),
            "securityProfile": security.to_dict(),
        }

    def _thread_context_clear(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        self.application.turns.clear_live_context(str(params.string("threadId")))
        return {}

    def _thread_context_compact(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "instructions")
        # ``/compact <focus>``: optional extra guidance for the summarizer.
        # Bounded so a pasted document cannot turn the summary request into
        # a second conversation; the kernel prompt states it is guidance.
        raw = params.string("instructions", required=False)
        instructions = (raw or "").strip()[:4000] or None
        return self.application.turns.run_compaction(
            str(params.string("threadId")), instructions
        )

    def _thread_context_truncate(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "beforeMessageId")
        return self.application.turns.truncate_context(
            str(params.string("threadId")),
            str(params.string("beforeMessageId")),
        )

    def _thread_message_edit(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "itemId", "text")
        text = params.string("text", allow_empty=True)
        return self.application.turns.edit_message(
            str(params.string("threadId")),
            str(params.string("itemId")),
            "" if text is None else text,
        )

    def _thread_checkpoint_restore(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "snapshotId")
        self.application.turns.restore_checkpoint(
            str(params.string("threadId")),
            str(params.string("snapshotId")),
        )
        return {"ok": True}

    def _turn_list(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "limit", "offset", "state")
        thread_id = str(params.string("threadId"))
        self.application.threads.read(thread_id)
        limit = params.integer("limit", default=100, minimum=1, maximum=500)
        offset = params.integer("offset", default=0, maximum=1_000_000)
        state = params.string("state", required=False) or "all"
        if state not in {"all", "active", "executing"}:
            raise InvalidParams("state must be all, active, or executing")
        turns = self.application.turns.list_for_thread(
            thread_id, limit=limit + 1, offset=offset, state=state
        )
        return {
            "turns": [turn_view(turn) for turn in turns[:limit]],
            "hasMore": len(turns) > limit,
        }

    def _dictation_status(self, params: Params) -> dict[str, Any]:
        params.only("projectId")
        return self.application.dictation.status(
            project_id=params.string("projectId", required=False)
        )

    def _dictation_transcribe(self, params: Params) -> dict[str, Any]:
        params.only("audio", "mimeType", "language", "projectId")
        language = (
            params.nullable_string("language") if "language" in params.values else None
        )
        return self.application.dictation.transcribe(
            audio=str(params.string("audio")),
            mime_type=str(params.string("mimeType")),
            language=language,
            project_id=params.string("projectId", required=False),
        )

    def _model_reasoning(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "connectionId", "model")
        capabilities = self.application.llm.model_reasoning(
            str(params.string("connectionId")),
            str(params.string("model")),
            project_id=params.string("projectId", required=False),
        )
        return {
            "reasoning": capabilities.to_dict() if capabilities is not None else None
        }

    def _thread_read(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        thread = self.application.threads.read(str(params.string("threadId")))
        return {"thread": thread_view(thread)}

    def _thread_rename(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "title")
        thread = self.application.threads.rename(
            str(params.string("threadId")), str(params.string("title"))
        )
        return {"thread": thread_view(thread)}

    def _thread_model(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "connectionId", "model")
        thread_id = str(params.string("threadId"))
        current = self.application.threads.read(thread_id)
        if "connectionId" in params.values:
            connection_id = params.nullable_string("connectionId")
            model = params.nullable_string("model")
            self.application.llm.resolve(
                current.workspace_path,
                ExecutionSelection(
                    connection_id=connection_id,
                    model_id=model,
                    reasoning_effort=current.reasoning_effort,
                    context_window=current.context_window,
                ),
            )
            thread = self.application.threads.set_execution_selection(
                thread_id,
                connection_id=connection_id,
                model=model,
                reasoning_effort=current.reasoning_effort,
            )
        else:
            model = params.nullable_string("model")
            self.application.llm.resolve(
                current.workspace_path,
                ExecutionSelection(
                    connection_id=current.connection_id,
                    model_id=model,
                    reasoning_effort=current.reasoning_effort,
                    context_window=current.context_window,
                ),
            )
            thread = self.application.threads.set_model(
                thread_id,
                model,
            )
        return {"thread": thread_view(thread)}

    def _thread_add_directory(self, params: Params) -> dict[str, Any]:
        """``/add-dir``: widen the Session's writable roots mid-session."""

        params.only("threadId", "directory")
        thread_id = str(params.string("threadId"))
        directory = str(params.string("directory"))
        directories = self.application.threads.add_additional_directories(
            thread_id, (directory,)
        )
        thread = self.application.threads.read(thread_id)
        return {
            "thread": thread_view(thread),
            "additionalDirectories": list(directories),
        }

    def _thread_execution_update(self, params: Params) -> dict[str, Any]:
        """Atomically validate and update the future-Turn execution choice."""

        params.only(
            "threadId",
            "connectionId",
            "model",
            "reasoningEffort",
            "contextWindow",
        )
        thread_id = str(params.string("threadId"))
        current = self.application.threads.read(thread_id)
        connection_id = params.nullable_string("connectionId")
        model = params.nullable_string("model")
        reasoning_effort = params.nullable_string("reasoningEffort")
        context_window = (
            params.nullable_integer(
                "contextWindow",
                minimum=MIN_CONTEXT_WINDOW_TOKENS,
                maximum=MAX_CONTEXT_WINDOW_TOKENS,
            )
            if "contextWindow" in params.values
            else current.context_window
        )
        self.application.llm.resolve(
            current.workspace_path,
            ExecutionSelection(
                connection_id=connection_id,
                model_id=model,
                reasoning_effort=reasoning_effort,
                context_window=context_window,
            ),
        )
        thread = self.application.threads.set_execution_selection(
            thread_id,
            connection_id=connection_id,
            model=model,
            reasoning_effort=reasoning_effort,
            context_window=context_window,
        )
        return {"thread": thread_view(thread)}

    def _thread_permission_update(self, params: Params) -> dict[str, Any]:
        """Set or clear the current Session's product-level access override."""

        params.only("threadId", "accessPreset", "riskAcknowledged")
        raw_preset = params.nullable_string("accessPreset")
        try:
            access_preset = (
                ExecutionAccessPreset(raw_preset) if raw_preset is not None else None
            )
        except ValueError as exc:
            raise InvalidParams(
                "accessPreset must be ask, read_only, full_access, or null"
            ) from exc
        risk_acknowledged = params.boolean("riskAcknowledged")
        if access_preset is ExecutionAccessPreset.FULL_ACCESS and not risk_acknowledged:
            raise InvalidParams(
                "riskAcknowledged must be true when selecting full_access"
            )
        thread = self.application.threads.set_access_preset(
            str(params.string("threadId")),
            access_preset,
        )
        return {"thread": thread_view(thread)}

    def _thread_archive(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        thread = self.application.threads.archive(str(params.string("threadId")))
        return {"thread": thread_view(thread)}

    def _thread_delete(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        result = self.application.deletions.delete(str(params.string("threadId")))
        return {
            "threadId": result.thread_id,
            "cleanupPending": result.cleanup_pending,
        }

    def _thread_fork(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "title")
        thread = self.application.threads.fork(
            str(params.string("threadId")),
            title=params.string("title", required=False),
        )
        return {"thread": thread_view(thread)}

    def _permission_mode_param(self, params: Params) -> ExecutionPermissionMode | None:
        raw = params.string("permissionMode", required=False)
        if raw is None:
            return None
        try:
            return ExecutionPermissionMode(str(raw))
        except ValueError as exc:
            raise InvalidParams(
                "permissionMode must be default, plan, full_auto, "
                "accept_edits, auto, or bypass"
            ) from exc

    def _turn_start(self, params: Params) -> dict[str, Any]:
        params.only(
            "threadId",
            "prompt",
            "images",
            "skills",
            "connectionId",
            "model",
            "reasoningEffort",
            "permissionMode",
            "messageId",
        )
        snapshot = self.application.turns.start(
            str(params.string("threadId")),
            prompt=str(params.string("prompt", allow_empty=True)),
            images=params.string_array("images", maximum=8),
            message_id=str(params.string("messageId", allow_empty=True)),
            skill_ids=params.string_array(
                "skills",
                maximum=MAX_SELECTED_SKILLS,
            ),
            connection_id=params.string("connectionId", required=False),
            model=params.string("model", required=False),
            reasoning_effort=params.string("reasoningEffort", required=False),
            execution_permission_mode=self._permission_mode_param(params),
            client_surface=self.client_surface,
        )
        return self._turn_snapshot(snapshot)

    def _turn_enqueue(self, params: Params) -> dict[str, Any]:
        params.only(
            "threadId",
            "prompt",
            "images",
            "skills",
            "connectionId",
            "model",
            "reasoningEffort",
            "permissionMode",
            "messageId",
        )
        snapshot = self.application.turns.enqueue(
            str(params.string("threadId")),
            prompt=str(params.string("prompt", allow_empty=True)),
            images=params.string_array("images", maximum=8),
            message_id=str(params.string("messageId", allow_empty=True)),
            skill_ids=params.string_array(
                "skills",
                maximum=MAX_SELECTED_SKILLS,
            ),
            connection_id=params.string("connectionId", required=False),
            model=params.string("model", required=False),
            reasoning_effort=params.string("reasoningEffort", required=False),
            execution_permission_mode=self._permission_mode_param(params),
            client_surface=self.client_surface,
        )
        return self._turn_snapshot(snapshot)

    def _turn_steer(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "expectedTurnId", "prompt", "messageId")
        thread_id = str(params.string("threadId"))
        expected_turn_id = str(params.string("expectedTurnId"))
        try:
            receipt = self.application.turns.steer(
                thread_id,
                expected_turn_id=expected_turn_id,
                prompt=str(params.string("prompt", allow_empty=True)),
                message_id=str(params.string("messageId", allow_empty=True)),
                client_surface=self.client_surface,
            )
        except TurnNotSteerableError as exc:
            if (
                not exc.crossed_final_input_boundary
                or self.application.turns.wait_until_terminal(expected_turn_id) is None
            ):
                raise
            raise NoActiveTurnError(
                f"thread has no active Turn: {thread_id}",
                details={"threadId": thread_id, "actualTurnId": None},
            ) from exc
        return {
            "messageId": receipt.message_id,
            "delivery": receipt.delivery,
            "deliveryState": "accepted",
            "duplicate": receipt.duplicate,
            "turn": turn_view(receipt.turn),
        }

    def _turn_input_read(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "messageId")
        item = self.application.turns.read_input(
            str(params.string("threadId")),
            str(params.string("messageId")),
        )
        return {"item": item_view(item) if item is not None else None}

    def _turn_read(self, params: Params) -> dict[str, Any]:
        params.only("turnId")
        return self._turn_snapshot(
            self.application.turns.read(str(params.string("turnId")))
        )

    def _turn_interrupt(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "turnId")
        accepted, turn = self.application.turns.interrupt(
            str(params.string("threadId")),
            str(params.string("turnId")),
        )
        return {"accepted": accepted, "turn": turn_view(turn)}

    def _turn_retry(self, params: Params) -> dict[str, Any]:
        params.only("turnId", "useCurrentSelection")
        return self._turn_snapshot(
            self.application.turns.retry(
                str(params.string("turnId")),
                use_current_selection=params.boolean("useCurrentSelection"),
            )
        )
