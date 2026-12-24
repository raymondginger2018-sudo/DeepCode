"""Settings, provider, model, preset, and output-style RPC handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app_server.errors import InvalidParams
from core.agent_presets import (
    METADATA_KEY as PRESET_METADATA_KEY,
    list_agent_presets,
)
from core.application.errors import ThreadNotFoundError
from core.application.views import agent_preset_view, thread_view
from core.harness.output_styles import write_output_style_setting

if TYPE_CHECKING:
    from app_server.params import Params


class SettingsHandlers:
    def _settings_read(self, params: Params) -> dict[str, Any]:
        params.only("projectId")
        return {
            "settings": self.application.settings.read(
                params.string("projectId", required=False)
            )
        }

    def _settings_update(self, params: Params) -> dict[str, Any]:
        params.only(
            "patch", "scope", "projectId", "riskAcknowledged", "expectedRevision"
        )
        patch = dict(params.object("patch") or {})
        security = patch.get("security")
        if (
            isinstance(security, dict)
            and security.get("accessPreset") == "full_access"
            and not params.boolean("riskAcknowledged")
        ):
            raise InvalidParams(
                "riskAcknowledged must be true when selecting full_access"
            )
        settings = self.application.settings.update(
            patch,
            scope=params.string("scope", required=False) or "user",
            project_id=params.string("projectId", required=False),
            expected_revision=params.string("expectedRevision", required=False),
        )
        return {"settings": settings}

    def _provider_list(self, params: Params) -> dict[str, Any]:
        params.only("projectId")
        return self.application.llm.list_connections(
            params.string("projectId", required=False)
        )

    def _provider_upsert(self, params: Params) -> dict[str, Any]:
        params.only("connection", "expectedRevision")
        return self.application.llm.upsert(
            dict(params.object("connection") or {}),
            expected_revision=params.string("expectedRevision", required=False),
        )

    def _provider_remove(self, params: Params) -> dict[str, Any]:
        params.only("connectionId", "expectedRevision")
        return self.application.llm.remove(
            str(params.string("connectionId")),
            expected_revision=params.string("expectedRevision", required=False),
        )

    def _provider_login_start(self, params: Params) -> dict:
        params.only("connectionId", "openBrowser")
        return self.application.llm.login_start(
            str(params.string("connectionId")),
            open_browser=params.boolean("openBrowser", default=False),
        )

    def _provider_login_poll(self, params: Params) -> dict:
        params.only("flowId")
        return self.application.llm.login_poll(str(params.string("flowId")))

    def _provider_login_cancel(self, params: Params) -> dict:
        params.only("flowId")
        return self.application.llm.login_cancel(str(params.string("flowId")))

    def _provider_logout(self, params: Params) -> dict:
        params.only("connectionId")
        return self.application.llm.logout(str(params.string("connectionId")))

    def _provider_test(self, params: Params) -> dict[str, Any]:
        params.only("connectionId", "projectId", "model", "connection", "mode")
        return self.application.llm.test(
            str(params.string("connectionId")),
            project_id=params.string("projectId", required=False),
            model_id=params.string("model", required=False),
            draft=params.object("connection", required=False),
            mode=params.string("mode", required=False) or "quick",
        )

    def _provider_discover(self, params: Params) -> dict[str, Any]:
        params.only(
            "connectionId", "template", "apiBase", "apiKey", "projectId", "connection"
        )
        return self.application.llm.discover_models(
            connection_id=params.string("connectionId", required=False),
            template=params.string("template", required=False),
            api_base=params.string("apiBase", required=False),
            api_key=params.string("apiKey", required=False),
            project_id=params.string("projectId", required=False),
            draft=params.object("connection", required=False),
        )

    def _model_list(self, params: Params) -> dict[str, Any]:
        params.only("connectionId", "projectId", "refresh")
        return self.application.llm.list_models(
            str(params.string("connectionId")),
            project_id=params.string("projectId", required=False),
            refresh=params.boolean("refresh"),
        )

    def _preset_list(self, params: Params) -> dict[str, Any]:
        """The trust-ranked agent-preset roster for one project's workspace.

        Broken entries ride along with their reason (the dsh roster rule) —
        a picker excludes them, a management surface shows why they failed.
        """
        params.only("projectId")
        project = self.application.projects.read(str(params.string("projectId")))
        return {
            "presets": [
                agent_preset_view(preset)
                for preset in list_agent_presets(project.canonical_path)
            ]
        }

    def _preset_current(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        thread_id = str(params.string("threadId"))
        session = self.application.session_store.get_session(thread_id)
        if session is None:
            raise ThreadNotFoundError(f"thread not found: {thread_id}")
        stored = session.metadata.get(PRESET_METADATA_KEY)
        return {"agentPreset": stored.get("id") if isinstance(stored, dict) else None}

    def _preset_select(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "agentPreset")
        thread = self.application.threads.set_agent_preset(
            str(params.string("threadId")),
            params.nullable_string("agentPreset"),
        )
        session = self.application.session_store.get_session(thread.id)
        stored = (
            session.metadata.get(PRESET_METADATA_KEY) if session is not None else None
        )
        return {"agentPreset": stored.get("id") if isinstance(stored, dict) else None}

    def _output_style_list(self, params: Params) -> dict[str, Any]:
        """Claude ``/output-style`` roster for one project, plus selection.

        ``selected`` is the settings-file default; ``current`` is what the
        given Session actually runs with (they differ after a mid-session
        switch that has not been persisted yet).
        """
        params.only("projectId", "threadId")
        result = self.application.threads.list_output_styles(
            str(params.string("projectId"))
        )
        current = result["selected"]
        thread_id = params.string("threadId", required=False)
        if thread_id is not None:
            session = self.application.session_store.get_session(str(thread_id))
            stored = (
                session.metadata.get(PRESET_METADATA_KEY)
                if session is not None
                else None
            )
            if isinstance(stored, dict):
                current = stored.get("outputStyle") or "default"
        return {
            "styles": [
                {
                    "name": style.name,
                    "description": style.description,
                    "keepCodingInstructions": style.keep_coding_instructions,
                    "source": style.source,
                }
                for style in result["styles"]
            ],
            "selected": result["selected"],
            "current": current,
        }

    def _output_style_select(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "style")
        style = params.string("style")
        # Validate first: an unknown style must fail before it is persisted,
        # otherwise a typo would poison the shared Claude settings file.
        thread = self.application.threads.set_output_style(
            str(params.string("threadId")), style
        )
        try:
            write_output_style_setting(style)
        except OSError as exc:
            raise InvalidParams(f"cannot persist output style: {exc}") from exc
        return {"thread": thread_view(thread), "style": style}
