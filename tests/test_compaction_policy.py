"""Tests for the compaction clock (SoL-Pi Online Context Compact port)."""

from __future__ import annotations

import json

import pytest

from core.agent_runtime.compaction_policy import (
    REPEAT_LOOP_KIND,
    BoundarySignal,
    CompactionClock,
    CompactionEconomics,
    detect_boundary,
    estimate_economics,
)

BUDGET = 100_000


def _plan_turn(plan: str, *, call_id: str = "call-1") -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": "update_plan",
                    "arguments": json.dumps({"plan": plan}),
                },
            }
        ],
    }


def _done(*steps: str) -> str:
    return "\n".join(f"- [x] {step}" for step in steps)


def _todo(*steps: str) -> str:
    return "\n".join(f"- [ ] {step}" for step in steps)


def _structured_turn(
    steps: list[dict],
    *,
    call_id: str = "call-1",
    name: str = "update_plan",
) -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps({"plan": steps}),
                },
            }
        ],
    }


def _step(step: str, status: str) -> dict:
    return {"step": step, "status": status}


# --------------------------------------------------------------------------
# Economics
# --------------------------------------------------------------------------


def test_economics_refuses_nonsense():
    with pytest.raises(ValueError, match="budget_tokens > 0"):
        CompactionEconomics(prompt_tokens=10, budget_tokens=0)
    with pytest.raises(ValueError, match="expected_reduction"):
        CompactionEconomics(prompt_tokens=10, budget_tokens=100, expected_reduction=1.5)
    with pytest.raises(ValueError, match="non-negative"):
        CompactionEconomics(prompt_tokens=10, budget_tokens=100, rewrite_tokens=-1)


def test_economics_derives_the_repayment_arithmetic():
    economics = CompactionEconomics(
        prompt_tokens=60_000,
        budget_tokens=BUDGET,
        expected_reduction=0.5,
        rewrite_tokens=10_000,
        cache_reset_tokens=2_000,
        remaining_turns=3,
    )
    assert economics.reclaimed_tokens == 30_000
    assert economics.cost_tokens == 12_000
    assert economics.benefit_tokens == 90_000
    assert economics.net_benefit_tokens == 78_000
    assert economics.pressure_fraction == pytest.approx(0.6)


def test_estimate_economics_prices_both_costs_explicitly():
    economics = estimate_economics(
        prompt_tokens=40_000,
        budget_tokens=BUDGET,
        expected_reduction=0.5,
        summary_output_tokens=1_000,
        cache_penalty_fraction=0.25,
    )
    assert economics.rewrite_tokens == 41_000  # prompt replayed + summary out
    assert economics.cache_reset_tokens == int(20_000 * 0.25)
    assert economics.cost_tokens == 46_000


def test_estimate_economics_validates_cache_fraction():
    with pytest.raises(ValueError, match="cache_penalty_fraction"):
        estimate_economics(
            prompt_tokens=1, budget_tokens=10, cache_penalty_fraction=2.0
        )


def test_projected_pressure_uses_growth():
    economics = CompactionEconomics(
        prompt_tokens=50_000,
        budget_tokens=BUDGET,
        growth_per_turn=10_000,
        remaining_turns=3,
    )
    assert economics.pressure_fraction == pytest.approx(0.5)
    assert economics.projected_pressure_fraction == pytest.approx(0.8)


# --------------------------------------------------------------------------
# Boundary detection
# --------------------------------------------------------------------------


def test_no_plan_means_no_boundary():
    assert detect_boundary([{"role": "user", "content": "hi"}]) is None


def test_completed_plan_is_a_boundary():
    messages = [{"role": "user", "content": "go"}, _plan_turn(_done("a", "b"))]
    signal = detect_boundary(messages)
    assert signal is not None
    assert signal.kind == "plan_completed"
    assert signal.strength == 1.0
    assert "every step complete" in signal.evidence


def test_advanced_plan_is_a_boundary():
    messages = [
        _plan_turn(_done("a") + "\n" + _todo("b", "c"), call_id="call-1"),
        {"role": "tool", "content": "ok"},
        _plan_turn(_done("a", "b") + "\n" + _todo("c"), call_id="call-2"),
    ]
    signal = detect_boundary(messages)
    assert signal is not None
    assert signal.kind == "plan_step_completed"
    assert "1 -> 2/3" in signal.evidence


def test_rewritten_plan_without_progress_is_not_a_boundary():
    same = _done("a") + "\n" + _todo("b")
    messages = [
        _plan_turn(same, call_id="call-1"),
        {"role": "tool", "content": "ok"},
        _plan_turn(same, call_id="call-2"),
    ]
    assert detect_boundary(messages) is None


def test_first_plan_with_no_progress_is_not_a_boundary():
    """Without a baseline, "1 done" could be the starting state."""
    messages = [_plan_turn(_done("a") + "\n" + _todo("b", "c"))]
    assert detect_boundary(messages) is None


def test_stale_boundary_is_not_actionable():
    """This is what makes it a clock: the tick is only valid for a moment."""
    messages = [_plan_turn(_done("a", "b"))]
    messages += [{"role": "user", "content": f"turn {i}"} for i in range(5)]
    assert detect_boundary(messages, freshness_messages=4) is None
    assert detect_boundary(messages, freshness_messages=8) is not None


def test_malformed_plan_arguments_are_ignored():
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "x",
                    "function": {"name": "update_plan", "arguments": "{not json"},
                }
            ],
        }
    ]
    assert detect_boundary(messages) is None


def test_other_tools_are_not_boundaries():
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "x",
                    "function": {
                        "name": "bash",
                        "arguments": json.dumps({"command": "ls"}),
                    },
                }
            ],
        }
    ]
    assert detect_boundary(messages) is None


def test_empty_plan_is_ignored():
    assert detect_boundary([_plan_turn("no checkboxes here")]) is None


def test_real_structured_plan_completion_is_a_boundary():
    """The live update_plan tool sends a list of {step, status} objects."""
    messages = [
        {"role": "user", "content": "go"},
        _structured_turn([_step("a", "completed"), _step("b", "completed")]),
    ]
    signal = detect_boundary(messages)
    assert signal is not None
    assert signal.kind == "plan_completed"
    assert "2/2" in signal.evidence


def test_real_structured_plan_advance_is_a_boundary():
    messages = [
        _structured_turn(
            [_step("a", "completed"), _step("b", "in_progress")],
            call_id="call-1",
        ),
        {"role": "tool", "content": "ok"},
        _structured_turn(
            [_step("a", "completed"), _step("b", "completed"), _step("c", "pending")],
            call_id="call-2",
        ),
    ]
    signal = detect_boundary(messages)
    assert signal is not None
    assert signal.kind == "plan_step_completed"
    assert "1 -> 2/3" in signal.evidence


def test_structured_plan_rewritten_without_progress_is_not_a_boundary():
    same = [_step("a", "completed"), _step("b", "pending")]
    messages = [
        _structured_turn(same, call_id="call-1"),
        {"role": "tool", "content": "ok"},
        _structured_turn(same, call_id="call-2"),
    ]
    assert detect_boundary(messages) is None


def test_structured_empty_plan_ignored_and_status_aliases_normalized():
    assert detect_boundary([_structured_turn([])]) is None
    messages = [
        {"role": "user", "content": "go"},
        _structured_turn([_step("a", "Done"), _step("b", "Finished")]),
    ]
    signal = detect_boundary(messages)
    assert signal is not None
    assert "2/2" in signal.evidence


def test_legacy_plan_alias_tool_name_is_a_boundary():
    messages = [
        {"role": "user", "content": "go"},
        _structured_turn(
            [_step("a", "completed"), _step("b", "completed")], name="plan"
        ),
    ]
    signal = detect_boundary(messages)
    assert signal is not None
    assert signal.kind == "plan_completed"


# --------------------------------------------------------------------------
# The clock: one test per rule, in rule order
# --------------------------------------------------------------------------


def test_rule_pressure_compacts_unconditionally():
    """The pre-existing gate is preserved: economics never overrule necessity."""
    economics = CompactionEconomics(prompt_tokens=95_000, budget_tokens=BUDGET)
    decision = CompactionClock().evaluate(economics, boundary=None)
    assert decision.compact
    assert decision.reason == "pressure"
    assert not decision.mechanism_activated  # M15: not the clock's doing


def test_rule_no_reclaim_holds():
    economics = CompactionEconomics(
        prompt_tokens=50_000, budget_tokens=BUDGET, expected_reduction=0.0
    )
    decision = CompactionClock().evaluate(
        economics, BoundarySignal("plan_completed", "e")
    )
    assert not decision.compact
    assert any("reclaims zero tokens" in reason for reason in decision.reasons)


def test_rule_too_little_reclaim_holds():
    economics = CompactionEconomics(
        prompt_tokens=3_000,
        budget_tokens=BUDGET,
        expected_reduction=0.5,
        rewrite_tokens=0,
    )
    assert economics.reclaimed_tokens == 1_500
    decision = CompactionClock(min_reclaimed_tokens=2_000).evaluate(
        economics, BoundarySignal("plan_completed", "e")
    )
    assert not decision.compact
    assert any("min_reclaimed_tokens" in reason for reason in decision.reasons)


def test_rule_no_boundary_holds_even_when_repayment_would_work():
    economics = estimate_economics(prompt_tokens=60_000, budget_tokens=BUDGET)
    decision = CompactionClock().evaluate(economics, boundary=None)
    assert not decision.compact
    assert decision.reason == "hold"
    assert any("no fresh subtask boundary" in reason for reason in decision.reasons)


def test_rule_weak_boundary_is_not_usable():
    economics = estimate_economics(prompt_tokens=60_000, budget_tokens=BUDGET)
    weak = BoundarySignal("plan_step_completed", "weak", strength=0.5)
    decision = CompactionClock(min_boundary_strength=1.0).evaluate(economics, weak)
    assert not decision.compact
    assert any("no fresh subtask boundary" in reason for reason in decision.reasons)


def test_rule_repayment_holds_when_the_horizon_is_too_short():
    """A rewrite near the end of a session cannot repay itself."""
    economics = estimate_economics(
        prompt_tokens=60_000, budget_tokens=BUDGET, remaining_turns=1
    )
    boundary = BoundarySignal("plan_completed", "all done")
    decision = CompactionClock().evaluate(economics, boundary)
    assert not decision.compact
    assert any(
        "repays" in reason or "required" in reason for reason in decision.reasons
    )


def test_rule_repayment_compacts_at_a_boundary_when_it_pays():
    economics = estimate_economics(
        prompt_tokens=60_000, budget_tokens=BUDGET, remaining_turns=6
    )
    boundary = BoundarySignal("plan_step_completed", "step 2/3 closed")
    decision = CompactionClock().evaluate(economics, boundary)
    assert decision.compact
    assert decision.reason == "plan_step_completed"
    assert decision.mechanism_activated
    assert decision.economics.net_benefit_tokens > 0


def test_rule_anticipatory_takes_the_boundary_before_being_forced():
    """Projected pressure plus a live boundary beats a forced mid-subtask rewrite."""
    economics = CompactionEconomics(
        prompt_tokens=70_000,
        budget_tokens=BUDGET,
        expected_reduction=0.5,
        rewrite_tokens=71_000,
        remaining_turns=3,
        growth_per_turn=8_000,  # 70k -> 94k, crossing the 0.9 trigger
    )
    assert economics.projected_pressure_fraction > 0.9
    decision = CompactionClock().evaluate(
        economics, BoundarySignal("plan_completed", "all done")
    )
    assert decision.compact
    assert decision.reason == "anticipatory"
    assert decision.mechanism_activated


def test_anticipatory_can_be_disabled():
    """Disabled, the decision falls back to the plain repayment test."""
    economics = CompactionEconomics(
        prompt_tokens=70_000,
        budget_tokens=BUDGET,
        rewrite_tokens=71_000,
        remaining_turns=3,
        growth_per_turn=8_000,
    )
    boundary = BoundarySignal("plan_completed", "all done")
    clock = CompactionClock(allow_anticipatory=False)
    decision = clock.evaluate(economics, boundary)
    # This history still repays on its own merits, so it compacts — but for the
    # boundary rule, not the anticipatory one.
    assert decision.compact
    assert decision.reason == "plan_completed"
    assert not any("projected pressure" in reason for reason in decision.reasons)

    # With a horizon too short to repay, disabling anticipatory means a hold.
    short = CompactionEconomics(
        prompt_tokens=70_000,
        budget_tokens=BUDGET,
        rewrite_tokens=71_000,
        remaining_turns=1,
        growth_per_turn=8_000,
    )
    held = clock.evaluate(short, boundary)
    assert not held.compact
    assert any("required" in reason for reason in held.reasons)


def test_decision_serialises_for_the_ledger():
    economics = estimate_economics(
        prompt_tokens=60_000, budget_tokens=BUDGET, remaining_turns=6
    )
    payload = (
        CompactionClock()
        .evaluate(economics, BoundarySignal("plan_completed", "done"))
        .to_dict()
    )
    assert payload["compact"] is True
    assert payload["mechanism_activated"] is True
    assert payload["boundary"]["kind"] == "plan_completed"
    assert payload["economics"]["net_benefit_tokens"] > 0


def test_clock_validates_its_configuration():
    with pytest.raises(ValueError, match="trigger_fraction"):
        CompactionClock(trigger_fraction=0.0)
    with pytest.raises(ValueError, match="safety_margin"):
        CompactionClock(safety_margin=0.5)
    with pytest.raises(ValueError, match="min_boundary_strength"):
        CompactionClock(min_boundary_strength=1.5)


def test_evaluate_history_wires_detection_to_the_decision():
    """End to end: a completed plan in the history turns into a compaction."""
    messages = [
        {"role": "user", "content": "do the thing"},
        _plan_turn(_done("a", "b"), call_id="call-1"),
    ]
    economics = estimate_economics(
        prompt_tokens=60_000, budget_tokens=BUDGET, remaining_turns=6
    )
    decision = CompactionClock().evaluate_history(messages, economics)
    assert decision.compact
    assert decision.boundary is not None
    assert "every step complete" in decision.boundary.evidence


def test_evaluate_history_holds_without_a_plan():
    economics = estimate_economics(
        prompt_tokens=60_000, budget_tokens=BUDGET, remaining_turns=6
    )
    decision = CompactionClock().evaluate_history(
        [{"role": "user", "content": "just chatting"}], economics
    )
    assert not decision.compact


def test_pressure_still_wins_when_the_history_has_no_boundary():
    """The clock must never be able to block the safety path."""
    economics = CompactionEconomics(prompt_tokens=99_000, budget_tokens=BUDGET)
    decision = CompactionClock().evaluate_history(
        [{"role": "user", "content": "no plan at all"}], economics
    )
    assert decision.compact
    assert decision.reason == "pressure"
    assert not decision.mechanism_activated


# --------------------------------------------------------------------------
# The runner seam
# --------------------------------------------------------------------------


def _spec(**overrides):
    from core.agent_runtime.runner import AgentRunSpec
    from core.agent_runtime.tools.registry import ToolRegistry

    spec = AgentRunSpec(
        initial_messages=[],
        tools=ToolRegistry(),
        model="test-model",
        max_iterations=None,
        max_tool_result_chars=40_000,
    )
    for name, value in overrides.items():
        setattr(spec, name, value)
    return spec


def _runner():
    from core.agent_runtime.runner import AgentRunner

    return AgentRunner(object())


def test_runner_seam_is_off_without_a_clock():
    """The default must be byte-for-byte the pressure gauge it always was."""
    runner, spec = _runner(), _spec()
    messages = [{"role": "user", "content": "x"}] * 6
    assert runner._boundary_compaction_due(spec, messages, 80_000, BUDGET) is False


def test_runner_seam_approves_at_a_fresh_boundary_when_it_repays():
    runner = _runner()
    spec = _spec(compaction_clock=CompactionClock(), compaction_horizon_turns=3)
    messages = [
        {"role": "user", "content": "do the thing"},
        _plan_turn(_done("a", "b"), call_id="call-1"),
    ]
    assert runner._boundary_compaction_due(spec, messages, 80_000, BUDGET) is True
    structured = [
        {"role": "user", "content": "do the thing"},
        _structured_turn([_step("a", "completed"), _step("b", "completed")]),
    ]
    assert runner._boundary_compaction_due(spec, structured, 80_000, BUDGET) is True


def test_runner_seam_holds_without_a_boundary():
    runner = _runner()
    spec = _spec(compaction_clock=CompactionClock())
    messages = [{"role": "user", "content": "no plan"} for _ in range(6)]
    assert runner._boundary_compaction_due(spec, messages, 80_000, BUDGET) is False


def test_runner_seam_cannot_block_the_pressure_path():
    """Above the trigger the gauge decides; the clock is never consulted."""
    runner = _runner()
    spec = _spec(compaction_clock=CompactionClock())
    messages = [{"role": "user", "content": "no plan"} for _ in range(6)]
    assert runner._boundary_compaction_due(spec, messages, 95_000, BUDGET) is True


# --------------------------------------------------------------------------
# Declared boundaries: signals the harness owns and the history cannot show
# --------------------------------------------------------------------------


def _declared_boundary() -> BoundarySignal:
    return BoundarySignal(REPEAT_LOOP_KIND, "repeat guard: probe repeated 5x unchanged")


def test_evaluate_history_uses_an_extra_boundary_when_the_history_has_none():
    """A harness-declared boundary stands in when the history has none.

    A repeat loop leaves no trace in the history that says "this is a good place
    to rewrite" — the agent is still mid-task. The guard knows it, so it declares
    the boundary itself.
    """
    economics = estimate_economics(
        prompt_tokens=60_000, budget_tokens=BUDGET, remaining_turns=6
    )
    decision = CompactionClock().evaluate_history(
        [{"role": "user", "content": "just looping"}],
        economics,
        extra_boundary=_declared_boundary(),
    )
    assert decision.compact
    assert decision.boundary is not None
    assert decision.boundary.kind == REPEAT_LOOP_KIND


def test_evaluate_history_prefers_a_plan_boundary_over_extra():
    """The agent's own plan describes its work better than an out-of-band signal."""
    economics = estimate_economics(
        prompt_tokens=60_000, budget_tokens=BUDGET, remaining_turns=6
    )
    messages = [
        {"role": "user", "content": "do the thing"},
        _plan_turn(_done("a", "b"), call_id="call-1"),
    ]
    decision = CompactionClock().evaluate_history(
        messages, economics, extra_boundary=_declared_boundary()
    )
    assert decision.compact
    assert decision.boundary is not None
    assert decision.boundary.kind == "plan_completed"


def test_evaluate_history_extra_boundary_is_optional():
    """Omitting it changes nothing — the default path stays exactly as it was."""
    economics = estimate_economics(
        prompt_tokens=60_000, budget_tokens=BUDGET, remaining_turns=6
    )
    decision = CompactionClock().evaluate_history(
        [{"role": "user", "content": "no plan"}], economics
    )
    assert not decision.compact


def test_runner_seam_accepts_an_extra_boundary():
    """The repeat guard's loop signal is a boundary the history cannot show."""
    runner = _runner()
    spec = _spec(compaction_clock=CompactionClock())
    messages = [{"role": "user", "content": "no plan"} for _ in range(6)]
    assert (
        runner._boundary_compaction_due(
            spec, messages, 80_000, BUDGET, extra_boundary=_declared_boundary()
        )
        is True
    )
    # Without it the same history still holds — the declared signal is what changed.
    assert runner._boundary_compaction_due(spec, messages, 80_000, BUDGET) is False
