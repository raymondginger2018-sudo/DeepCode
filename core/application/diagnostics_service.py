"""Sanitized local health snapshot for Desktop troubleshooting."""

from __future__ import annotations

import os
import platform
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

from core.application.project_service import ProjectService
from core.config import (
    home_config_path,
    load_config_for_workspace,
    project_config_path,
)
from core.persistence.database import Database
from core.persistence.migrations import current_version
from core.sessions import SessionStore
from core.version import __version__


class DiagnosticsService:
    # ``PRAGMA quick_check`` reads every page of the database, which is seconds
    # for a large main SQLite file. Diagnostics is polled for health, so cache
    # the verdict until the file signature changes (or the TTL expires).
    _DATABASE_HEALTH_TTL_S = 30.0

    def __init__(
        self,
        database: Database,
        projects: ProjectService,
        session_store: SessionStore,
    ) -> None:
        self.database = database
        self.projects = projects
        self.session_store = session_store
        self._health_lock = threading.Lock()
        self._health_cache: tuple[tuple[Any, ...], float, bool] | None = None

    def read(self, project_id: str | None = None) -> dict[str, Any]:
        project = self.projects.read(project_id) if project_id is not None else None
        workspace = (
            Path(project.canonical_path).resolve(strict=False)
            if project is not None
            else None
        )
        checks: list[dict[str, str]] = []
        config_error: str | None = None
        try:
            if workspace is not None:
                load_config_for_workspace(workspace)
            else:
                from core.config import load_config

                load_config(config_path=home_config_path())
            checks.append(
                _check("config", "Configuration", "ok", "Configuration is valid")
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics report, never crash
            config_error = f"{type(exc).__name__}: {exc}"
            checks.append(_check("config", "Configuration", "error", config_error))

        database_ok = self._database_health()
        checks.append(
            _check(
                "database",
                "Desktop database",
                "ok" if database_ok else "error",
                "SQLite integrity check passed"
                if database_ok
                else "SQLite integrity check failed",
            )
        )
        session_writable = _writable_location(self.session_store.root)
        checks.append(
            _check(
                "sessions",
                "Canonical Session store",
                "ok" if session_writable else "warning",
                "JSONL Session directory is writable"
                if session_writable
                else "JSONL Session directory is not writable",
            )
        )
        git = shutil.which("git")
        checks.append(
            _check(
                "git",
                "Git",
                "ok" if git else "warning",
                git or "Git is not available on PATH",
            )
        )
        with self.database.read() as connection:
            project_count = int(
                connection.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
            )
            thread_count = int(
                connection.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
            )
            workflow_count = int(
                connection.execute("SELECT COUNT(*) FROM workflow_runs").fetchone()[0]
            )
            automation_count = int(
                connection.execute("SELECT COUNT(*) FROM automations").fetchone()[0]
            )
            schema_version = current_version(connection)

        return {
            "appVersion": __version__,
            "pythonVersion": platform.python_version(),
            "pythonExecutable": sys.executable,
            "platform": platform.platform(),
            "architecture": platform.machine(),
            "processId": os.getpid(),
            "databasePath": str(self.database.path),
            "databaseSchemaVersion": schema_version,
            "databaseBytes": _file_size(self.database.path),
            "sessionStorePath": str(self.session_store.root),
            "sessionCount": len(self.session_store.list_sessions(limit=100_000)),
            "projectCount": project_count,
            "threadCount": thread_count,
            "workflowCount": workflow_count,
            "automationCount": automation_count,
            "userConfigPath": str(home_config_path()),
            "projectConfigPath": (
                str(project_config_path(workspace)) if workspace is not None else None
            ),
            "projectPath": str(workspace) if workspace is not None else None,
            "projectTrust": project.trust_state.value if project is not None else None,
            "configError": config_error,
            "configLayers": self._config_layers(workspace),
            "checks": checks,
        }

    def support_bundle(
        self,
        project_id: str | None = None,
        *,
        output: str | os.PathLike[str] | None = None,
        include_content: bool = False,
        content_dir: str | os.PathLike[str] | None = None,
    ) -> dict[str, Any]:
        """Write a redacted support bundle (``core.support_bundle``) for the project workspace.

        ``output`` defaults to ``support-bundle-<UTC timestamp>.tar.gz`` next to
        the diagnostics database. Returns ``{path, bytes, include_content}``.
        """
        import time

        from core.support_bundle import write_bundle

        project = self.projects.read(project_id) if project_id is not None else None
        workspace = (
            Path(project.canonical_path).resolve(strict=False)
            if project is not None
            else None
        )
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        target = (
            Path(output)
            if output
            else Path(self.database.path).parent / f"support-bundle-{stamp}.tar.gz"
        )
        written = write_bundle(
            target,
            workspace=workspace,
            include_content=include_content,
            content_dir=content_dir,
        )
        return {
            "path": str(written),
            "bytes": written.stat().st_size if written.exists() else 0,
            "include_content": bool(include_content),
        }

    @staticmethod
    def _config_layers(workspace: Path | None) -> list[dict[str, Any]]:
        """Effective configuration with per-leaf provenance, or ``[]``.

        Values are credential-safe previews (see
        :func:`core.config.effective_config_layers`); a config too broken to
        walk yields an empty list rather than failing the whole snapshot.
        """
        from core.config import effective_config_layers

        try:
            return effective_config_layers(workspace)
        except Exception:  # noqa: BLE001 - diagnostics report, never crash
            return []

    def _database_signature(self) -> tuple[Any, ...]:
        signature: list[Any] = []
        database_path = Path(self.database.path)
        for suffix in ("", "-wal", "-shm"):
            path = Path(f"{database_path}{suffix}") if suffix else database_path
            try:
                stat = path.stat()
            except OSError:
                signature.append(None)
            else:
                signature.append((stat.st_size, stat.st_mtime_ns))
        return tuple(signature)

    def _database_health(self) -> bool:
        signature = self._database_signature()
        with self._health_lock:
            cached = self._health_cache
            if cached is not None:
                cached_signature, checked_at, ok = cached
                if (
                    cached_signature == signature
                    and time.monotonic() - checked_at
                    < self._DATABASE_HEALTH_TTL_S
                ):
                    return ok
            try:
                with sqlite3.connect(self.database.path) as connection:
                    row = connection.execute("PRAGMA quick_check").fetchone()
                ok = bool(row and row[0] == "ok")
            except sqlite3.Error:
                ok = False
            self._health_cache = (signature, time.monotonic(), ok)
            return ok


def _check(identifier: str, label: str, status: str, detail: str) -> dict[str, str]:
    return {"id": identifier, "label": label, "status": status, "detail": detail}


def _writable_location(path: Path) -> bool:
    candidate = path if path.exists() else path.parent
    return candidate.exists() and os.access(candidate, os.W_OK)


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0
