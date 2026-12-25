"""Skills, plugins, hooks, and MCP RPC handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app_server.errors import InvalidParams
from core.application.views import (
    hook_discovery_view,
    marketplace_discovery_view,
    mcp_describe_view,
    mcp_inventory_view,
    mcp_oauth_flow_view,
    mcp_preset_inventory_view,
    mcp_probe_view,
    mcp_prompt_view,
    mcp_resource_view,
    plugin_diagnostic_view,
    plugin_info_view,
    skill_detail_view,
    skill_info_view,
)
from core.skills.models import SkillScope

if TYPE_CHECKING:
    from app_server.params import Params


class ExtensionHandlers:
    def _skills_list(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "refresh")
        discovery = self.application.skills.list(
            str(params.string("projectId")),
            force=params.boolean("refresh", default=False),
        )
        return {
            "skills": [skill_info_view(skill) for skill in discovery.skills],
            "warnings": list(discovery.warnings),
            "catalogRevision": discovery.catalog_revision,
            "authoringSkillId": discovery.authoring_skill_id,
        }

    def _skill_read(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "skillId", "name")
        identifier = params.string("skillId", required=False) or params.string(
            "name",
            required=False,
        )
        if identifier is None:
            raise InvalidParams("skillId is required")
        detail = self.application.skills.read(
            str(params.string("projectId")),
            identifier,
        )
        return {"skill": skill_detail_view(detail)}

    def _skills_import(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "path", "scope")
        detail = self.application.skills.import_directory(
            str(params.string("projectId")),
            str(params.string("path")),
            scope=self._skill_scope(params),
        )
        return {"skill": skill_detail_view(detail)}

    def _skills_set_enabled(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "skillId", "enabled", "scope")
        discovery = self.application.skills.set_enabled(
            str(params.string("projectId")),
            str(params.string("skillId")),
            enabled=params.required_boolean("enabled"),
            scope=self._skill_scope(params),
        )
        return {
            "skills": [skill_info_view(skill) for skill in discovery.skills],
            "warnings": list(discovery.warnings),
            "catalogRevision": discovery.catalog_revision,
            "authoringSkillId": discovery.authoring_skill_id,
        }

    def _skills_delete(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "skillId")
        return {
            "removed": self.application.skills.delete(
                str(params.string("projectId")),
                str(params.string("skillId")),
            )
        }

    def _skills_reload(self, params: Params) -> dict[str, Any]:
        params.only("projectId")
        discovery = self.application.skills.list(
            str(params.string("projectId")),
            force=True,
        )
        return {
            "skills": [skill_info_view(skill) for skill in discovery.skills],
            "warnings": list(discovery.warnings),
            "catalogRevision": discovery.catalog_revision,
            "authoringSkillId": discovery.authoring_skill_id,
        }

    def _plugins_list(self, params: Params) -> dict[str, Any]:
        params.only()
        return self._plugin_discovery_view(self.application.plugins.list())

    def _plugins_add(self, params: Params) -> dict[str, Any]:
        params.only("path")
        discovery = self.application.plugins.add(str(params.string("path")))
        return self._plugin_discovery_view(discovery)

    def _plugins_set_enabled(self, params: Params) -> dict[str, Any]:
        params.only("pluginId", "enabled")
        discovery = self.application.plugins.set_enabled(
            str(params.string("pluginId")),
            enabled=params.required_boolean("enabled"),
        )
        return self._plugin_discovery_view(discovery)

    def _plugins_remove(self, params: Params) -> dict[str, Any]:
        params.only("pluginId")
        removed = self.application.plugins.remove(str(params.string("pluginId")))
        return {"removed": True, "plugin": plugin_info_view(removed)}

    def _plugins_install(self, params: Params) -> dict[str, Any]:
        params.only("plugin", "marketplace")
        discovery = self.application.plugins.install(
            str(params.string("plugin")),
            marketplace=params.string("marketplace", required=False),
        )
        return self._plugin_discovery_view(discovery)

    def _plugin_marketplaces(self, params: Params) -> dict[str, Any]:
        params.only()
        return marketplace_discovery_view(self.application.plugins.marketplaces())

    def _plugin_marketplace_add(self, params: Params) -> dict[str, Any]:
        params.only("source")
        discovery = self.application.plugins.add_marketplace(
            str(params.string("source"))
        )
        return marketplace_discovery_view(discovery)

    def _plugin_marketplace_remove(self, params: Params) -> dict[str, Any]:
        params.only("marketplace")
        discovery = self.application.plugins.remove_marketplace(
            str(params.string("marketplace"))
        )
        return marketplace_discovery_view(discovery)

    @staticmethod
    def _plugin_discovery_view(discovery) -> dict[str, Any]:
        return {
            "plugins": [plugin_info_view(plugin) for plugin in discovery.plugins],
            "diagnostics": [
                plugin_diagnostic_view(item) for item in discovery.diagnostics
            ],
            "revision": discovery.revision,
        }

    @staticmethod
    def _skill_scope(params: Params) -> SkillScope:
        try:
            return SkillScope(str(params.string("scope")))
        except ValueError as exc:
            raise InvalidParams("scope must be user or project") from exc

    def _hook_target(self, params: Params) -> tuple[str, str | None]:
        """Resolve a project and, for a Thread, its workspace path."""
        thread_id = params.string("threadId", required=False)
        if thread_id:
            thread = self.application.threads.read(str(thread_id))
            return thread.project_id, thread.workspace_path
        project_id = params.string("projectId", required=False)
        if project_id:
            return str(project_id), None
        raise InvalidParams("projectId or threadId is required")

    def _hook_project_id(self, params: Params) -> str:
        """Resolve a project from either its id or a thread id."""
        return self._hook_target(params)[0]

    def _hooks_list(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "threadId")
        project_id, workspace = self._hook_target(params)
        discovery = self.application.extensions.hooks(project_id, workspace=workspace)
        return hook_discovery_view(discovery)

    def _hooks_approve(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "threadId", "digest")
        project_id, workspace = self._hook_target(params)
        discovery = self.application.extensions.approve_hooks(
            project_id,
            str(params.string("digest")),
            workspace=workspace,
        )
        return hook_discovery_view(discovery)

    def _hooks_upsert(self, params: Params) -> dict[str, Any]:
        params.only(
            "projectId",
            "threadId",
            "scope",
            "event",
            "matcher",
            "handler",
            "index",
            "sourcePath",
            "handlerIndex",
        )
        project_id, workspace = self._hook_target(params)
        source_path = params.string("sourcePath", required=False)
        discovery = self.application.extensions.upsert_hook(
            project_id,
            event=str(params.string("event")),
            matcher=params.string("matcher", required=False),
            handler=dict(params.object("handler") or {}),
            scope=str(params.string("scope", required=False) or "user"),
            index=params.optional_integer("index", maximum=10_000),
            source_path=str(source_path) if source_path is not None else None,
            handler_index=params.optional_integer(
                "handlerIndex", minimum=0, maximum=10_000
            ),
            workspace=workspace,
        )
        return hook_discovery_view(discovery)

    def _hooks_remove(self, params: Params) -> dict[str, Any]:
        params.only(
            "projectId",
            "threadId",
            "scope",
            "event",
            "index",
            "sourcePath",
            "handlerIndex",
        )
        project_id, workspace = self._hook_target(params)
        source_path = params.string("sourcePath", required=False)
        discovery = self.application.extensions.remove_hook(
            project_id,
            event=str(params.string("event")),
            index=params.integer("index", default=0, maximum=10_000),
            scope=str(params.string("scope", required=False) or "user"),
            source_path=str(source_path) if source_path is not None else None,
            handler_index=params.optional_integer(
                "handlerIndex", minimum=0, maximum=10_000
            ),
            workspace=workspace,
        )
        return hook_discovery_view(discovery)

    def _mcp_list(self, params: Params) -> dict[str, Any]:
        params.only("projectId")
        project_id = params.string("projectId", required=False)
        return mcp_inventory_view(self.application.mcp.list(project_id))

    def _mcp_upsert(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "scope", "name", "server")
        inventory = self.application.mcp.upsert(
            project_id=params.string("projectId", required=False),
            scope=str(params.string("scope")),
            name=str(params.string("name")),
            patch=dict(params.object("server") or {}),
        )
        return mcp_inventory_view(inventory)

    def _mcp_remove(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "scope", "name")
        inventory = self.application.mcp.remove(
            project_id=params.string("projectId", required=False),
            scope=str(params.string("scope")),
            name=str(params.string("name")),
        )
        return mcp_inventory_view(inventory)

    def _mcp_presets(self, params: Params) -> dict[str, Any]:
        params.only("projectId")
        return mcp_preset_inventory_view(
            self.application.mcp.list_presets(
                params.string("projectId", required=False)
            )
        )

    def _mcp_preset_add(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "presetId", "enabled")
        inventory = self.application.mcp.add_preset(
            str(params.string("presetId")),
            project_id=params.string("projectId", required=False),
            enabled=params.boolean("enabled", default=False),
        )
        return mcp_inventory_view(inventory)

    def _mcp_set_enabled(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "name", "enabled")
        inventory = self.application.mcp.set_enabled(
            str(params.string("name")),
            project_id=params.string("projectId", required=False),
            enabled=params.required_boolean("enabled"),
        )
        return mcp_inventory_view(inventory)

    def _mcp_probe(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "name")
        return mcp_probe_view(
            self.application.mcp.probe(
                str(params.string("name")),
                project_id=params.string("projectId", required=False),
            )
        )

    def _mcp_tool_changes_accept(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "name", "token")
        inventory = self.application.mcp.accept_tool_changes(
            str(params.string("name")),
            str(params.string("token")),
            project_id=params.string("projectId", required=False),
        )
        return mcp_inventory_view(inventory)

    def _mcp_describe(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "name")
        return mcp_describe_view(
            self.application.mcp.describe(
                str(params.string("name")),
                project_id=params.string("projectId", required=False),
            )
        )

    def _mcp_prompt_get(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "name", "prompt", "arguments")
        raw = params.object("arguments", required=False) or {}
        arguments: dict[str, str] = {}
        for key, value in raw.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise InvalidParams("arguments must map strings to strings")
            arguments[key] = value
        return mcp_prompt_view(
            self.application.mcp.prompt_get(
                str(params.string("name")),
                str(params.string("prompt")),
                arguments=arguments or None,
                project_id=params.string("projectId", required=False),
            )
        )

    def _mcp_resource_read(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "name", "uri")
        return mcp_resource_view(
            self.application.mcp.resource_read(
                str(params.string("name")),
                str(params.string("uri")),
                project_id=params.string("projectId", required=False),
            )
        )

    def _mcp_oauth_start(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "name", "openBrowser", "resetCredentials")
        return mcp_oauth_flow_view(
            self.application.mcp.oauth_start(
                str(params.string("name")),
                project_id=params.string("projectId", required=False),
                open_browser=params.boolean("openBrowser", default=True),
                reset_credentials=params.boolean("resetCredentials", default=False),
            )
        )

    def _mcp_oauth_cancel(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "name")
        return {
            "cancelled": self.application.mcp.oauth_cancel(
                str(params.string("name")),
                project_id=params.string("projectId", required=False),
            )
        }

    def _mcp_oauth_logout(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "name")
        return {
            "removed": self.application.mcp.oauth_logout(
                str(params.string("name")),
                project_id=params.string("projectId", required=False),
            )
        }
