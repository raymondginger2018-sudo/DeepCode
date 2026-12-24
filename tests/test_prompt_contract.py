"""Prompt contract: writing rules, conditional tool sentence, size budget."""

from __future__ import annotations

from core.agent_setup import SYSTEM_PROMPT
from core.prompt_contract import (
    CORE_TOOL_ORDER,
    PROMPT_SIZE_SOFT_CEILING_BYTES,
    WRITING_STYLE_RULES,
    apply_tool_conditioning,
    prompt_contract_issues,
    prompt_text,
    render_core_tools_sentence,
)


def test_system_prompt_carries_writing_rules_and_stays_under_budget():
    for rule in WRITING_STYLE_RULES:
        # The base prompt paraphrases/rules verbatim enough to keep the contract.
        key = rule.split(".")[0][:40]
        assert key.lower()[:24] in SYSTEM_PROMPT.lower()
    assert "## Writing rules" in SYSTEM_PROMPT
    assert len(SYSTEM_PROMPT.encode("utf-8")) < PROMPT_SIZE_SOFT_CEILING_BYTES
    assert prompt_contract_issues(SYSTEM_PROMPT, CORE_TOOL_ORDER) == []


def test_core_tools_sentence_names_only_available_tools():
    sentence = render_core_tools_sentence(["read", "bash", "grep"])
    assert sentence.startswith("Core tools include read, bash, and grep.")
    assert "write" not in sentence
    assert "No core coding tools are enabled" in render_core_tools_sentence([])


def test_apply_tool_conditioning_rewrites_string_and_block_list():
    prompt = "Intro. Core tools include read, write, edit, bash, and ghost_tool. Done."
    conditioned = apply_tool_conditioning(prompt, ["read", "bash"])
    assert "Core tools include read, and bash." in conditioned
    assert "write" not in conditioned and "ghost_tool" not in conditioned

    blocks = [
        {"type": "text", "text": "Core tools include read, write.", "cacheHint": "stable"},
        {"type": "text", "text": "dynamic", "cacheHint": "dynamic"},
    ]
    rewritten = apply_tool_conditioning(blocks, ["read"])
    assert rewritten[0]["cacheHint"] == "stable"
    assert "Core tools include read." in rewritten[0]["text"]
    assert rewritten[1] == blocks[1]


def test_contract_issues_detect_unavailable_tools_banned_phrases_and_size():
    prompt = "Core tools include read, write. Bottom Line: it is fine."
    issues = prompt_contract_issues(prompt, ["read"])
    joined = "\n".join(issues)
    assert "unavailable tool" in joined and "write" in joined
    assert "bottom line:" in joined

    huge = "x" * (PROMPT_SIZE_SOFT_CEILING_BYTES + 1)
    assert any("soft ceiling" in issue for issue in prompt_contract_issues(huge, []))


def test_apply_tool_conditioning_handles_actual_agent_setup_shapes():
    from core import agent_setup

    # The real base prompt is rewritten in place when tools are filtered.
    conditioned = apply_tool_conditioning(
        agent_setup.SYSTEM_PROMPT, ["read", "bash", "grep"]
    )
    text = prompt_text(conditioned)
    assert "Core tools include read, bash, and grep." in text
    assert "apply_patch" not in text.split("Core tools include", 1)[1].split(".", 1)[0]
