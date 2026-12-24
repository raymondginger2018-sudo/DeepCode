"""Durable run records for sub-agents.

An :class:`~core.harness.agents.control.AgentControl` can only enumerate the
children of *this* process. When the parent exits — a closed terminal, a
restarted service — its sub-agents disappear with it, and the only trace of
their task, status and result was the in-memory ``SubAgent``.

This journal writes one small JSON file per parent session as children move
through their lifecycle (spawned → running → idle/done/failed). The records
are advisory: they make a finished run inspectable after the fact
(``deepcode agents list`` / ``show``) and tell a resumed user what the last
autonomous work produced. A journal failure must never disturb the run it
observes, so every write is best-effort at the caller and the file itself is
written atomically.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from core.config import deepcode_home
from core.private_storage import ensure_private_directory, open_private_file

AGENT_JOURNAL_SCHEMA_VERSION = 1
MAX_JOURNAL_RUNS = 200
MAX_RUN_AGE_SECONDS = 30 * 24 * 60 * 60
MAX_RECORDS_PER_RUN = 256
_RECORD_TASK_LIMIT = 8_000
_RECORD_RESULT_LIMIT = 20_000
# A finished child's conversation is what makes a later `agents resume`
# a continuation rather than a fresh start. Only the turn boundaries are
# kept (user messages + final answers), never tool calls or their output:
# the journal is history, not a transcript.
_HISTORY_MESSAGES = 20
_HISTORY_MESSAGE_CHARS = 4_000
_HISTORY_TOTAL_CHARS = 24_000


def _history_snapshot(agent: Any) -> tuple[dict[str, Any], ...]:
    """The bounded user/assistant slice of ``agent.seed_history``."""
    raw = getattr(agent, "seed_history", None) or ()
    kept: list[dict[str, Any]] = []
    for message in raw:
        if not isinstance(message, dict):
            continue
        if message.get("role") not in {"user", "assistant"}:
            continue
        content = message.get("content")
        if message.get("tool_calls") or not isinstance(content, str):
            continue
        if not content.strip():
            continue
        kept.append(
            {"role": message["role"], "content": content[:_HISTORY_MESSAGE_CHARS]}
        )
    kept = kept[-_HISTORY_MESSAGES:]
    total = sum(len(item["content"]) for item in kept)
    while kept and total > _HISTORY_TOTAL_CHARS:
        total -= len(kept.pop(0)["content"])
    return tuple(kept)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 20].rstrip() + "\n… (truncated)"


@dataclass(frozen=True, slots=True)
class AgentRecord:
    agent_id: str
    task: str
    status: str
    backend: str
    isolate: bool
    result: str
    completed_turns: int
    created_at: str
    updated_at: str
    model: str = ""
    history: tuple[dict[str, Any], ...] = ()
    parent_session_id: str = ""

    def as_json(self) -> dict[str, Any]:
        return {
            "agentId": self.agent_id,
            "task": self.task,
            "status": self.status,
            "backend": self.backend,
            "isolate": self.isolate,
            "result": self.result,
            "completedTurns": self.completed_turns,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "model": self.model,
            "history": [dict(message) for message in self.history],
            "parentSessionId": self.parent_session_id,
        }

    @classmethod
    def from_json(cls, raw: Any) -> AgentRecord:
        if not isinstance(raw, dict):
            raise TypeError("agent record must be an object")
        return cls(
            agent_id=str(raw["agentId"]),
            task=str(raw.get("task") or ""),
            status=str(raw.get("status") or "unknown"),
            backend=str(raw.get("backend") or "native"),
            isolate=bool(raw.get("isolate", True)),
            result=str(raw.get("result") or ""),
            completed_turns=int(raw.get("completedTurns") or 0),
            created_at=str(raw.get("createdAt") or ""),
            updated_at=str(raw.get("updatedAt") or ""),
            model=str(raw.get("model") or ""),
            history=tuple(
                {
                    "role": str(item.get("role") or ""),
                    "content": str(item.get("content") or ""),
                }
                for item in (raw.get("history") or ())
                if isinstance(item, dict)
            ),
            parent_session_id=str(raw.get("parentSessionId") or ""),
        )


@dataclass(frozen=True, slots=True)
class JournalRun:
    run_id: str
    workspace: str
    pid: int | None
    host: str
    created_at: str
    updated_at: str
    path: Path
    records: tuple[AgentRecord, ...]
    parent_session_id: str = ""

    def live(self) -> bool:
        """True when the writing process is still alive on this host."""
        if self.pid is None or self.host != socket.gethostname():
            return False
        if os.name == "nt":
            # os.kill(pid, 0) on Windows only reports whether the handle opens.
            try:
                import ctypes

                handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, self.pid)
                if not handle:
                    return False
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            except Exception:  # noqa: BLE001 - liveness is advisory
                return False
        try:
            os.kill(self.pid, 0)
            return True
        except OSError:
            return False

    def record(self, agent_id: str) -> AgentRecord | None:
        return next((item for item in self.records if item.agent_id == agent_id), None)


@dataclass(frozen=True, slots=True)
class SpawnEdge:
    """One durable parent-session -> spawned sub-agent edge."""

    parent_session_id: str
    agent_id: str
    status: str
    run_id: str
    workspace: str
    task: str
    created_at: str
    updated_at: str


class AgentJournal:
    """One run file per parent session; per-agent records are upserted."""

    _write_locks: ClassVar[dict[str, threading.Lock]] = {}
    _registry_lock = threading.Lock()

    def __init__(
        self,
        workspace: str | Path,
        *,
        run_id: str | None = None,
        root: str | Path | None = None,
        parent_session_id: str | None = None,
    ) -> None:
        self.workspace = str(Path(workspace).resolve(strict=False))
        self.run_id = run_id or uuid.uuid4().hex[:16]
        self.parent_session_id = str(parent_session_id or "")
        self.root = (
            Path(root).expanduser().resolve(strict=False)
            if root is not None
            else deepcode_home() / "agents" / "runs"
        )
        self.path = self.root / f"{self.run_id}.json"
        self._created_at = _now()
        self._updated_at = self._created_at
        self._records: dict[str, AgentRecord] = {}
        self._load()
        with self._registry_lock:
            lock = self._write_locks.setdefault(str(self.path), threading.Lock())
        self._lock = lock

    # -- writes ---------------------------------------------------------------

    def record(self, agent: Any, *, created: bool = False) -> AgentRecord:
        """Upsert the snapshot of ``agent`` (a ``SubAgent``-shaped object)."""
        now = _now()
        agent_id = str(agent.id)
        previous = self._records.get(agent_id)
        entry = AgentRecord(
            agent_id=agent_id,
            task=_cut(str(agent.task), _RECORD_TASK_LIMIT),
            status=str(agent.status),
            backend=str(agent.backend),
            isolate=bool(agent.isolate),
            result=_cut(str(agent.result or ""), _RECORD_RESULT_LIMIT),
            completed_turns=int(getattr(agent, "completed_turns", 0) or 0),
            created_at=previous.created_at if previous else self._created_at,
            updated_at=now,
            model=str(getattr(agent, "model", "") or ""),
            history=_history_snapshot(agent),
            parent_session_id=self.parent_session_id,
        )
        self._records[agent_id] = entry
        if len(self._records) > MAX_RECORDS_PER_RUN:
            oldest = min(self._records.values(), key=lambda item: item.created_at)
            self._records.pop(oldest.agent_id, None)
        self._updated_at = now
        self._write()
        if created:
            _prune_runs(self.root, keep=self.path)
        return entry

    def close(self) -> None:
        """No-op: the file is written through; kept for lifecycle symmetry."""
        return

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            with self.path.open(encoding="utf-8") as stream:
                raw = json.load(stream)
            if raw.get("schemaVersion") != AGENT_JOURNAL_SCHEMA_VERSION:
                return
            self._created_at = str(raw.get("createdAt") or self._created_at)
            self._updated_at = str(raw.get("updatedAt") or self._updated_at)
            if not self.parent_session_id:
                self.parent_session_id = str(raw.get("parentSessionId") or "")
            for item in raw.get("agents") or ():
                record = AgentRecord.from_json(item)
                self._records[record.agent_id] = record
        except (OSError, ValueError, KeyError, TypeError):
            # A damaged journal is history we cannot read, not a run failure.
            self._records.clear()

    def _write(self) -> None:
        payload = {
            "schemaVersion": AGENT_JOURNAL_SCHEMA_VERSION,
            "runId": self.run_id,
            "parentSessionId": self.parent_session_id,
            "workspace": self.workspace,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "createdAt": self._created_at,
            "updatedAt": self._updated_at,
            "agents": [
                record.as_json()
                for record in sorted(
                    self._records.values(), key=lambda item: item.created_at
                )
            ],
        }
        encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode()
        ensure_private_directory(self.root)
        with self._lock:
            temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
            descriptor = open_private_file(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            )
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            finally:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass

    # -- reads ----------------------------------------------------------------

    @classmethod
    def list_runs(
        cls,
        *,
        root: str | Path | None = None,
        workspace: str | Path | None = None,
    ) -> tuple[JournalRun, ...]:
        directory = (
            Path(root).expanduser().resolve(strict=False)
            if root is not None
            else deepcode_home() / "agents" / "runs"
        )
        wanted = _normalize_workspace(workspace) if workspace is not None else None
        runs: list[JournalRun] = []
        try:
            candidates: Iterable[Path] = sorted(
                directory.glob("*.json"), key=lambda path: path.stat().st_mtime
            )
        except OSError:
            return ()
        for path in candidates:
            run = _read_run(path)
            if run is None:
                continue
            if wanted is not None and _normalize_workspace(run.workspace) != wanted:
                continue
            runs.append(run)
        runs.sort(key=lambda run: (run.updated_at, run.created_at), reverse=True)
        return tuple(runs)

    @classmethod
    def find_agent(
        cls,
        selector: str,
        *,
        root: str | Path | None = None,
        workspace: str | Path | None = None,
        run_id: str | None = None,
    ) -> tuple[JournalRun, AgentRecord] | None:
        clean = selector.strip()
        for run in cls.list_runs(root=root, workspace=workspace):
            if run_id and not run.run_id.startswith(run_id):
                continue
            record = run.record(clean)
            if record is not None:
                return run, record
        return None

    @classmethod
    def spawn_edges(
        cls,
        *,
        root: str | Path | None = None,
        workspace: str | Path | None = None,
        parent_session_id: str | None = None,
    ) -> tuple[SpawnEdge, ...]:
        """All durable parent-session -> sub-agent spawn edges.

        Built from the per-session journals, so it survives process restarts.
        Runs written before ``parentSessionId`` existed fall back to
        ``run:<runId>`` as the parent key rather than inventing a session id.
        """
        edges: list[SpawnEdge] = []
        for run in cls.list_runs(root=root, workspace=workspace):
            parent_id = run.parent_session_id or f"run:{run.run_id}"
            if parent_session_id is not None and parent_id != parent_session_id:
                continue
            for record in run.records:
                edges.append(
                    SpawnEdge(
                        parent_session_id=parent_id,
                        agent_id=record.agent_id,
                        status=record.status,
                        run_id=run.run_id,
                        workspace=run.workspace,
                        task=_cut(record.task, 240),
                        created_at=record.created_at,
                        updated_at=record.updated_at,
                    )
                )
        edges.sort(key=lambda edge: (edge.created_at, edge.agent_id))
        return tuple(edges)


def _read_run(path: Path) -> JournalRun | None:
    try:
        with path.open(encoding="utf-8") as stream:
            raw = json.load(stream)
        if raw.get("schemaVersion") != AGENT_JOURNAL_SCHEMA_VERSION:
            return None
        records = tuple(
            AgentRecord.from_json(item) for item in (raw.get("agents") or ())
        )
        return JournalRun(
            run_id=str(raw.get("runId") or path.stem),
            workspace=str(raw.get("workspace") or ""),
            pid=int(raw["pid"]) if raw.get("pid") is not None else None,
            host=str(raw.get("host") or ""),
            created_at=str(raw.get("createdAt") or ""),
            updated_at=str(raw.get("updatedAt") or ""),
            path=path,
            records=records,
            parent_session_id=str(raw.get("parentSessionId") or ""),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _normalize_workspace(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve(strict=False)))


def _prune_runs(root: Path, *, keep: Path) -> None:
    """Bound history: newest MAX_JOURNAL_RUNS files, nothing older than 30 days."""
    try:
        files = sorted(
            (path for path in root.glob("*.json") if path != keep),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    cutoff = time.time() - MAX_RUN_AGE_SECONDS
    for index, path in enumerate(files):
        try:
            too_many = index >= MAX_JOURNAL_RUNS - 1
            too_old = path.stat().st_mtime < cutoff
            if too_many or too_old:
                path.unlink()
        except OSError:
            continue


__all__ = [
    "AGENT_JOURNAL_SCHEMA_VERSION",
    "AgentJournal",
    "AgentRecord",
    "JournalRun",
    "SpawnEdge",
]
