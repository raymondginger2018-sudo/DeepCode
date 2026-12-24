"""Process containment: parent-death signal is opt-in and platform-gated."""

from __future__ import annotations

import os
import sys

from core.agent_runtime.processes import parent_death_kwargs, subprocess_group_kwargs


def test_parent_death_signal_is_off_by_default(monkeypatch):
    monkeypatch.delenv("DEEPCODE_PARENT_DEATH_SIGNAL", raising=False)
    assert parent_death_kwargs() == {}


def test_parent_death_signal_follows_the_opt_in_only_on_linux(monkeypatch):
    monkeypatch.setenv("DEEPCODE_PARENT_DEATH_SIGNAL", "1")
    kwargs = parent_death_kwargs()
    if os.name == "nt" or not sys.platform.startswith("linux"):
        assert kwargs == {}
    else:
        assert "preexec_fn" in kwargs


def test_group_kwargs_never_lose_process_group_isolation(monkeypatch):
    monkeypatch.delenv("DEEPCODE_PARENT_DEATH_SIGNAL", raising=False)
    kwargs = subprocess_group_kwargs()
    if os.name == "nt":
        assert "creationflags" in kwargs
    else:
        assert kwargs.get("start_new_session") is True
