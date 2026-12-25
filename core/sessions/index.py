"""SQLite index over the JSONL session store (P2, L2).

The JSONL files under ``<root>/<session_id>/`` remain the single source of
truth (human-readable, ``tail -f``-able, survive a corrupt index). This is a
*derived* index that answers the store's list/lookup queries without the
O(N) full-session reads they used to need:

* ``list_sessions`` re-read every session's metadata header and line-counted
  two files per session;
* ``find_session_by_task`` / ``list_attached_tasks`` fully *loaded* every
  session just to scan its task ids — the worst offender as sessions pile up.

Those become single indexed SQL queries. The index is maintained
incrementally on each store mutation and can be rebuilt from disk at any time
(``rebuild``), so it is always disposable: delete ``index.db`` and it heals.

Reliability stance: the index is
an *optimisation*, never a correctness dependency. Every store method that
uses it falls back to the JSONL scan if SQLite is unavailable or errors, and
reconciles itself against canonical file signatures so a long-lived process
observes sessions and task/message updates written by another CLI or Desktop
process.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from core.private_storage import (
    ensure_private_directory,
    ensure_private_file,
    open_private_file,
)
from core.sessions.search import SessionSearchHit, search_text

if TYPE_CHECKING:
    from core.sessions.models import Session, SessionSummary, SessionTask

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id    TEXT PRIMARY KEY,
    title         TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT '',
    updated_at    TEXT NOT NULL DEFAULT '',
    message_count INTEGER NOT NULL DEFAULT 0,
    task_count    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at);
CREATE TABLE IF NOT EXISTS session_tasks (
    task_id    TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    task_kind  TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tasks_session ON session_tasks(session_id);
CREATE TABLE IF NOT EXISTS session_signatures (
    session_id TEXT PRIMARY KEY,
    signature  TEXT NOT NULL
);
"""

_FTS_SCHEMA = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS session_search USING fts5("
    "session_id UNINDEXED, title, body, tokenize='{tokenizer}')"
)

_CJK_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]"
)


class SessionIndex:
    """A thread-safe SQLite index of session summaries and task→session links.

    Construction never raises on a bad path/permission — it degrades to a
    disabled index (:attr:`available` is ``False``) so the store keeps working
    off JSONL alone.
    """

    def __init__(self, db_path: Path | str) -> None:
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._fts_ready = False
        self._fts_tokenizer = ""
        path = Path(db_path)
        try:
            ensure_private_directory(path.parent)
            descriptor = open_private_file(path, os.O_RDWR | os.O_CREAT)
            os.close(descriptor)
            # check_same_thread=False + our own RLock: the store touches this
            # from whatever thread services a request; we serialise ourselves.
            conn = sqlite3.connect(str(path), check_same_thread=False)
            conn.execute("PRAGMA busy_timeout = 10000")
            try:
                from core.sqlite_journal import journal_mode_for_path

                mode = journal_mode_for_path(path)
                conn.execute(
                    f"PRAGMA journal_mode = {'WAL' if mode == 'wal' else 'TRUNCATE'}"
                )
            except (sqlite3.Error, OSError):
                # A journal-mode preference is an optimisation; never let it
                # disable an otherwise usable index.
                pass
            conn.executescript(_SCHEMA)
            conn.commit()
            self._fts_ready = self._init_fts(conn)
            ensure_private_file(path)
            self._conn = conn
        except (sqlite3.Error, OSError):
            self._conn = None
            self._fts_ready = False

    def _init_fts(self, connection: sqlite3.Connection) -> bool:
        """Create the FTS table, preferring trigram for CJK and substrings."""

        for tokenizer in ("trigram", "unicode61"):
            try:
                connection.execute(_FTS_SCHEMA.format(tokenizer=tokenizer))
                connection.commit()
            except sqlite3.Error:
                continue
            row = connection.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'table' AND name = 'session_search'"
            ).fetchone()
            schema = (row[0] if row else "") or ""
            lowered = schema.lower()
            if "trigram" in lowered:
                self._fts_tokenizer = "trigram"
            elif "unicode61" in lowered:
                self._fts_tokenizer = "unicode61"
            else:
                self._fts_tokenizer = tokenizer
            return True
        self._fts_tokenizer = ""
        return False

    @property
    def available(self) -> bool:
        return self._conn is not None

    # -- mutations ---------------------------------------------------------

    def _rollback_quietly(self) -> None:
        if self._conn is None:
            return
        try:
            self._conn.rollback()
        except sqlite3.Error:
            pass

    def upsert_session(self, summary: SessionSummary) -> bool:
        with self._lock:
            if self._conn is None:
                return False
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO sessions "
                    "(session_id, title, created_at, updated_at, "
                    " message_count, task_count) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        summary.session_id,
                        summary.title,
                        summary.created_at,
                        summary.updated_at,
                        summary.message_count,
                        summary.task_count,
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.Error:
                self._rollback_quietly()
                return False

    def upsert_task(self, session_id: str, task: SessionTask) -> bool:
        with self._lock:
            if self._conn is None:
                return False
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO session_tasks "
                    "(task_id, session_id, task_kind, status) VALUES (?, ?, ?, ?)",
                    (task.task_id, session_id, task.task_kind, task.status),
                )
                self._conn.commit()
                return True
            except sqlite3.Error:
                self._rollback_quietly()
                return False

    def upsert_search(
        self, session_id: str, title: str, body: str | None
    ) -> bool:
        """Replace one session's search document (title + transcript text).

        ``body is None`` removes the document: the transcript is too large for
        the FTS budget and is searched directly from its canonical JSONL file.

        Returns ``True`` when the document is current (or FTS is unavailable,
        where searches fall back to the JSONL scan) and ``False`` when the
        write failed, so the store never records a clean signature for a
        stale search row.
        """

        with self._lock:
            if self._conn is None:
                return False
            if not self._fts_ready:
                return True
            try:
                self._conn.execute(
                    "DELETE FROM session_search WHERE session_id = ?", (session_id,)
                )
                if body is not None:
                    self._conn.execute(
                        "INSERT INTO session_search (session_id, title, body) "
                        "VALUES (?, ?, ?)",
                        (
                            session_id,
                            (title or "").replace("\x00", " "),
                            body.replace("\x00", " "),
                        ),
                    )
                self._conn.commit()
                return True
            except sqlite3.Error:
                self._rollback_quietly()
                return False

    def remove_session(self, session_id: str) -> None:
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    "DELETE FROM session_tasks WHERE session_id = ?", (session_id,)
                )
                self._conn.execute(
                    "DELETE FROM sessions WHERE session_id = ?", (session_id,)
                )
                if self._fts_ready:
                    self._conn.execute(
                        "DELETE FROM session_search WHERE session_id = ?",
                        (session_id,),
                    )
                self._conn.execute(
                    "DELETE FROM session_signatures WHERE session_id = ?",
                    (session_id,),
                )
                self._conn.commit()
            except sqlite3.Error:
                self._rollback_quietly()

    def rebuild(self, sessions: list[Session]) -> bool:
        """Replace the whole index from a full disk scan (the cold path).

        Returns ``False`` on a SQLite error so the store does not persist a
        clean signature snapshot for a half-built index.
        """
        with self._lock:
            if self._conn is None:
                return False
            try:
                self._conn.execute("DELETE FROM session_tasks")
                self._conn.execute("DELETE FROM sessions")
                if self._fts_ready:
                    self._conn.execute("DELETE FROM session_search")
                self._conn.executemany(
                    "INSERT OR REPLACE INTO sessions "
                    "(session_id, title, created_at, updated_at, "
                    " message_count, task_count) VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (
                            s.session_id,
                            s.title,
                            s.created_at,
                            s.updated_at,
                            len(s.messages),
                            len(s.tasks),
                        )
                        for s in sessions
                    ],
                )
                self._conn.executemany(
                    "INSERT OR REPLACE INTO session_tasks "
                    "(task_id, session_id, task_kind, status) VALUES (?, ?, ?, ?)",
                    [
                        (task.task_id, s.session_id, task.task_kind, task.status)
                        for s in sessions
                        for task in s.tasks
                    ],
                )
                if self._fts_ready:
                    self._conn.executemany(
                        "INSERT INTO session_search (session_id, title, body) "
                        "VALUES (?, ?, ?)",
                        [
                            (
                                s.session_id,
                                (s.title or "").replace("\x00", " "),
                                body.replace("\x00", " "),
                            )
                            for s in sessions
                            if (body := search_text(s)) is not None
                        ],
                    )
                self._conn.commit()
                return True
            except sqlite3.Error:
                self._rollback_quietly()
                return False

    # -- persisted disk signatures --------------------------------------

    def load_signatures(self) -> dict[str, tuple[int, ...]] | None:
        """Return the signatures the index contents were reconciled against.

        ``None`` means "unknown" (index unavailable or unreadable), which the
        store treats as a fresh process that must rebuild from disk.
        """
        with self._lock:
            if self._conn is None:
                return None
            try:
                rows = self._conn.execute(
                    "SELECT session_id, signature FROM session_signatures"
                ).fetchall()
            except sqlite3.Error:
                return None
        loaded: dict[str, tuple[int, ...]] = {}
        for session_id, raw in rows:
            try:
                values = json.loads(raw)
            except (TypeError, ValueError):
                return None
            if not isinstance(values, list) or not all(
                isinstance(value, int) for value in values
            ):
                return None
            loaded[session_id] = tuple(values)
        return loaded

    def save_signatures(self, signatures: dict[str, tuple[int, ...]]) -> bool:
        """Persist the disk signatures matching the current index contents.

        Written only after the index rows for those signatures are committed,
        so a crash in between just re-indexes the changed sessions next start.
        """
        with self._lock:
            if self._conn is None:
                return False
            try:
                self._conn.execute("DELETE FROM session_signatures")
                self._conn.executemany(
                    "INSERT INTO session_signatures (session_id, signature) "
                    "VALUES (?, ?)",
                    [
                        (session_id, json.dumps(list(signature)))
                        for session_id, signature in signatures.items()
                    ],
                )
                self._conn.commit()
                return True
            except sqlite3.Error:
                return False

    # -- queries -----------------------------------------------------------

    def session_count(self) -> int:
        with self._lock:
            if self._conn is None:
                return 0
            try:
                row = self._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()
                return int(row[0]) if row else 0
            except sqlite3.Error:
                return 0

    def list_summaries(self, *, limit: int, order: str) -> list[SessionSummary] | None:
        """Return ordered summaries, or ``None`` if the index is unusable."""
        with self._lock:
            if self._conn is None:
                return None
            direction = "ASC" if order == "oldest" else "DESC"
            try:
                rows = self._conn.execute(
                    "SELECT session_id, title, created_at, updated_at, "
                    "message_count, task_count FROM sessions "
                    f"ORDER BY updated_at {direction} LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
            except sqlite3.Error:
                return None
            from core.sessions.models import SessionSummary

            return [
                SessionSummary(
                    session_id=r[0],
                    title=r[1],
                    created_at=r[2],
                    updated_at=r[3],
                    message_count=r[4],
                    task_count=r[5],
                )
                for r in rows
            ]

    def session_id_for_task(self, task_id: str) -> str | None:
        with self._lock:
            if self._conn is None:
                return None
            try:
                row = self._conn.execute(
                    "SELECT session_id FROM session_tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                return row[0] if row else None
            except sqlite3.Error:
                return None

    def all_task_links(self) -> list[tuple[str, str]] | None:
        """Every ``(session_id, task_id)`` pair, or ``None`` if unusable."""
        with self._lock:
            if self._conn is None:
                return None
            try:
                rows = self._conn.execute(
                    "SELECT session_id, task_id FROM session_tasks"
                ).fetchall()
                return [(r[0], r[1]) for r in rows]
            except sqlite3.Error:
                return None

    def reconciled_signatures(self) -> dict[str, tuple[int, ...]] | None:
        """File revisions committed alongside their search documents."""
        if not self._fts_ready:
            return None
        return self.load_signatures()

    def unindexed_search_ids(self) -> list[str] | None:
        """Large transcripts remain searchable directly from their canonical files."""
        with self._lock:
            if self._conn is None or not self._fts_ready:
                return None
            try:
                return [
                    row[0]
                    for row in self._conn.execute(
                        "SELECT session_id FROM sessions EXCEPT SELECT session_id FROM session_search"
                    )
                ]
            except sqlite3.Error:
                return None

    def search(self, query: str, *, limit: int = 20) -> list[SessionSearchHit] | None:
        """Ranked full-text matches, or ``None`` when the FTS index cannot serve."""

        with self._lock:
            if self._conn is None or not self._fts_ready:
                return None
            match = _fts_match_expression(query, self._fts_tokenizer)
            if match is None:
                return None
            try:
                rows = self._conn.execute(
                    "SELECT f.session_id, f.title, s.updated_at, "
                    "snippet(session_search, -1, '[', ']', '…', 16) "
                    "FROM session_search f JOIN sessions s "
                    "ON s.session_id = f.session_id "
                    "WHERE session_search MATCH ? "
                    "ORDER BY bm25(session_search, 0.0, 4.0, 1.0) LIMIT ?",
                    (match, max(1, int(limit))),
                ).fetchall()
            except sqlite3.Error:
                return None
            return [
                SessionSearchHit(
                    session_id=row[0],
                    title=row[1] or "",
                    updated_at=row[2] or "",
                    snippet=" ".join((row[3] or "").split()),
                )
                for row in rows
            ]

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None


def _fts_match_expression(query: str, tokenizer: str) -> str | None:
    """Build a quoted FTS5 MATCH expression, or ``None`` to force a scan.

    Trigram cannot match tokens shorter than three characters, and unicode61
    treats a run of CJK as one token; both cases are left to the JSONL scan so
    a search never silently misses text the user can see.
    """

    tokens = [token for token in re.split(r"\s+", query.strip()) if token]
    tokens = [
        token
        for token in tokens
        if any(character.isalnum() or _CJK_RE.match(character) for character in token)
    ]
    if not tokens:
        return None
    if tokenizer == "trigram":
        if any(len(token) < 3 for token in tokens):
            return None
    elif any(_CJK_RE.search(token) for token in tokens):
        return None
    return " ".join('"' + token.replace('"', '""') + '"' for token in tokens)
