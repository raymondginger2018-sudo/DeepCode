"""Task board, agent definition and project-memory RPC handlers."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from app_server.errors import InvalidParams
from core.application.errors import InvalidArgumentError
from core.domain.project import TrustState

if TYPE_CHECKING:
    from app_server.params import Params


class CatalogHandlers:
    def _tasks_list(self, params: Params) -> dict[str, Any]:
        """Workspace task board for the TUI /tasks panel."""
        params.only("threadId")
        thread = self.application.threads.read(str(params.string("threadId")))
        from core.harness.tasks import TaskStore

        store = TaskStore(thread.workspace_path)
        return {
            "tasks": [asdict(task) for task in store.list_nowait()],
            "path": str(store.path),
        }

    def _agents_list(self, params: Params) -> dict[str, Any]:
        """Agent definitions plus recent durable subagent runs."""
        params.only("threadId")
        thread = self.application.threads.read(str(params.string("threadId")))
        project = self.application.projects.read(thread.project_id)
        from core.harness.agents.definitions import load_definitions
        from core.harness.agents.journal import AgentJournal

        definitions = [
            {
                "name": name,
                "description": definition.description,
                "tools": (
                    list(definition.tools) if definition.tools is not None else None
                ),
                "disallowedTools": list(definition.disallowed_tools),
                "model": definition.model,
                "effort": definition.effort,
                "permissionMode": definition.permission_mode,
                "maxTurns": definition.max_turns,
                "isolation": definition.isolation,
                "path": definition.path,
                "broken": definition.broken,
            }
            for name, definition in sorted(
                load_definitions(
                    thread.workspace_path,
                    project_trusted=project.trust_state is TrustState.TRUSTED,
                ).items()
            )
        ]
        runs = []
        for run in AgentJournal.list_runs(workspace=thread.workspace_path)[:20]:
            runs.append(
                {
                    "runId": run.run_id,
                    "createdAt": run.created_at,
                    "updatedAt": run.updated_at,
                    "live": run.live(),
                    "agents": [
                        {
                            "agentId": record.agent_id,
                            "task": record.task,
                            "status": record.status,
                            "backend": record.backend,
                            "model": record.model,
                            "result": record.result,
                            "completedTurns": record.completed_turns,
                            "updatedAt": record.updated_at,
                        }
                        for record in run.records[:20]
                    ],
                }
            )
        return {"definitions": definitions, "runs": runs}

    def _memory_list(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        thread = self.application.threads.read(str(params.string("threadId")))
        from core.harness.memory import memory_dir, memory_index

        root = memory_dir(thread.workspace_path)
        files = []
        if root.is_dir():
            for path in sorted(root.glob("*.md")):
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                files.append({"name": path.name, "size": size})
        return {
            "index": memory_index(thread.workspace_path),
            "files": files,
            "path": str(root),
        }

    def _memory_read(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "name")
        thread = self.application.threads.read(str(params.string("threadId")))
        from core.harness.memory import fetch_memory_topic

        result = fetch_memory_topic(thread.workspace_path, str(params.string("name")))
        return {
            "name": result.name,
            "status": result.status,
            "text": result.text,
            "reason": result.reason,
        }

    def _memory_write(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "name", "text", "append")
        thread = self.application.threads.read(str(params.string("threadId")))
        name = str(params.string("name"))
        text = str(params.string("text", allow_empty=True))
        append = params.boolean("append", default=False)
        if len(text) > 200_000:
            raise InvalidParams("text may be at most 200000 characters")
        from core.harness.memory import resolve_topic_path

        path = resolve_topic_path(thread.workspace_path, name)
        if path is None:
            raise InvalidArgumentError(
                f"memory topic is outside the memory directory: {name}"
            )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if append and path.is_file():
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(text)
            else:
                path.write_text(text, encoding="utf-8")
            size = path.stat().st_size
        except OSError as exc:
            raise InvalidArgumentError(f"cannot write memory topic: {exc}") from exc
        return {"name": path.name, "size": size}
