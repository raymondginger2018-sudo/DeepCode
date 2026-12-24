"""Filesystem-backed session store (JSONL source of truth + SQLite index).

The store directory layout is::

    <root>/
      index.db          # derived SQLite index (disposable; rebuilt from JSONL)
      <session_id>/
        session.jsonl   # first line = metadata, subsequent lines = messages
        tasks.jsonl     # one line per attached SessionTask
        settings.json   # optional, per-session preferences

The JSONL files stay the single source of truth (human-readable, survive a
corrupt index). ``index.db`` is a derived cache maintained incrementally on
each mutation so list/lookup queries don't rescan every session; it is always
optional — see :mod:`core.sessions.index`. Any index failure silently falls
back to the JSONL scan.

Concurrency model: :class:`threading.RLock` covers in-process
serialisation and a per-session file lock covers other processes; before
every write we re-read the session if its files changed since it was read
(their signature: inode, mtime, size), so two processes editing the same
session don't trample each other (the hot mutation surface —
``append_message`` / ``attach_task`` — appends to JSONL files).

Durability: a write to session.jsonl or tasks.jsonl is on disk when it
returns. An append is fsynced (the JSONL is the record, so it must not be
less durable than the SQLite index derived from it); a rewrite (the header,
the task list) goes through a fsynced temporary file and an atomic replace.
A crash can at worst cut the last line short: readers skip such a line, the
next append starts a fresh one, and rewrites keep it.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from core.config import deepcode_home
from core.file_lock import FileLease, exclusive_file_lock
from core.private_storage import (
    ensure_private_directory,
    harden_private_tree,
    open_private_file,
)
from core.sessions.deletion import (
    SessionDeletionJournal,
    SessionDeletionTicket,
)
from core.sessions.index import SessionIndex
from core.sessions.models import (
    Session,
    SessionMessage,
    SessionSummary,
    SessionTask,
    _new_session_id,
    _utcnow_iso,
)
from core.sessions.search import (
    SessionSearchHit,
    search_text,
)
from core.sessions.search import (
    search_sessions as _search_sessions,
)
import sys as _sys


class SessionStoreOps:
    def _ensure_reconciled(self) -> None:
        """Scan JSONL signatures and repair the disposable index when needed.

        The first call rebuilds from canonical files. Later calls only reload
        sessions whose transcript/task signatures changed or whose search row
        is marked dirty, which lets a long-lived process observe concurrent
        CLI writes and its own appends without losing FTS updates.
        """
        if self._index is None or not self._index.available:
            return
        current = self._all_disk_signatures()
        disk_ids = list(current)
        self._search_dirty.intersection_update(current)
        previous = self._disk_signatures
        if previous is None:
            # Reuse the signatures the last process persisted with the index:
            # a restart should only touch sessions that changed since then,
            # not rebuild the whole FTS index on every boot.
            previous = self._index.load_signatures()
            self._disk_signatures = previous
        if previous is None or set(previous) != set(current):
            sessions: list[Session] = []
            for sid in disk_ids:
                self._cache.pop(sid, None)
                self._cache_signatures.pop(sid, None)
                session = self.get_session(sid)
                if session is None:
                    continue
                sessions.append(session)
            if not self._index.rebuild(sessions):
                # Do not record a clean snapshot for a half-built index.
                self._disk_signatures = None
                return
            self._search_dirty.clear()
            self._disk_signatures = current
            self._index.save_signatures(current)
            return
        refresh = {
            sid
            for sid, signature in current.items()
            if previous.get(sid) != signature
        }
        refresh.update(sid for sid in self._search_dirty if sid in current)
        if not refresh:
            return
        for sid in sorted(refresh):
            signature = current[sid]
            self._cache.pop(sid, None)
            self._cache_signatures.pop(sid, None)
            session = self.get_session(sid)
            if session is None:
                self._disk_signatures.pop(sid, None)
                continue
            if self._index_session(session):
                self._disk_signatures[sid] = signature
            else:
                # Never persist a clean signature for a session whose index
                # or FTS row is stale; the next pass or restart retries it.
                self._disk_signatures.pop(sid, None)
        for sid in list(self._disk_signatures):
            if sid not in current:
                self._disk_signatures.pop(sid, None)
        self._index.save_signatures(self._disk_signatures)


    def _disk_session_ids(self) -> list[str]:
        if not self.root.exists():
            return []
        return [
            entry.name
            for entry in self.root.iterdir()
            if entry.is_dir()
            and not entry.name.startswith(".")
            and (entry / "session.jsonl").exists()
            and not self._deletions.pending(entry.name)
        ]


    def _all_disk_signatures(self) -> dict[str, tuple[int, ...]]:
        return {
            sid: signature
            for sid in self._disk_session_ids()
            if (signature := self._disk_signature(sid)) is not None
        }


    def _disk_signature(self, session_id: str) -> tuple[int, ...] | None:
        # The inode tells a replaced file (a rewritten header or task list)
        # from the old one even where timestamps are too coarse to.
        try:
            session_stat = self._session_jsonl(session_id).stat()
        except OSError:
            return None
        try:
            task_stat = self._tasks_jsonl(session_id).stat()
            task_ino, task_mtime, task_size = (
                task_stat.st_ino,
                task_stat.st_mtime_ns,
                task_stat.st_size,
            )
        except OSError:
            task_ino = task_mtime = task_size = 0
        return (
            session_stat.st_ino,
            session_stat.st_mtime_ns,
            session_stat.st_size,
            task_ino,
            task_mtime,
            task_size,
        )


    def _remember_signature(self, session_id: str) -> None:
        signature = self._disk_signature(session_id)
        if signature is not None:
            # Only validates the in-memory Session cache. The index snapshot
            # (``_disk_signatures``) is advanced by reconciliation after the
            # search document is refreshed, so a skipped/failed FTS update is
            # never mistaken for an unchanged session.
            self._cache_signatures[session_id] = signature


    def session_signature(self, session_id: str) -> tuple[int, ...] | None:
        """Stat-based fingerprint for change detection by repair passes."""
        return self._disk_signature(session_id)


    def _append_jsonl(self, path: Path, payload: dict) -> None:
        line = json.dumps(payload, ensure_ascii=False, default=str) + "\n"
        created = not path.exists()
        descriptor = open_private_file(
            path,
            os.O_APPEND | os.O_CREAT | os.O_RDWR,
        )
        with os.fdopen(descriptor, "a+b") as fh:
            # A crash mid-append can leave a last line without its newline.
            # Start a new line, or this record is glued to it and lost too.
            end = fh.seek(0, os.SEEK_END)
            if end:
                fh.seek(end - 1)
                if fh.read(1) != b"\n":
                    line = "\n" + line
            fh.write(line.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        if created:
            self._fsync_directory(path.parent)


    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if os.name == "nt" or not path.is_dir():
            return
        descriptor: int | None = None
        try:
            descriptor = os.open(path, os.O_RDONLY)
            os.fsync(descriptor)
        except OSError:
            pass
        finally:
            if descriptor is not None:
                os.close(descriptor)


    def _read_metadata(self, session_id: str) -> dict | None:
        path = self._session_jsonl(session_id)
        if not path.exists():
            return None
        try:
            with path.open("r", encoding="utf-8") as fh:
                first = fh.readline()
                if not first:
                    return None
                data = json.loads(first)
                if data.get("_type") != "metadata":
                    return None
                return data
        except (OSError, json.JSONDecodeError):
            return None


    def _rewrite_metadata(self, session: Session) -> None:
        """Rewrite the metadata header without touching the message tail.

        Strategy: read all message lines, then rewrite the whole file
        with the fresh metadata as line one. This is acceptable because
        sessions are small (~hundreds of lines max) and metadata updates
        are rare compared to message appends.
        """
        path = self._session_jsonl(session.session_id)
        ensure_private_directory(path.parent)
        message_lines: list[str] = []
        if path.exists():
            # Lines this store cannot read (one a crash cut short) are copied
            # as they are, byte for byte: a rewrite must not be what loses them.
            with path.open("r", encoding="utf-8", errors="surrogateescape") as fh:
                for raw in fh:
                    line = raw.rstrip("\n")
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        parsed = None
                    if isinstance(parsed, dict) and parsed.get("_type") == "metadata":
                        continue
                    message_lines.append(line)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        descriptor = open_private_file(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        )
        with os.fdopen(
            descriptor, "w", encoding="utf-8", errors="surrogateescape"
        ) as fh:
            fh.write(session.metadata_line())
            fh.write("\n")
            for line in message_lines:
                fh.write(line)
                fh.write("\n")
            # On disk before it replaces the original, as create_session does.
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)


    def _rewrite_tasks(self, session_id: str, tasks: Iterable[SessionTask]) -> None:
        path = self._tasks_jsonl(session_id)
        ensure_private_directory(path.parent)
        rows = iter(tasks)
        lines: list[str] = []
        if path.exists():
            # ``tasks`` were read from this file, in this order: each task line
            # takes its task's new row, and a line this store cannot read (one
            # a crash cut short) is copied as it is, byte for byte.
            with path.open("r", encoding="utf-8", errors="surrogateescape") as fh:
                for raw in fh:
                    line = raw.rstrip("\n")
                    if not line.strip():
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        parsed = None
                    if isinstance(parsed, dict) and parsed.get("_type") == "task":
                        task = next(rows, None)
                        if task is not None:
                            line = json.dumps(
                                task.to_dict(), ensure_ascii=False, default=str
                            )
                    lines.append(line)
        lines.extend(
            json.dumps(task.to_dict(), ensure_ascii=False, default=str) for task in rows
        )
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        descriptor = open_private_file(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        )
        with os.fdopen(
            descriptor, "w", encoding="utf-8", errors="surrogateescape"
        ) as fh:
            for line in lines:
                fh.write(line)
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)


    def _last_message_time(self, path: Path) -> str:
        """The timestamp of the file's last message line, or ``""``."""
        last = ""
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.strip():
                        last = line
        except OSError:
            return ""
        try:
            parsed = json.loads(last)
        except json.JSONDecodeError:
            return ""
        if not isinstance(parsed, dict) or parsed.get("_type") != "message":
            return ""
        return str(parsed.get("timestamp") or "")


    def _count_jsonl(self, path: Path) -> int:
        if not path.exists():
            return 0
        count = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.strip():
                        count += 1
        except OSError:
            return 0
        return count


    def _load(self, session_id: str) -> Session | None:
        sess_path = self._session_jsonl(session_id)
        if not sess_path.exists():
            return None
        metadata: dict | None = None
        messages: list[SessionMessage] = []
        try:
            # A line a crash cut short may end inside a character; reading
            # must not fail on it, it is skipped like any unreadable line.
            with sess_path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(parsed, dict):
                        continue
                    if parsed.get("_type") == "metadata":
                        metadata = parsed
                    elif parsed.get("_type") == "message":
                        messages.append(SessionMessage.from_dict(parsed))
        except OSError:
            return None
        if metadata is None:
            return None
        updated_at = str(metadata.get("updated_at") or _utcnow_iso())
        if messages:
            # Appending a message leaves the header alone, so the newest
            # message can be later than the header's own time.
            updated_at = max(updated_at, messages[-1].timestamp)

        tasks: list[SessionTask] = []
        tasks_path = self._tasks_jsonl(session_id)
        if tasks_path.exists():
            try:
                with tasks_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for raw in fh:
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            parsed = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(parsed, dict) and parsed.get("_type") == "task":
                            tasks.append(SessionTask.from_dict(parsed))
            except OSError:
                pass

        session = Session(
            session_id=str(metadata.get("session_id") or session_id),
            title=str(metadata.get("title", "")),
            created_at=str(metadata.get("created_at") or _utcnow_iso()),
            updated_at=updated_at,
            messages=messages,
            tasks=tasks,
            metadata=dict(metadata.get("metadata") or {}),
        )
        return session
