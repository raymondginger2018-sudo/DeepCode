"""Diagnostics, sandbox, and automation RPC handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app_server.errors import InvalidParams
from core.application.views import (
    automation_run_view,
    automation_view,
    thread_view,
    turn_view,
)
from core.domain.automation import (
    AutomationActivationStatus,
    AutomationScheduleKind,
)
from core.harness.sandbox import sandbox_status

if TYPE_CHECKING:
    from app_server.params import Params


class AutomationHandlers:
    def _diagnostics_read(self, params: Params) -> dict[str, Any]:
        params.only("projectId")
        return {
            "diagnostics": self.application.diagnostics.read(
                params.string("projectId", required=False)
            )
        }

    def _sandbox_status(self, params: Params) -> dict[str, Any]:
        """Whether the command sandbox is actually enforcing right now.

        The execution profile's ``command_sandbox`` flag is the configured
        intent; ``sandbox_status`` folds in the environment overrides and the
        live backend probe, so a status line can tell "off on purpose" from
        "requested but degraded".
        """

        params.only("projectId")
        project_id = params.string("projectId", required=False)
        try:
            profile = self.application.settings.default_security_profile(project_id)
            configured: bool | None = profile.command_sandbox
        except Exception:  # noqa: BLE001 - a status probe must never fail its caller
            configured = None
        return {"sandbox": sandbox_status(configured)}

    def _automation_list(self, params: Params) -> dict[str, Any]:
        params.only("projectId", "limit", "offset")
        inventory = self.application.automations.list(
            params.string("projectId", required=False),
            limit=params.integer("limit", default=100, minimum=1, maximum=500),
            offset=params.integer("offset", default=0, minimum=0, maximum=None),
        )
        return {
            "automations": [
                automation_view(automation) for automation in inventory.automations
            ],
            "latestRuns": [automation_run_view(run) for run in inventory.latest_runs],
            "schedulerActive": inventory.scheduler_active,
            "executionMode": "requires_live_runtime",
            "hasMore": inventory.has_more,
            "nextOffset": inventory.next_offset,
        }

    def _automation_create(self, params: Params) -> dict[str, Any]:
        params.only(
            "projectId",
            "name",
            "prompt",
            "scheduleKind",
            "intervalSeconds",
            "enabled",
        )
        try:
            schedule_kind = AutomationScheduleKind(str(params.string("scheduleKind")))
        except ValueError as exc:
            raise InvalidParams("scheduleKind must be manual or interval") from exc
        created = self.application.automations.create(
            project_id=str(params.string("projectId")),
            name=str(params.string("name")),
            prompt=str(params.string("prompt")),
            schedule_kind=schedule_kind,
            interval_seconds=params.optional_integer(
                "intervalSeconds",
                minimum=60,
                maximum=31_622_400,
            ),
            enabled=params.boolean("enabled", default=True),
        )
        return {
            "automation": automation_view(created.automation),
            "thread": thread_view(created.thread),
        }

    def _automation_update(self, params: Params) -> dict[str, Any]:
        params.only(
            "automationId",
            "name",
            "prompt",
            "status",
            "scheduleKind",
            "intervalSeconds",
        )
        if not any(
            params.values.get(field) is not None
            for field in (
                "name",
                "prompt",
                "status",
                "scheduleKind",
                "intervalSeconds",
            )
        ):
            raise InvalidParams("automation/update requires at least one changed field")
        raw_status = params.string("status", required=False)
        raw_schedule = params.string("scheduleKind", required=False)
        try:
            status = (
                AutomationActivationStatus(raw_status)
                if raw_status is not None
                else None
            )
        except ValueError as exc:
            raise InvalidParams("status must be enabled or paused") from exc
        try:
            schedule_kind = (
                AutomationScheduleKind(raw_schedule)
                if raw_schedule is not None
                else None
            )
        except ValueError as exc:
            raise InvalidParams("scheduleKind must be manual or interval") from exc
        automation = self.application.automations.update(
            str(params.string("automationId")),
            name=params.string("name", required=False),
            prompt=params.string("prompt", required=False),
            status=status,
            schedule_kind=schedule_kind,
            interval_seconds=params.optional_integer(
                "intervalSeconds",
                minimum=60,
                maximum=31_622_400,
            ),
        )
        return {"automation": automation_view(automation)}

    def _automation_remove(self, params: Params) -> dict[str, bool]:
        params.only("automationId")
        return {
            "removed": self.application.automations.remove(
                str(params.string("automationId"))
            )
        }

    def _automation_run(self, params: Params) -> dict[str, Any]:
        params.only("automationId", "requestId")
        request_id = params.string("requestId", required=False)
        if request_id is not None and len(request_id) > 255:
            raise InvalidParams("requestId must be at most 255 characters")
        execution = self.application.automations.run_now(
            str(params.string("automationId")),
            request_id=request_id,
        )
        return {
            "run": automation_run_view(execution.run),
            "turn": (turn_view(execution.turn) if execution.turn is not None else None),
        }

    def _automation_runs(self, params: Params) -> dict[str, Any]:
        params.only("automationId", "limit", "offset")
        page = self.application.automations.list_runs(
            str(params.string("automationId")),
            limit=params.integer("limit", default=100, minimum=1, maximum=500),
            offset=params.integer("offset", default=0, minimum=0, maximum=None),
        )
        return {
            "runs": [automation_run_view(run) for run in page.runs],
            "hasMore": page.has_more,
            "nextOffset": page.next_offset,
        }
