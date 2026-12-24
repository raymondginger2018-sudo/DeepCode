# -*- coding: utf-8 -*-
"""RunStepsNudge: reminders to fuse known shell sequences into run_steps."""

from types import SimpleNamespace

from core.agent_runtime.run_steps_nudge import RunStepsNudge


def _call(name: str = "bash", **arguments):
    return SimpleNamespace(name=name, arguments=arguments)


def test_multiple_bash_calls_in_one_message_trigger_reminder():
    tracker = RunStepsNudge()
    reminder = tracker.observe([_call(), _call()])
    assert reminder is not None
    assert "2 bash calls" in reminder
    assert "run_steps" in reminder


def test_single_bash_call_does_not_trigger_immediately():
    tracker = RunStepsNudge(consecutive_bash_rounds=3)
    assert tracker.observe([_call()]) is None
    assert tracker.observe([_call()]) is None
    reminder = tracker.observe([_call()])
    assert reminder is not None
    assert "3 bash calls" in reminder
    assert "run_steps" in reminder


def test_run_steps_call_resets_the_streak():
    tracker = RunStepsNudge(consecutive_bash_rounds=2)
    assert tracker.observe([_call()]) is None
    assert tracker.observe([_call("run_steps")]) is None
    assert tracker.observe([_call()]) is None
    assert tracker.observe([_call()]) is not None


def test_non_bash_batch_resets_the_streak():
    tracker = RunStepsNudge(consecutive_bash_rounds=2)
    assert tracker.observe([_call()]) is None
    assert tracker.observe([_call("read")]) is None
    assert tracker.observe([_call()]) is None
    assert tracker.observe([_call()]) is not None


def test_background_bash_is_ignored():
    tracker = RunStepsNudge(consecutive_bash_rounds=2)
    background = _call(run_in_background=True)
    assert tracker.observe([background, background]) is None
    assert tracker.observe([background]) is None
    # A foreground call still counts on its own.
    assert tracker.observe([_call()]) is None
    assert tracker.observe([_call()]) is not None


def test_powershell_is_not_counted_as_bash():
    tracker = RunStepsNudge(consecutive_bash_rounds=2)
    assert tracker.observe([_call("powershell"), _call("powershell")]) is None
    assert tracker.observe([_call("powershell")]) is None
    assert tracker.observe([_call("powershell")]) is None


def test_nudges_are_capped_per_run():
    tracker = RunStepsNudge(consecutive_bash_rounds=2, max_nudges=1)
    assert tracker.observe([_call()]) is None
    assert tracker.observe([_call()]) is not None
    assert tracker.observe([_call()]) is None
    assert tracker.observe([_call()]) is None


def test_run_steps_batch_is_never_nudged():
    tracker = RunStepsNudge()
    assert tracker.observe([_call("run_steps"), _call()]) is None
