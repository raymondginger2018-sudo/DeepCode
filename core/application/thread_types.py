"""Shared constants and project-scope helper for ThreadService."""

from __future__ import annotations

from pathlib import Path

from core.domain.project import Project

_UNSET = object()
_DESKTOP_KIND = "desktop"
_AUTOMATION_KIND = "automation"
_MISSING_WORKSPACE_DIR = ".missing-workspaces"
_UNSET = object()


class _ProjectScope:
    """Project table resolved once for one reconcile pass.

    A pass checked every Session against every Project, and each comparison
    resolved both paths. On Windows that was ~166 Sessions x 19 Projects x 2
    ``Path.resolve`` calls, the dominant cost of ``reconcile``; one resolved
    table and one choice per workspace keeps the same result.
    """

    def __init__(self, projects: list[Project]):
        self._resolved = [
            (project, Path(project.canonical_path).expanduser().resolve(strict=False))
            for project in projects
        ]
        self.selected: dict[str, Project] = {}

    def add(self, project: Project) -> None:
        """Learn a project created mid-pass, invalidating cached choices."""
        self._resolved.append(
            (
                project,
                Path(project.canonical_path).expanduser().resolve(strict=False),
            )
        )
        self.selected.clear()

    def find(self, workspace: Path) -> Project | None:
        candidates = [
            project
            for project, canonical in self._resolved
            if workspace == canonical or workspace.is_relative_to(canonical)
        ]
        manual = [
            project
            for project in candidates
            if not bool(project.settings.get("sessionDiscovered"))
        ]
        selected = manual or candidates
        if not selected:
            return None
        return max(
            selected, key=lambda project: len(Path(project.canonical_path).parts)
        )
