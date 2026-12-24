"""Rewind restores code and transcript together (P2)."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import core.application.turn_service as turn_service
from core.application.turn_service import TurnService


class _Connection:
    def execute(self, *_args, **_kwargs):
        return self

    def fetchone(self):
        return ("item-user-1",)


class _Database:
    @contextmanager
    def read(self):
        yield _Connection()


class _ThreadRepository:
    def __init__(self, _connection):
        pass

    def get(self, _thread_id):
        return SimpleNamespace(workspace_path="/workspace")


def _service(monkeypatch) -> TurnService:
    service = object.__new__(TurnService)
    service.database = _Database()
    service.active_for_thread = lambda _thread_id: None
    service.truncate_context = lambda _thread_id, _item_id: {
        "removedTurns": 1,
        "keptMessages": 3,
    }
    monkeypatch.setattr(turn_service, "ThreadRepository", _ThreadRepository)

    from core.harness import checkpoints

    monkeypatch.setattr(checkpoints, "manifest_paths", lambda *_a: ["/workspace/a.py"])
    monkeypatch.setattr(checkpoints, "capture_for", lambda *_a: (lambda _p: None))
    monkeypatch.setattr(checkpoints, "restore", lambda *_a: 1)
    return service


def test_rewind_restores_code_and_truncates_the_transcript(monkeypatch):
    service = _service(monkeypatch)
    result = service.rewind_to_checkpoint("thread-1", "turn_1")

    assert result["restored"] == 1
    assert result["removedTurns"] == 1
    assert result["keptMessages"] == 3
    assert result["partial"] is False
    assert result["safetySnapshot"].startswith("rewind_safety_")


def test_rewind_safety_snapshots_are_unique_within_one_second(monkeypatch):
    service = _service(monkeypatch)
    monkeypatch.setattr(turn_service.time, "time", lambda: 1_700_000_000.0)

    first = service.rewind_to_checkpoint("thread-1", "turn_1")["safetySnapshot"]
    second = service.rewind_to_checkpoint("thread-1", "turn_1")["safetySnapshot"]

    assert first != second
    assert first.startswith("rewind_safety_1700000000_")
    assert second.startswith("rewind_safety_1700000000_")


def test_rewind_reports_a_partial_result_when_truncation_fails(monkeypatch):
    service = _service(monkeypatch)

    def boom(_thread_id, _item_id):
        raise RuntimeError("database locked")

    service.truncate_context = boom
    result = service.rewind_to_checkpoint("thread-1", "turn_1")

    assert result["restored"] == 1
    assert result["partial"] is True
    assert "database locked" in result["error"]
    assert result["safetySnapshot"].startswith("rewind_safety_")
