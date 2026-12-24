"""SQLite snapshot primitives used by the service state backup/restore flow."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from core.private_storage import open_private_file


def require_idle_database(connection: sqlite3.Connection) -> None:
    if (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='turns'"
        ).fetchone()
        and connection.execute(
            "SELECT 1 FROM turns WHERE status IN ('queued', 'running', 'waiting_approval') LIMIT 1"
        ).fetchone()
    ):
        raise ValueError(
            "Runtime snapshots require all Turns to be settled. Drain or explicitly cancel pending work first."
        )


def snapshot_database(source: Path, target: Path, *, require_idle: bool = True) -> None:
    os.close(open_private_file(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader,
        closing(sqlite3.connect(target)) as writer,
    ):
        if require_idle:
            require_idle_database(reader)
        reader.backup(writer)
        writer.execute("PRAGMA journal_mode=DELETE")
        if writer.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Snapshot database integrity check failed")
    with target.open("rb+") as stream:
        os.fsync(stream.fileno())


def verify_snapshot_database(database: Path, *, require_idle: bool = True) -> None:
    with closing(
        sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as connection:
        if require_idle:
            require_idle_database(connection)
