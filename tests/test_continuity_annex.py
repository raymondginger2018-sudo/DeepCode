"""The continuity annex keeps concrete state across compaction (P2)."""

from __future__ import annotations

from core.agent_runtime.continuity import build_continuity_annex


def _tool_call(name: str, **arguments) -> dict:
    import json

    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(arguments),
                },
            }
        ],
    }


def test_annex_renders_goal_files_and_in_progress_step():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "Fix the failing tests"},
        _tool_call("read", file_path="pkg/a.py"),
        _tool_call("edit", file_path="pkg/a.py"),
        _tool_call(
            "update_plan",
            plan=[
                {"step": "reproduce", "status": "completed"},
                {"step": "fix", "status": "in_progress"},
                {"step": "verify", "status": "pending"},
            ],
        ),
    ]

    annex = build_continuity_annex(messages)

    assert annex.startswith("[Continuity annex]")
    assert "Goal: Fix the failing tests" in annex
    assert "pkg/a.py" in annex
    assert "Plan in progress: fix" in annex
    assert "reproduce" not in annex


def test_annex_is_bounded_and_empty_when_nothing_to_say():
    assert build_continuity_annex([{"role": "system", "content": "x"}]) == ""
    annex = build_continuity_annex(
        [{"role": "user", "content": "g" * 10_000}], max_chars=100
    )
    assert len(annex) <= 100


def test_annex_accepts_status_aliases():
    messages = [
        _tool_call(
            "update_plan",
            plan=[
                {"step": "old work", "status": "Done"},
                {"step": "fix the parser", "status": "In-Progress"},
            ],
        )
    ]
    annex = build_continuity_annex(messages)
    assert "Plan in progress: fix the parser" in annex
    assert "old work" not in annex


def test_annex_ignores_malformed_tool_arguments():
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {"function": {"name": "write", "arguments": "{not-json"}}
            ],
        }
    ]
    assert build_continuity_annex(messages) == ""
