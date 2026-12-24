"""Claude Code runtime settings: retention (``cleanupPeriodDays``) + attribution.

DEEPCODE reads two top-level Claude keys outside the permission layer:

* ``cleanupPeriodDays`` — prune transcripts whose last activity is older than
  N days. DEEPCODE has no implicit 30-day default; only an explicit positive
  value deletes anything, and ``0`` means keep forever (Claude's own meaning).
* ``includeCoAuthoredBy`` — only ``true`` adds the commit-trailer instruction.

Both follow the usual discovery/trust rules: the user file always loads,
project files only for a trusted workspace, later files win.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.claude_settings import load_claude_runtime_settings
from core.sessions import SessionStore
from core.sessions.retention import (
    parse_session_timestamp,
    prune_expired_sessions,
)


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


# ---- loading ---------------------------------------------------------------


def test_runtime_keys_follow_trust_and_file_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "claude-home"
    workspace = tmp_path / "project"
    _write(
        home / "settings.json",
        {"cleanupPeriodDays": 30, "includeCoAuthoredBy": True},
    )
    _write(workspace / ".claude" / "settings.json", {"cleanupPeriodDays": 7})
    _write(
        workspace / ".claude" / "settings.local.json",
        {"cleanupPeriodDays": 3, "includeCoAuthoredBy": False},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))

    untrusted = load_claude_runtime_settings(str(workspace), project_trusted=False)
    assert untrusted.cleanup_period_days == 30
    assert untrusted.include_co_authored_by is True

    trusted = load_claude_runtime_settings(str(workspace), project_trusted=True)
    assert trusted.cleanup_period_days == 3
    assert trusted.include_co_authored_by is False
    assert len(trusted.sources) == 3


def test_zero_days_is_keep_forever_and_malformed_values_are_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "claude-home"
    home.mkdir()
    _write(
        home / "settings.json",
        {
            "cleanupPeriodDays": 0,
            # ``true`` is an int subclass in Python; it is not a day count.
            "includeCoAuthoredBy": "yes",
        },
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    loaded = load_claude_runtime_settings(str(tmp_path), project_trusted=True)
    assert loaded.cleanup_period_days == 0
    assert loaded.include_co_authored_by is None

    _write(home / "settings.json", {"cleanupPeriodDays": -5})
    assert (
        load_claude_runtime_settings(str(tmp_path), project_trusted=True)
        .cleanup_period_days
        is None
    )


def test_commit_attribution_instruction_only_for_explicit_true() -> None:
    from core.harness.claude_settings import ClaudeRuntimeSettings

    enabled = ClaudeRuntimeSettings(include_co_authored_by=True)
    instruction = enabled.commit_attribution_instruction()
    assert instruction is not None
    assert "Co-Authored-By: DEEPCODE" in instruction

    assert ClaudeRuntimeSettings(include_co_authored_by=False).commit_attribution_instruction() is None
    assert ClaudeRuntimeSettings().commit_attribution_instruction() is None


# ---- pruning ---------------------------------------------------------------


def _store(tmp_path: Path) -> SessionStore:
    return SessionStore(tmp_path / "sessions")


def test_prune_deletes_only_sessions_older_than_cutoff(tmp_path: Path) -> None:
    store = _store(tmp_path)
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    old = store.create_session(
        title="old",
        created_at="2026-11-01T00:00:00+00:00",
        updated_at="2026-11-01T00:00:00+00:00",
    )
    fresh = store.create_session(
        title="fresh",
        created_at="2026-12-04T00:00:00+00:00",
        updated_at="2026-12-04T00:00:00+00:00",
    )

    assert prune_expired_sessions(store, 7, now=now) == 1
    assert store.get_session(old.session_id) is None
    assert store.get_session(fresh.session_id) is not None


def test_zero_days_and_malformed_timestamps_never_delete(tmp_path: Path) -> None:
    store = _store(tmp_path)
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    store.create_session(
        title="ancient",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )
    malformed = store.create_session(
        title="bad-clock",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="not-a-date",
    )

    assert prune_expired_sessions(store, 0, now=now) == 0
    assert prune_expired_sessions(store, 7, now=now) == 1  # ancient deleted
    assert store.get_session(malformed.session_id) is not None


def test_a_live_session_is_skipped_until_its_lease_is_released(tmp_path: Path) -> None:
    store = _store(tmp_path)
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    old = store.create_session(
        title="old",
        created_at="2026-11-01T00:00:00+00:00",
        updated_at="2026-11-01T00:00:00+00:00",
    )

    lease = store.acquire_deletion_lease(old.session_id)
    assert lease is not None
    try:
        assert prune_expired_sessions(store, 7, now=now) == 0
        assert store.get_session(old.session_id) is not None
    finally:
        lease.close()

    assert prune_expired_sessions(store, 7, now=now) == 1
    assert store.get_session(old.session_id) is None


def test_a_refusing_deleter_is_counted_as_kept(tmp_path: Path) -> None:
    store = _store(tmp_path)
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    old = store.create_session(
        title="old",
        created_at="2026-11-01T00:00:00+00:00",
        updated_at="2026-11-01T00:00:00+00:00",
    )

    def refuse(_session_id: str) -> None:
        raise RuntimeError("in use")

    assert prune_expired_sessions(store, 7, deleter=refuse, now=now) == 0
    assert store.get_session(old.session_id) is not None


def test_timestamp_parser_accepts_z_and_offset_forms() -> None:
    moment = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    assert parse_session_timestamp("2026-12-01T08:00:00Z") == moment
    assert parse_session_timestamp("2026-12-01T08:00:00+00:00") == moment
    assert parse_session_timestamp("2026-12-01T16:00:00+08:00") == moment
    assert parse_session_timestamp("") is None
    assert parse_session_timestamp("yesterday-ish") is None


def test_cutoff_boundary_keeps_a_session_at_exactly_n_days(tmp_path: Path) -> None:
    store = _store(tmp_path)
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    at_cutoff = (now - timedelta(days=7)).isoformat()
    session = store.create_session(
        title="boundary",
        created_at=at_cutoff,
        updated_at=at_cutoff,
    )
    assert prune_expired_sessions(store, 7, now=now) == 0
    assert store.get_session(session.session_id) is not None
