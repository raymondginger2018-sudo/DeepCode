"""Two-layer compaction prompts: section contracts and intra-turn switch."""

from __future__ import annotations

from core.agent_runtime.compaction import SUMMARIZATION_PROMPT
from core.agent_runtime.compaction_prompts import (
    CONVERSATION_SECTIONS,
    INTRA_SECTIONS,
    INTRA_TURN_COMPACTION_PROMPT,
    build_conversation_compaction_prompt,
    build_intra_turn_compaction_prompt,
)


def test_conversation_prompt_has_seven_sections_and_previous_summary_rule():
    prompt = build_conversation_compaction_prompt()
    assert prompt == SUMMARIZATION_PROMPT
    assert len(CONVERSATION_SECTIONS) == 7
    for index, title in enumerate(CONVERSATION_SECTIONS, 1):
        assert f"{index}. {title}:" in prompt
    assert "MUST incorporate ALL information from" in prompt
    assert "previous compaction summary" in prompt
    assert "do not call tools" in prompt


def test_intra_turn_prompt_is_distinct_and_has_its_own_sections():
    prompt = build_intra_turn_compaction_prompt()
    assert prompt == INTRA_TURN_COMPACTION_PROMPT
    assert prompt != SUMMARIZATION_PROMPT
    for index, title in enumerate(INTRA_SECTIONS, 1):
        assert f"{index}. {title}:" in prompt
    assert "tool-call history" in prompt
    assert "MUST incorporate ALL information from" in prompt


def test_compact_history_accepts_intra_turn_switch(tmp_path):
    import inspect

    from core.agent_runtime.runner import AgentRunner
    from core.events.session import AgentSession

    assert "intra_turn" in inspect.signature(AgentRunner.compact_history).parameters
    assert "intra_turn" in inspect.signature(AgentSession.compact).parameters
