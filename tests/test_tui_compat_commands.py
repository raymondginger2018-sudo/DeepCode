"""`/status`, `/doctor` and `/export` in the Python TUI command registry."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from cli.tui import commands
from core.sessions.models import Session, SessionMessage


class _Skills:
    def __init__(self, count: int = 2) -> None:
        self._count = count

    def list(self, project_id: str):  # noqa: ANN001 - stub
        return SimpleNamespace(skills=[SimpleNamespace(id=f"s{i}") for i in range(self._count)])


class _Store:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_session(self, session_id: str) -> Session:
        return self._session


class _Client:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.execution_profile = SimpleNamespace(model_id="deepseek-v4-flash")
        self.project = SimpleNamespace(id="project-1")
        self.skills = _Skills()


class _App:
    def __init__(self, workspace: Path, session: Session) -> None:
        self.workspace = str(workspace)
        self.model = "deepseek-v4-flash"
        self.thread_client = _Client(session.session_id)
        self.bridge = SimpleNamespace(store=_Store(session))

    @property
    def requested_reasoning_effort(self) -> str:
        return "auto"

    def _access_label(self) -> str:
        return "ask"

    def _context_usage_label(self) -> str:
        return "ctx 8k/64k"


def _session() -> Session:
    session = Session(session_id="sess-1234567890", title="Demo")
    session.messages = [
        SessionMessage(role="user", content="hello"),
        SessionMessage(role="assistant", content="hi there"),
        SessionMessage(
            role="system",
            content="context note",
            metadata={"_type": "context_note"},
        ),
    ]
    return session


def test_registry_exposes_compat_commands():
    for name in ("help", "status", "doctor", "clear", "export"):
        assert name in commands.REGISTRY


def test_status_reports_session_facts(tmp_path):
    app = _App(tmp_path, _session())
    text = asyncio.run(commands.REGISTRY["status"].handler(app, ""))
    assert "sess-1234567890" in text
    assert "deepseek-v4-flash" in text
    assert "ctx 8k/64k" in text
    assert "ask" in text


def test_doctor_reports_workspace_and_skills(tmp_path):
    app = _App(tmp_path, _session())
    text = asyncio.run(commands.REGISTRY["doctor"].handler(app, ""))
    assert "writable" in text
    assert "2 discovered" in text
    assert "All checks passed." in text


def test_doctor_flags_missing_workspace(tmp_path):
    app = _App(tmp_path / "missing", _session())
    text = asyncio.run(commands.REGISTRY["doctor"].handler(app, ""))
    assert "Warnings (1)" in text
    assert "missing or read-only" in text


def test_export_writes_visible_messages_only(tmp_path):
    app = _App(tmp_path, _session())
    text = asyncio.run(commands.REGISTRY["export"].handler(app, ""))
    assert text.startswith("exported 2 messages to ")
    target = Path(text.split(" to ", 1)[1])
    body = target.read_text(encoding="utf-8")
    assert "## user" in body
    assert "## assistant" in body
    assert "context note" not in body
    assert "- Title: Demo" in body
