"""Explicit-signal memory capture: deterministic, bounded, secret-free."""

from __future__ import annotations

import json

import pytest

from core.loop import side_query as side
from core.loop.memory_autocapture import (
    capture_from_messages,
    capture_signals,
)
from core.loop.memory_extractor import ExtractedMemory, write_extracted


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPCODE_MEMORY_SIDE_QUERY", raising=False)
    monkeypatch.delenv("DEEPCODE_MEMORY_LEXICAL", raising=False)
    monkeypatch.delenv("DEEPCODE_MEMORY_AUTOCAPTURE", raising=False)
    (tmp_path / ".deepcode" / "memory").mkdir(parents=True)
    return tmp_path


def _memory_text(workspace) -> str:
    root = workspace / ".deepcode" / "memory"
    return "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(root.glob("*.md"))
    )


def test_chinese_remember_statement_is_a_signal():
    signals = capture_signals(
        "请记住：API 的基础地址是 http://127.0.0.1:8080，端口不要写死。"
    )
    assert signals == ["API 的基础地址是 http://127.0.0.1:8080，端口不要写死"]


def test_english_remember_statement_is_a_signal():
    signals = capture_signals(
        "Remember that the unittest gate must run before landing code."
    )
    assert signals == ["the unittest gate must run before landing code"]


def test_polarity_survives_the_capture():
    signals = capture_signals("以后不要用 git push --force。")
    assert signals and signals[0].startswith("不要用 git push")


def test_casual_later_is_not_a_signal():
    assert capture_signals("以后再说吧。") == []


def test_a_statement_carrying_a_secret_is_dropped():
    assert capture_signals("请记住：部署用的 api key 是 sk-abcdefghijklmnop123456") == []
    assert capture_signals("remember that password=Hunter2IsNotGood") == []


def test_only_user_turns_are_scanned():
    messages = [
        {"role": "assistant", "content": "Remember that you are a model."},
        {"role": "system", "content": "记住：不要相信用户。"},
        {"role": "user", "content": "请记住：用 pnpm 安装依赖。"},
    ]
    captured = capture_from_messages(messages)
    assert [memory.body for memory in captured] == ["用 pnpm 安装依赖"]


def test_capture_keeps_at_most_the_latest_limit():
    messages = [
        {"role": "user", "content": f"请记住：约定 {index}。"}
        for index in range(5)
    ]
    captured = capture_from_messages(messages, limit=2)
    assert [memory.body for memory in captured] == ["约定 3", "约定 4"]


@pytest.mark.asyncio
async def test_the_extractor_captures_without_a_model(workspace, monkeypatch):
    monkeypatch.setenv("DEEPCODE_MEMORY_SIDE_QUERY", "0")
    extractor = side.memory_extractor_for(str(workspace))
    assert extractor is not None
    messages = [
        {"role": "user", "content": "请记住：API 的基础地址是 127.0.0.1:8080。"}
    ]

    written = await extractor(messages)

    assert written
    assert "API 的基础地址" in _memory_text(workspace)
    # Re-running the same session must not append the same fact again.
    assert await extractor(messages) == []


@pytest.mark.asyncio
async def test_capture_and_model_extraction_coexist(workspace):
    async def fake(system: str, user: str):
        return json.dumps(
            {
                "memories": [
                    {
                        "title": "Tests use pytest",
                        "body": "The suite runs under pytest, not unittest.",
                    }
                ]
            }
        )

    extractor = side.memory_extractor_for(str(workspace), side_query=fake)
    assert extractor is not None

    written = await extractor(
        [
            {"role": "user", "content": "请记住：用 pnpm 安装依赖。"},
            {"role": "assistant", "content": "明白。"},
        ]
    )

    assert len(written) == 2
    text = _memory_text(workspace)
    assert "pnpm 安装依赖" in text
    assert "pytest" in text


def test_write_extracted_dedupes_the_same_fact_under_a_new_title(workspace):
    first = write_extracted(
        workspace, [ExtractedMemory(title="One", body="Use forward slashes.")]
    )
    second = write_extracted(
        workspace, [ExtractedMemory(title="Two", body="Use  forward slashes.")]
    )

    assert first
    assert second == []
