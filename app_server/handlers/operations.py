"""Workflow, artifact, approval, input, process, and permission RPC handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app_server.errors import InvalidParams
from core.application.views import (
    approval_view,
    artifact_view,
    item_view,
    turn_view,
    workflow_view,
)
from core.domain.approval import ApprovalStatus

if TYPE_CHECKING:
    from app_server.params import Params


class OperationHandlers:
    def _workflow_start(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "kind", "sourceType", "source", "options")
        snapshot = self.application.workflows.start(
            str(params.string("threadId")),
            kind=str(params.string("kind")),
            source_type=str(params.string("sourceType")),
            source=str(params.string("source")),
            options=params.object("options", required=False),
        )
        return self._workflow_snapshot(snapshot)

    def _workflow_read(self, params: Params) -> dict[str, Any]:
        params.only("workflowRunId")
        return self._workflow_snapshot(
            self.application.workflows.read(str(params.string("workflowRunId")))
        )

    def _workflow_list(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        runs = self.application.workflows.list_for_thread(
            str(params.string("threadId"))
        )
        return {"workflows": [workflow_view(run) for run in runs]}

    def _workflow_interrupt(self, params: Params) -> dict[str, Any]:
        params.only("workflowRunId")
        accepted, run = self.application.workflows.interrupt(
            str(params.string("workflowRunId"))
        )
        return {"accepted": accepted, "workflow": workflow_view(run)}

    def _workflow_retry(self, params: Params) -> dict[str, Any]:
        params.only("workflowRunId")
        return self._workflow_snapshot(
            self.application.workflows.retry(str(params.string("workflowRunId")))
        )

    def _workflow_respond(self, params: Params) -> dict[str, Any]:
        params.only("workflowRunId", "interactionId", "response")
        run = self.application.workflows.respond(
            str(params.string("workflowRunId")),
            interaction_id=str(params.string("interactionId")),
            response=params.object("response") or {},
        )
        return {"workflow": workflow_view(run)}

    def _workflow_runs_list(self, params: Params) -> dict[str, Any]:
        """Deterministic DSL runs recorded under the workspace state dir."""
        params.only("threadId", "limit")
        thread = self.application.threads.read(str(params.string("threadId")))
        from core.application.workflow_dsl import list_run_states

        limit = int(params.integer("limit", default=20, minimum=1, maximum=100))
        return {"runs": list_run_states(thread.workspace_path, limit=limit)}

    def _artifact_list(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        artifacts = self.application.workflows.list_artifacts(
            str(params.string("threadId"))
        )
        return {"artifacts": [artifact_view(artifact) for artifact in artifacts]}

    def _artifact_read(self, params: Params) -> dict[str, Any]:
        params.only("artifactId", "maxBytes")
        content = self.application.workflows.read_artifact(
            str(params.string("artifactId")),
            max_bytes=params.integer(
                "maxBytes", default=128 * 1024, minimum=1, maximum=128 * 1024
            ),
        )
        return {
            "artifact": artifact_view(content.artifact),
            "content": content.content,
            "truncated": content.truncated,
            "directory": content.directory,
        }

    def _approval_respond(self, params: Params) -> dict[str, Any]:
        params.only("approvalId", "decision", "message")
        raw_decision = str(params.string("decision"))
        try:
            decision = ApprovalStatus(raw_decision)
        except ValueError as exc:
            raise InvalidParams(
                "decision must be approved_once, approved_session, or denied"
            ) from exc
        if decision not in {
            ApprovalStatus.APPROVED_ONCE,
            ApprovalStatus.APPROVED_SESSION,
            ApprovalStatus.DENIED,
        }:
            raise InvalidParams(
                "decision must be approved_once, approved_session, or denied"
            )
        approval = self.application.approvals.respond(
            str(params.string("approvalId")),
            decision=decision,
            message=params.string("message", required=False),
        )
        return {"approval": approval_view(approval)}

    def _userinput_respond(self, params: Params) -> dict[str, Any]:
        """Answer one pending request_user_input question."""
        params.only("requestId", "answer")
        accepted = self.application.user_inputs.respond(
            str(params.string("requestId")),
            str(params.string("answer", allow_empty=True)),
        )
        if not accepted:
            raise InvalidParams("user input request is unknown, answered, or expired")
        return {"ok": True}

    def _process_list(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        return {
            "processes": self.application.processes.list(str(params.string("threadId")))
        }

    def _process_adjust_timeout(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "processId", "deltaMs")
        info = self.application.processes.adjust(
            str(params.string("threadId")),
            str(params.string("processId")),
            # A delta may shrink the remaining budget, so a negative value is
            # legal; the bound keeps it within an hour either way.
            int(
                params.integer(
                    "deltaMs", default=0, minimum=-3_600_000, maximum=3_600_000
                )
            ),
        )
        if info is None:
            raise InvalidParams("unknown or finished live process")
        return {"process": info}

    def _process_background(self, params: Params) -> dict[str, Any]:
        """Promote a running foreground command to a background shell (Ctrl+B)."""

        params.only("threadId", "processId")
        info = self.application.processes.request_background(
            str(params.string("threadId")),
            str(params.string("processId")),
        )
        if info is None:
            raise InvalidParams("unknown or finished live process")
        return {"process": info}

    def _process_background_list(self, params: Params) -> dict[str, Any]:
        """Background shells that outlived their foreground command."""
        params.only("threadId")
        thread = self.application.threads.read(str(params.string("threadId")))
        from core.harness.tools.background import get_background_shells

        shells = []
        for shell in get_background_shells(thread.workspace_path).list():
            shells.append(
                {
                    "id": shell.id,
                    "command": shell.command,
                    "status": shell.status(),
                    "running": shell.running,
                    "exitCode": shell.exit_code,
                    "pid": getattr(shell.process, "pid", None),
                    "logPath": str(shell.log_path),
                }
            )
        return {"shells": shells}

    def _permission_grant(self, params: Params) -> dict[str, Any]:
        """Persist one "always allow" rule on the thread's project settings."""
        params.only("threadId", "tool", "pattern", "action")
        thread = self.application.threads.read(str(params.string("threadId")))
        tool = str(params.string("tool")).strip()
        pattern = str(params.string("pattern"))
        action = str(params.string("action", required=False) or "allow").lower()
        if not tool:
            raise InvalidParams("tool must not be empty")
        if action not in {"allow", "ask", "deny"}:
            raise InvalidParams("action must be allow, ask, or deny")
        patch = {"security": {"permissions": {tool: {pattern: action}}}}
        settings = self.application.settings.update(
            patch,
            scope="project",
            project_id=thread.project_id,
        )
        return {"settings": settings}

    @staticmethod
    def _turn_snapshot(snapshot) -> dict[str, Any]:
        return {
            "turn": turn_view(snapshot.turn),
            "items": [item_view(item) for item in snapshot.items],
            "approvals": [approval_view(approval) for approval in snapshot.approvals],
        }

    @staticmethod
    def _workflow_snapshot(snapshot) -> dict[str, Any]:
        return {
            "workflow": workflow_view(snapshot.run),
            "turn": turn_view(snapshot.turn),
            "items": [item_view(item) for item in snapshot.items],
            "artifacts": [artifact_view(artifact) for artifact in snapshot.artifacts],
        }
