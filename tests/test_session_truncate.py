"""Canonical transcript rewinds keep the metadata header and cut the tail."""

from __future__ import annotations

from core.sessions.store import SessionStore


def test_truncate_history_keeps_prefix_and_metadata(tmp_path):
    store = SessionStore(tmp_path / "sessions")
    try:
        session = store.create_session(title="rewind test")
        store.append_message(session.session_id, "user", "one")
        store.append_message(session.session_id, "assistant", "a1")
        store.append_message(session.session_id, "user", "two")
        store.append_message(session.session_id, "assistant", "a2")

        assert store.truncate_history(session.session_id, 2) is True

        reloaded = store.get_session(session.session_id)
        assert reloaded is not None
        assert reloaded.title == "rewind test"
        assert [message.content for message in reloaded.messages] == ["one", "a1"]
    finally:
        store.close()


def test_truncate_history_missing_session(tmp_path):
    store = SessionStore(tmp_path / "sessions")
    try:
        assert store.truncate_history("does-not-exist", 0) is False
    finally:
        store.close()
