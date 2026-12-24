"""Tests for the DEEPCODE_CORE_MEMORY master switch."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.memory import (
    core_memory_enabled,
    system_preamble,
    write_compaction_summary,
)
from core.loop import side_query as side


def _workspace(tmp_path):
    ws = tmp_path / "repo"
    mem = ws / ".deepcode" / "memory"
    mem.mkdir(parents=True)
    (ws / "AGENTS.md").write_text("Always use tabs.", encoding="utf-8")
    (mem / "MEMORY.md").write_text(
        "- [Topic](topic.md) — a durable fact\n", encoding="utf-8"
    )
    return ws


def test_switch_defaults_on_and_accepts_falsy_values(monkeypatch):
    monkeypatch.delenv("DEEPCODE_CORE_MEMORY", raising=False)
    assert core_memory_enabled() is True
    for value in ("0", "off", "false", "no"):
        monkeypatch.setenv("DEEPCODE_CORE_MEMORY", value)
        assert core_memory_enabled() is False


def test_preamble_omits_memory_layer_when_retired(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    monkeypatch.delenv("DEEPCODE_CORE_MEMORY", raising=False)
    assert "Memory (from" in system_preamble(ws, home=tmp_path)

    monkeypatch.setenv("DEEPCODE_CORE_MEMORY", "0")
    retired = system_preamble(ws, home=tmp_path)
    assert "Always use tabs." in retired  # instructions stay
    assert "Memory (from" not in retired
    assert "You have a `memory` tool" not in retired


def test_side_query_hooks_return_none_when_retired(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    monkeypatch.delenv("DEEPCODE_MEMORY_SIDE_QUERY", raising=False)
    monkeypatch.delenv("DEEPCODE_MEMORY_LEXICAL", raising=False)
    monkeypatch.delenv("DEEPCODE_MEMORY_AUTOCAPTURE", raising=False)
    monkeypatch.setenv("DEEPCODE_CORE_MEMORY", "0")
    assert side.memory_selector_for(ws) is None
    assert side.memory_extractor_for(ws) is None


def test_compaction_summary_is_not_written_when_retired(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    monkeypatch.delenv("DEEPCODE_COMPACTION_MEMORY", raising=False)
    monkeypatch.setenv("DEEPCODE_CORE_MEMORY", "0")
    write_compaction_summary(ws, "summary text")
    assert not (ws / ".deepcode" / "memory" / "compactions.md").exists()
