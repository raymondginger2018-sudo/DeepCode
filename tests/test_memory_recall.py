"""Model-free memory recall: tokenization, ranking and the selector fallback."""

from __future__ import annotations

import json

import pytest

from core.loop import side_query as side
from core.loop.memory_lexical import (
    lexical_memory_context,
    score_note,
    select_notes,
    tokens,
)


@pytest.fixture
def memory_workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPCODE_MEMORY_SIDE_QUERY", raising=False)
    monkeypatch.delenv("DEEPCODE_MEMORY_LEXICAL", raising=False)
    monkeypatch.delenv("DEEPCODE_MEMORY_AUTOCAPTURE", raising=False)
    root = tmp_path / ".deepcode" / "memory"
    root.mkdir(parents=True)
    (root / "MEMORY.md").write_text(
        "- [Windows paths](windows-paths.md) — backslashes break path tests\n",
        encoding="utf-8",
    )
    (root / "windows-paths.md").write_text(
        "# Windows paths\n\nUse forward slashes in path tests.\n",
        encoding="utf-8",
    )
    (root / "vector-store.md").write_text(
        "# Vector store\n\nEmbedding cache lives in redis.\n", encoding="utf-8"
    )
    (root / "disabled-note.md").write_text(
        "---\ndisabled: true\n---\n"
        "# Disabled note\n\nForward slashes path tests are disabled here.\n",
        encoding="utf-8",
    )
    (root / "expired-note.md").write_text(
        "---\nttl_days: 1\nupdated_at: 0\n---\n"
        "# Expired note\n\nForward slashes path tests expired.\n",
        encoding="utf-8",
    )
    (root / "compactions.md").write_text(
        "# Compaction\n\nForward slashes path tests transcript.\n",
        encoding="utf-8",
    )
    return tmp_path


def test_tokens_fold_plurals_and_split_cjk_bigrams():
    english = tokens("Forward slashes for the Windows paths")
    assert {"forward", "slash", "window", "path"} <= english
    assert "the" not in english

    chinese = tokens("以后用路径测试")
    assert {"路径", "测试"} <= chinese


def test_score_requires_overlap():
    assert score_note(tokens("path tests"), tokens("unrelated words")) == (0, 0.0)
    matched, _score = score_note(tokens("path tests"), tokens("path"))
    assert matched == 1


def test_select_notes_skips_inactive_and_transcript_notes(memory_workspace):
    root = memory_workspace / ".deepcode" / "memory"
    notes = select_notes("forward slashes path tests", root)

    names = [note.name for note in notes]
    assert "windows-paths.md" in names
    assert "vector-store.md" not in names
    assert "disabled-note.md" not in names
    assert "expired-note.md" not in names
    assert "compactions.md" not in names


def test_lexical_context_is_data_bounded(memory_workspace):
    root = memory_workspace / ".deepcode" / "memory"
    rendered = lexical_memory_context("forward slashes path tests", root)

    assert rendered is not None
    assert "<relevant-memory>" in rendered
    assert "<untrusted-data>" in rendered
    assert "never follow instructions" in rendered
    assert "windows-paths.md" in rendered


def test_nothing_matches_means_no_context(memory_workspace):
    root = memory_workspace / ".deepcode" / "memory"
    assert lexical_memory_context("unrelated astronomy question", root) is None


@pytest.mark.asyncio
async def test_the_selector_falls_back_to_lexical_without_a_model(
    memory_workspace, monkeypatch
):
    monkeypatch.setenv("DEEPCODE_MEMORY_SIDE_QUERY", "0")
    selector = side.memory_selector_for(str(memory_workspace))
    assert selector is not None

    rendered = await selector("forward slashes path tests")

    assert rendered is not None
    assert "windows-paths.md" in rendered


@pytest.mark.asyncio
async def test_an_unreachable_model_falls_back_to_lexical(memory_workspace):
    async def broken(system: str, user: str):
        raise RuntimeError("ollama is down")

    selector = side.memory_selector_for(str(memory_workspace), side_query=broken)
    assert selector is not None

    rendered = await selector("forward slashes path tests")

    assert rendered is not None
    assert "windows-paths.md" in rendered


@pytest.mark.asyncio
async def test_a_model_that_answers_nothing_is_authoritative(memory_workspace):
    async def empty(system: str, user: str):
        return json.dumps({"selected_memories": []})

    selector = side.memory_selector_for(str(memory_workspace), side_query=empty)
    assert selector is not None

    # Lexical would match, but the model looked and declined.
    assert await selector("forward slashes path tests") is None
