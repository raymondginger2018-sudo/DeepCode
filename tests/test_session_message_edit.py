from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from core.application import DeepCodeApplication
from core.application.errors import InvalidArgumentError
from core.domain.item import ItemKind
from core.domain.project import TrustState
from core.domain.turn import TurnStatus
from core.events import AgentMessage, Event, TaskComplete, TurnStarted
from core.sessions import SessionStore


class _ImmediateSession:
    def __init__(self) -> None:
        self.history: list[dict[str, Any]] = []

    def load_history(self, messages) -> None:
        self.history = list(messages)

    async def run_stream(self, operation):
        self.history.append({"role": "user", "content": operation.text})
        yield Event("1", TurnStarted())
        yield Event("2", AgentMessage("done"))
        yield Event("3", TaskComplete("done", "completed"))
        self.history.append({"role": "assistant", "content": "done"})

    async def aclose(self) -> None:
        return None


class _ImmediateFactory:
    def create(self, *, workspace, model, approval_callback):
        return _ImmediateSession()


def _wait_for_turn(application: DeepCodeApplication, turn_id: str) -> Any:
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        snapshot = application.turns.read(turn_id)
        if snapshot.turn.status is TurnStatus.COMPLETED:
            return snapshot
        time.sleep(0.01)
    raise AssertionError(f"turn did not complete: {application.turns.read(turn_id).turn}")


def _transcript_lines(sessions: SessionStore, thread_id: str) -> list[dict[str, Any]]:
    path = Path(sessions._session_jsonl(thread_id))
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_store_rewrites_only_the_matching_assistant_record(tmp_path: Path) -> None:
    sessions = SessionStore(tmp_path / "sessions")
    session = sessions.create_session(title="Edit history")
    sessions.append_message(session.session_id, "user", "first question", metadata={"turnId": "t1"})
    sessions.append_message(session.session_id, "assistant", "first answer", metadata={"turnId": "t1"})
    sessions.append_message(session.session_id, "user", "second question", metadata={"turnId": "t2"})
    sessions.append_message(session.session_id, "assistant", "second answer", metadata={"turnId": "t2"})

    assert sessions.edit_message_content(
        session.session_id,
        turn_id="t1",
        role="assistant",
        content="edited answer",
        previous_content="first answer",
    )

    stored = sessions.get_session(session.session_id)
    assert stored is not None
    assert [message.content for message in stored.messages] == [
        "first question",
        "edited answer",
        "second question",
        "second answer",
    ]

    lines = _transcript_lines(sessions, session.session_id)
    assert lines[0]["_type"] == "metadata"
    assert lines[0]["session_id"] == session.session_id
    edited = [line for line in lines[1:] if line.get("content") == "edited answer"]
    assert len(edited) == 1
    assert edited[0]["role"] == "assistant"
    assert edited[0]["metadata"]["turnId"] == "t1"


def test_store_edit_returns_false_without_a_matching_record(tmp_path: Path) -> None:
    sessions = SessionStore(tmp_path / "sessions")
    session = sessions.create_session(title="No match")
    sessions.append_message(session.session_id, "assistant", "only answer", metadata={"turnId": "t1"})

    assert not sessions.edit_message_content(
        "missing-session",
        turn_id="t1",
        role="assistant",
        content="x",
    )
    assert not sessions.edit_message_content(
        session.session_id,
        turn_id="unknown-turn",
        role="assistant",
        content="x",
    )
    assert not sessions.edit_message_content(
        session.session_id,
        turn_id="t1",
        role="user",
        content="x",
    )
    stored = sessions.get_session(session.session_id)
    assert stored is not None
    assert stored.messages[0].content == "only answer"


def test_edit_message_updates_item_and_canonical_transcript(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SessionStore(tmp_path / "sessions")
    application = DeepCodeApplication.open(
        tmp_path / "state.sqlite3",
        session_factory=_ImmediateFactory(),
        session_store=sessions,
    )
    project = application.projects.add(str(workspace), trust_state=TrustState.TRUSTED)
    thread = application.threads.start(project.id, title="Editable")
    try:
        submitted = application.turns.start(thread.id, prompt="say done")
        snapshot = _wait_for_turn(application, submitted.turn.id)
        assistant = next(
            item for item in snapshot.items if item.kind is ItemKind.ASSISTANT_MESSAGE
        )
        assert assistant.payload["text"] == "done"

        result = application.turns.edit_message(thread.id, assistant.id, "revised answer")

        assert result["item"]["payload"]["text"] == "revised answer"
        refreshed = application.turns.read(submitted.turn.id)
        edited = next(
            item for item in refreshed.items if item.kind is ItemKind.ASSISTANT_MESSAGE
        )
        assert edited.payload["text"] == "revised answer"
        stored = sessions.get_session(thread.id)
        assert stored is not None
        assistant_messages = [m for m in stored.messages if m.role == "assistant"]
        assert [m.content for m in assistant_messages] == ["revised answer"]
    finally:
        application.close()


def test_edit_message_rejects_user_messages_and_unknown_items(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace-guarded"
    workspace.mkdir()
    sessions = SessionStore(tmp_path / "sessions-guarded")
    application = DeepCodeApplication.open(
        tmp_path / "state-guarded.sqlite3",
        session_factory=_ImmediateFactory(),
        session_store=sessions,
    )
    project = application.projects.add(str(workspace), trust_state=TrustState.TRUSTED)
    thread = application.threads.start(project.id, title="Guarded")
    try:
        submitted = application.turns.start(thread.id, prompt="say done")
        snapshot = _wait_for_turn(application, submitted.turn.id)
        user = next(item for item in snapshot.items if item.kind is ItemKind.USER_MESSAGE)

        with pytest.raises(InvalidArgumentError, match="assistant"):
            application.turns.edit_message(thread.id, user.id, "rewrite the prompt")
        with pytest.raises(InvalidArgumentError, match="not found"):
            application.turns.edit_message(thread.id, "item_does_not_exist", "x")
    finally:
        application.close()
