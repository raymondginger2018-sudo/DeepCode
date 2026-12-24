# -*- coding: utf-8 -*-
"""PlanProgressNudge: stale checklist reminders."""

from types import SimpleNamespace

from core.agent_runtime.plan_progress import (
    DEFAULT_STALE_TOOL_CALLS,
    PlanProgressNudge,
)


def test_default_stale_threshold_matches_the_system_prompt():
    assert DEFAULT_STALE_TOOL_CALLS == 4


def _call(name: str = "bash", call_id: str = ""):
    return SimpleNamespace(name=name, id=call_id)


def _plan(status: str = "in_progress", step: str = "Patch the adapter"):
    return [
        {"step": "Read the store", "status": "completed"},
        {"step": step, "status": status},
        {"step": "Rebuild INK", "status": "pending"},
    ]


def _armed(threshold: int = 3) -> PlanProgressNudge:
    tracker = PlanProgressNudge(threshold=threshold)
    tracker.observe([_call("update_plan")], _plan())
    return tracker


def test_a_plan_from_an_earlier_turn_is_ignored_until_this_run_writes_one():
    tracker = PlanProgressNudge(threshold=1)
    assert tracker.observe([_call()], _plan()) is None


def test_a_stale_plan_from_an_earlier_turn_does_not_silence_the_no_plan_nudge():
    tracker = PlanProgressNudge(threshold=1, unplanned_threshold=2)
    # The tool still holds yesterday's checklist; this turn has not planned.
    assert tracker.observe([_call()], _plan()) is None
    reminder = tracker.observe([_call()], _plan())
    assert reminder is not None
    assert "No plan yet" in reminder
    assert "update_plan" in reminder
    # Once is enough until this turn writes a plan.
    assert tracker.observe([_call(), _call()], _plan()) is None


def test_this_turns_plan_arms_the_stale_step_tracker():
    tracker = PlanProgressNudge(threshold=1, unplanned_threshold=2)
    assert tracker.observe([_call()], _plan()) is None
    assert tracker.observe([_call("update_plan")], _plan()) is None
    reminder = tracker.observe([_call()], _plan())
    assert reminder is not None
    assert "Plan checkpoint" in reminder


def test_no_nudge_before_threshold():
    tracker = _armed(threshold=3)
    assert tracker.observe([_call(), _call()], _plan()) is None


def test_nudges_a_stale_in_progress_step_and_resets_the_clock():
    tracker = _armed(threshold=3)
    reminder = tracker.observe([_call(), _call(), _call()], _plan())
    assert reminder is not None
    assert "Patch the adapter" in reminder
    assert "update_plan" in reminder
    assert "same update_plan call" in reminder
    assert "do not spend extra turns" in reminder
    assert "Make update_plan your next tool call" in reminder
    # The clock restarts, so the next two calls stay quiet.
    assert tracker.observe([_call()], _plan()) is None
    assert tracker.observe([_call()], _plan()) is None


def test_explicit_plan_update_resets_everything():
    tracker = _armed(threshold=2)
    tracker.observe([_call(), _call()], _plan())
    assert tracker.observe([_call("update_plan")], _plan()) is None
    assert tracker.observe([_call()], _plan()) is None


def test_no_in_progress_step_gets_a_checkpoint_nudge():
    tracker = _armed(threshold=1)
    reminder = tracker.observe([_call()], _plan(status="pending"))
    assert reminder is not None
    assert "no step marked in_progress" in reminder
    assert "update_plan" in reminder
    # At most two nudges per revision, including this kind.
    assert tracker.observe([_call()], _plan(status="pending")) is not None
    assert tracker.observe([_call()], _plan(status="pending")) is None
    # A fully completed plan only gets the separate wrap-up nudge later.
    assert (
        tracker.observe([_call()], [{"step": "All done", "status": "completed"}])
        is None
    )


def test_failed_plan_call_does_not_arm_and_counts_as_an_ordinary_call():
    tracker = PlanProgressNudge(threshold=1, unplanned_threshold=2)
    assert (
        tracker.observe([_call("update_plan", "p1")], _plan(), failed_call_ids={"p1"})
        is None
    )
    reminder = tracker.observe([_call("bash", "b1")], _plan())
    assert reminder is not None
    assert "No plan yet" in reminder


def test_failed_plan_call_does_not_reset_the_stale_clock():
    tracker = PlanProgressNudge(threshold=2)
    assert tracker.observe([_call("update_plan", "p1")], _plan()) is None
    assert tracker.observe([_call("bash", "b1")], _plan()) is None
    reminder = tracker.observe(
        [_call("update_plan", "p2")], _plan(), failed_call_ids={"p2"}
    )
    assert reminder is not None
    assert "Plan checkpoint" in reminder


def test_a_failed_plan_call_alongside_a_successful_one_still_counts_as_progress():
    tracker = PlanProgressNudge(threshold=1)
    assert (
        tracker.observe(
            [_call("update_plan", "p1"), _call("update_plan", "p2")],
            _plan(),
            failed_call_ids={"p1"},
        )
        is None
    )
    assert tracker.observe([_call("bash", "b1")], _plan()) is not None


def test_at_most_two_nudges_per_plan_revision():
    tracker = _armed(threshold=1)
    assert tracker.observe([_call()], _plan()) is not None
    assert tracker.observe([_call()], _plan()) is not None
    assert tracker.observe([_call()], _plan()) is None


def test_nudges_once_when_a_long_run_has_no_plan_yet():
    tracker = PlanProgressNudge(unplanned_threshold=2)
    assert tracker.observe([_call()], None) is None
    reminder = tracker.observe([_call(), _call()], None)
    assert reminder is not None
    assert "update_plan" in reminder
    assert "run_steps" in reminder
    # Only once per run until a plan exists.
    assert tracker.observe([_call(), _call()], None) is None


def test_creating_a_plan_silences_the_unplanned_nudge():
    tracker = PlanProgressNudge(unplanned_threshold=2)
    assert tracker.observe([_call("update_plan")], _plan()) is None
    assert tracker.observe([_call(), _call()], _plan()) is None


def test_completed_plan_gets_one_wrap_up_nudge_per_revision():
    tracker = PlanProgressNudge(threshold=1, completed_threshold=3)
    done = [{"step": "Read the store", "status": "completed"}]
    tracker.observe([_call("update_plan")], done)
    assert tracker.observe([_call(), _call()], done) is None
    reminder = tracker.observe([_call()], done)
    assert reminder is not None
    assert "final message" in reminder
    # Same completed revision does not get nudged again.
    assert tracker.observe([_call(), _call(), _call()], done) is None


def test_closing_reminder_ignores_an_earlier_turns_plan():
    tracker = PlanProgressNudge()
    assert tracker.closing_reminder(_plan()) is None


def test_closing_reminder_lists_unfinished_steps_once_per_revision():
    tracker = _armed()
    reminder = tracker.closing_reminder(_plan())
    assert reminder is not None
    assert "Plan not closed" in reminder
    assert "Patch the adapter" in reminder
    assert "Rebuild INK" in reminder
    assert "update_plan" in reminder
    # The same plan revision is not nudged again.
    assert tracker.closing_reminder(_plan()) is None


def test_closing_reminder_is_quiet_for_a_completed_or_cleared_plan():
    tracker = _armed()
    done = [{"step": "All done", "status": "completed"}]
    assert tracker.closing_reminder(done) is None
    assert tracker.closing_reminder([]) is None
    assert tracker.closing_reminder(None) is None


def test_closing_reminder_allows_a_new_revision_but_is_bounded_per_run():
    tracker = _armed()
    assert tracker.closing_reminder(_plan()) is not None
    second = [
        {"step": "Read the store", "status": "completed"},
        {"step": "New leftover", "status": "pending"},
    ]
    assert tracker.closing_reminder(second) is not None
    third = [
        {"step": "Read the store", "status": "completed"},
        {"step": "Another leftover", "status": "pending"},
    ]
    assert tracker.closing_reminder(third) is None
