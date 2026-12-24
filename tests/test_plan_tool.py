"""Tests for the update_plan tool (C1 — model-driven working style)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.events.protocol import (
    MAX_PLAN_EXPLANATION_CHARS,
    MAX_PLAN_STEP_CHARS,
    MAX_PLAN_STEPS,
    PlanStep,
    PlanStepStatus,
)
from core.harness.tools.plan import UpdatePlanTool


def _run(tool, **kwargs):
    return asyncio.run(tool.execute(**kwargs))


def test_records_and_renders_plan():
    tool = UpdatePlanTool()
    out = _run(
        tool,
        explanation="starting",
        plan=[
            {"step": "read the code", "status": "in_progress"},
            {"step": "write the fix", "status": "pending"},
        ],
    )
    assert "starting" in out
    assert "read the code" in out and "write the fix" in out
    assert "▶" in out and "☐" in out  # in_progress + pending glyphs
    assert "0/2 done" in out
    assert tool.plan == [
        {"step": "read the code", "status": "in_progress"},
        {"step": "write the fix", "status": "pending"},
    ]


def test_progress_replaces_plan_and_counts_done():
    tool = UpdatePlanTool()
    _run(tool, plan=[{"step": "a", "status": "in_progress"}])
    out = _run(
        tool,
        plan=[
            {"step": "a", "status": "completed"},
            {"step": "b", "status": "in_progress"},
        ],
    )
    assert "1/2 done" in out and "☑" in out


def test_at_most_one_in_progress():
    tool = UpdatePlanTool()
    out = _run(
        tool,
        plan=[
            {"step": "a", "status": "in_progress"},
            {"step": "b", "status": "in_progress"},
        ],
    )
    assert "at most one step" in out
    assert tool.plan == []  # rejected → nothing recorded


def test_rejects_bad_status_and_missing_plan():
    tool = UpdatePlanTool()
    assert "must be one of" in _run(tool, plan=[{"step": "a", "status": "doing"}])
    assert "must be a list" in _run(tool)
    assert "step is required" in _run(tool, plan=[{"step": "", "status": "pending"}])


def test_empty_plan_clears_the_checklist():
    tool = UpdatePlanTool()
    _run(tool, plan=[{"step": "a", "status": "in_progress"}])
    out = _run(tool, explanation="done for now", plan=[])
    assert "Plan cleared" in out
    assert "done for now" in out
    assert tool.plan == []


def test_common_status_aliases_are_normalized():
    tool = UpdatePlanTool()
    out = _run(
        tool,
        plan=[
            {"step": "a", "status": "Done"},
            {"step": "b", "status": "In-Progress"},
            {"step": "c", "status": "todo"},
            {"step": "d", "status": "NOT STARTED"},
        ],
    )
    assert "1/4 done" in out
    assert [item["status"] for item in tool.plan] == [
        "completed",
        "in_progress",
        "pending",
        "pending",
    ]


def test_plan_size_limits_are_enforced():
    tool = UpdatePlanTool()
    too_many = [
        {"step": f"s{i}", "status": "pending"} for i in range(MAX_PLAN_STEPS + 1)
    ]
    assert "at most" in _run(tool, plan=too_many)

    too_long = [{"step": "x" * (MAX_PLAN_STEP_CHARS + 1), "status": "pending"}]
    assert "too long" in _run(tool, plan=too_long)

    long_note = "n" * (MAX_PLAN_EXPLANATION_CHARS + 50)
    out = _run(tool, explanation=long_note, plan=[{"step": "a", "status": "pending"}])
    assert long_note not in out
    assert "n" * MAX_PLAN_EXPLANATION_CHARS in out


def test_restore_plan_seeds_state_without_rendering():
    tool = UpdatePlanTool()
    tool.restore_plan(
        [
            PlanStep(step="a", status=PlanStepStatus.COMPLETED),
            PlanStep(step="b", status=PlanStepStatus.IN_PROGRESS),
        ]
    )
    assert tool.plan == [
        {"step": "a", "status": "completed"},
        {"step": "b", "status": "in_progress"},
    ]
    tool.restore_plan(())
    assert tool.plan == []


def test_is_side_effect_free():
    assert UpdatePlanTool().read_only is True


def test_wired_and_not_permission_gated():
    from core.harness.permissions import PermissionEngine, PermissionMode
    from core.harness.tools import default_coding_tools

    reg = default_coding_tools("/tmp")
    assert "update_plan" in set(reg.tool_names)
    read_only = default_coding_tools("/tmp", read_only_workspace=True)
    assert "update_plan" in set(read_only.tool_names)

    # In default mode a mutating tool would ASK; update_plan must be allowed.
    engine = PermissionEngine(mode=PermissionMode.DEFAULT)
    decision, _ = engine.evaluate("update_plan", {"plan": []})
    assert decision.value == "allow"
