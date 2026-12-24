"""Regression tests for headless client startup and diagnostics hot paths."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from app_server.service_state import ServiceFiles, recorded_session_store
from core.application import diagnostics_service
from core.application.diagnostics_service import DiagnosticsService
from core.persistence.database import Database


def _write_layout(files: ServiceFiles, payload: object) -> None:
    files.directory.mkdir(parents=True, exist_ok=True)
    (files.directory / "state-layout.json").write_text(
        payload if isinstance(payload, str) else json.dumps(payload),
        encoding="utf-8",
    )


def test_recorded_session_store_reads_valid_layout_and_rejects_stale(
    tmp_path: Path,
) -> None:
    files = ServiceFiles(tmp_path / "state.sqlite3")
    assert recorded_session_store(files) is None

    sessions = tmp_path / "sessions"
    layout = {
        "schemaVersion": 1,
        "database": str(files.database),
        "sessions": str(sessions),
    }
    _write_layout(files, layout)
    assert recorded_session_store(files) == sessions

    # A layout recorded for another database must not redirect the client.
    _write_layout(files, {**layout, "database": str(tmp_path / "other.sqlite3")})
    assert recorded_session_store(files) is None

    _write_layout(files, {**layout, "schemaVersion": 2})
    assert recorded_session_store(files) is None

    _write_layout(files, {**layout, "sessions": "relative/sessions"})
    assert recorded_session_store(files) is None

    _write_layout(files, "{not json")
    assert recorded_session_store(files) is None


def test_diagnostics_database_health_caches_until_file_changes(
    tmp_path: Path, monkeypatch
) -> None:
    database_path = tmp_path / "state.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection:
        connection.execute("CREATE TABLE t (id INTEGER)")
        connection.commit()

    real_connect = sqlite3.connect
    quick_checks = 0

    def counting_connect(*args, **kwargs):
        nonlocal quick_checks
        quick_checks += 1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(diagnostics_service.sqlite3, "connect", counting_connect)

    service = DiagnosticsService(Database(database_path), None, None)  # type: ignore[arg-type]

    assert service._database_health() is True
    assert quick_checks == 1
    assert service._database_health() is True
    assert quick_checks == 1

    # The file mtime changes -> the cached verdict is no longer trusted.
    stat = database_path.stat()
    os.utime(
        database_path,
        ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000),
    )
    assert service._database_health() is True
    assert quick_checks == 2

    # Even an unchanged file is re-checked once the TTL expires.
    monkeypatch.setattr(service, "_DATABASE_HEALTH_TTL_S", 0.0)
    assert service._database_health() is True
    assert quick_checks == 3
