"""Long-session compaction integration tests (multi-turn AgentSession).

These drive a real :class:`AgentSession` over many turns with a scripted
provider and assert the 2.1.353 auto-compaction ladder keeps the resident
history bounded without thrashing, preserves the stable/dynamic system-prompt
cache layout, and compacts a resumed long history on the first turn.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from core.agent_runtime.auto_compact_window import ENV_AUTO_COMPACT_WINDOW
from core.agent_runtime.compaction import SUMMARIZATION_PROMPT
from core.agent_runtime.idle_compaction import IdleCompactionSettings
from core.agent_runtime.tools.registry import ToolRegistry
from core.events import AgentSession, UserInput
from core.providers.base import LLMResponse

SYSTEM_PROMPT = [
    {"type": "text", "text": "STABLE SYSTEM PREFIX", "cacheHint": "stable"},
    {"type": "text", "text": "DYNAMIC WORKSPACE PREAMBLE", "cacheHint": "dynamic"},
]
SUMMARY_MARKER = "HANDOFF-LONG-SESSION"
OLD_MARKER = "TURN-MARKER-0"


def _text_chars(messages: list[dict[str, Any]]) -> int:
    return sum(len(str(m.get("content") or "")) for m in messages)


class _LongSessionProvider:
    """Scripted provider: long answers each turn, short handoff on summary."""

    def __init__(self, reply_chars: int = 30_000) -> None:
        self.reply_chars = reply_chars
        self.main_calls = 0
        self.summary_calls = 0
        self.requests: list[dict[str, Any]] = []

    def get_default_model(self) -> str:
        return "deepseek-v4-flash"

    def estimate_prompt_tokens(
        self, messages: list[dict[str, Any]], tools: Any, model: Any
    ) -> tuple[int, str]:
        chars = _text_chars(messages) + len(
            json.dumps(tools or [], ensure_ascii=False, default=str)
        )
        return max(1, chars // 4), "scripted"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        messages = list(kwargs.get("messages") or [])
        last = messages[-1] if messages else {}
        last_text = str(last.get("content") or "")
        system = (
            messages[0] if messages and messages[0].get("role") == "system" else None
        )
        record = {
            "chars": _text_chars(messages),
            "n_messages": len(messages),
            "roles": [m.get("role") for m in messages],
            "system": system,
            "has_old_marker": any(
                OLD_MARKER in str(m.get("content") or "") for m in messages
            ),
            "has_summary_marker": any(
                SUMMARY_MARKER in str(m.get("content") or "") for m in messages
            ),
            # Bulk early assistant replies should be replaced by the compacted
            # summary; the OLD_MARKER user text legitimately survives inside
            # the "Earlier messages from the user" annex.
            "has_early_reply": any(
                "ASSISTANT-REPLY-1 " in str(m.get("content") or "") for m in messages
            ),
            "last_user": last_text[:200],
        }
        prompt_tokens = max(1, record["chars"] // 4)
        if SUMMARIZATION_PROMPT in last_text:
            self.summary_calls += 1
            record["kind"] = "summary"
            self.requests.append(record)
            return LLMResponse(
                content=f"{SUMMARY_MARKER}: milestones preserved verbatim",
                finish_reason="stop",
                usage={
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": 20,
                    "total_tokens": prompt_tokens + 20,
                },
            )
        self.main_calls += 1
        record["kind"] = "main"
        self.requests.append(record)
        content = f"ASSISTANT-REPLY-{self.main_calls} " + ("d" * self.reply_chars)
        return LLMResponse(
            content=content,
            finish_reason="stop",
            usage={
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 20,
                "total_tokens": prompt_tokens + 20,
            },
        )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        ENV_AUTO_COMPACT_WINDOW,
        "DEEPCODE_CONTEXT_WINDOW",
        "CLAUDE_CODE_IDLE_THRESHOLD_MINUTES",
        "CLAUDE_CODE_IDLE_TOKEN_THRESHOLD",
        "CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS",
    ):
        monkeypatch.delenv(name, raising=False)


async def _run_turn(session: AgentSession, text: str) -> list[Any]:
    return [ev async for ev in session.run_stream(UserInput(text=text))]


def test_long_multi_turn_session_auto_compacts_and_stays_bounded() -> None:
    provider = _LongSessionProvider()
    session = AgentSession(
        provider,
        ToolRegistry(),
        model="deepseek-v4-flash",
        system_prompt=SYSTEM_PROMPT,
        context_window_tokens=1_000_000,
        auto_compact_window=100_000,
        microcompact=False,
        # Isolate auto-compaction from idle/resume compaction for this test.
        idle_compaction_settings=IdleCompactionSettings(
            idle_compaction=False, precompute_compaction_enabled=False
        ),
    )
    turns = 16

    async def drive() -> list[list[Any]]:
        return [
            await _run_turn(
                session, f"{OLD_MARKER if i == 0 else f'TURN-MARKER-{i}'} step {i}"
            )
            for i in range(turns)
        ]

    events_per_turn = asyncio.run(drive())

    # Every turn finished cleanly.
    for events in events_per_turn:
        assert events[-1].msg.type == "task_complete"
        assert events[-1].msg.stop_reason == "completed"

    # A summary round-trip fired at least once and did not thrash.
    assert provider.summary_calls >= 1
    assert provider.summary_calls <= 3
    assert provider.main_calls == turns

    main_requests = [r for r in provider.requests if r["kind"] == "main"]
    summary_requests = [r for r in provider.requests if r["kind"] == "summary"]
    assert summary_requests, "expected a compaction summary request"
    # The summary round-trip priced a large pre-compaction view (~80K+ tokens).
    assert summary_requests[0]["chars"] > 150_000
    assert "CONTEXT CHECKPOINT COMPACTION" in summary_requests[0]["last_user"]

    # The last main request is bounded, carries the summary, has dropped the
    # early bulk assistant replies, and keeps the newest user turn.
    final = main_requests[-1]
    assert final["chars"] < 200_000
    assert final["has_summary_marker"] is True
    assert final["has_early_reply"] is False
    assert f"TURN-MARKER-{turns - 1}" in final["last_user"]

    # The resident history never blew past the next compaction threshold
    # (82,904 tokens ≈ 331K chars) while the 100K-token window is in force.
    assert max(r["chars"] for r in main_requests) < 450_000
    assert _text_chars(session.history) < 300_000

    # The stable/dynamic system prompt list is preserved byte-for-byte on
    # every request (prefix cache layout stays intact through compaction).
    for r in provider.requests:
        assert r["system"] is not None
        assert r["system"]["content"] == SYSTEM_PROMPT


def test_resumed_long_session_compacts_on_first_turn() -> None:
    provider = _LongSessionProvider(reply_chars=1_000)
    history: list[dict[str, Any]] = []
    filler = "earlier work item " * 1_000  # 18K chars per message
    for i in range(12):
        history.append({"role": "user", "content": f"earlier question {i} {filler}"})
        history.append({"role": "assistant", "content": f"earlier answer {i} {filler}"})
    # ~432K chars ≈ 108K tokens > idle_token_threshold 100K, and > the
    # 100K-window auto-compact threshold (82,904 tokens).
    before_chars = _text_chars(history)

    session = AgentSession(
        provider,
        ToolRegistry(),
        model="deepseek-v4-flash",
        system_prompt=SYSTEM_PROMPT,
        context_window_tokens=1_000_000,
        auto_compact_window=100_000,
        microcompact=False,
        idle_compaction_settings=IdleCompactionSettings(
            idle_minutes=75,
            idle_token_threshold=100_000,
            min_tokens=0,
            precompute_compaction_enabled=False,
        ),
    )
    session.load_history(history)

    events = asyncio.run(_run_turn(session, "RESUME-NEWEST-QUESTION continue the plan"))

    assert events[-1].msg.type == "task_complete"
    assert events[-1].msg.stop_reason == "completed"
    assert provider.summary_calls >= 1
    assert provider.main_calls == 1

    main = [r for r in provider.requests if r["kind"] == "main"][-1]
    assert main["has_summary_marker"] is True
    assert main["chars"] < before_chars // 2
    assert _text_chars(session.history) < before_chars // 2
    joined = " ".join(str(m.get("content") or "") for m in session.history)
    assert "RESUME-NEWEST-QUESTION" in joined
    assert "earlier question 0" not in joined
    assert main["system"]["content"] == SYSTEM_PROMPT
