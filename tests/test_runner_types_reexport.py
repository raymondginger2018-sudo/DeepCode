"""Regression guard for the runner.py decomposition (2026-09-06).

``core.agent_runtime.runner`` must keep re-exporting the SAME objects that now
live in ``core.agent_runtime.runner_types`` so existing importers keep working,
and the PreCompact checkpoint builder must stay bounded.
"""

from __future__ import annotations

from core.agent_runtime import runner, runner_types


def test_reexported_types_are_same_objects() -> None:
    assert runner.AgentRunResult is runner_types.AgentRunResult
    assert runner._SamplingLimit is runner_types._SamplingLimit
    assert (
        runner._build_precompact_checkpoint is runner_types._build_precompact_checkpoint
    )


def test_agent_run_spec_still_resident_in_runner() -> None:
    # AgentRunSpec intentionally stays in runner.py (tightly coupled to the
    # execution loop); it must remain importable from the public module.
    assert runner.AgentRunSpec is not None


def test_build_precompact_checkpoint_is_bounded() -> None:
    build = runner_types._build_precompact_checkpoint
    assert build([]) is None
    assert build([""]) is None
    out = build(["hello world"], total_limit=40)
    assert out is not None
    assert out.startswith("[PreCompact checkpoint]")
    assert "hello world" in out
    long_out = build(["x" * 5000], total_limit=100)
    assert long_out is not None
    assert len(long_out) <= 100


def test_sampling_limit_semantics() -> None:
    limit = runner_types._SamplingLimit(3)
    assert limit.remaining == 3
    assert not limit.exhausted
    limit.consume()
    limit.consume()
    assert limit.remaining == 1
    limit.consume()
    assert limit.exhausted
    assert runner_types._SamplingLimit(None).remaining is None
