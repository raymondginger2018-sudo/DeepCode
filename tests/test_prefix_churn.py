"""Tests for prefix-churn measurement (SoL-Pi cache fixed point port)."""

from __future__ import annotations

import pytest

from core.agent_runtime.prefix_churn import (
    CHARS_PER_TOKEN,
    CacheRateCard,
    PrefixChurnTracker,
    classify_churn,
    estimate_tokens,
    observe_prefix,
    segment_messages,
)

CARD = CacheRateCard(
    cache_write_multiplier=1.25, cache_read_multiplier=0.1, miss_multiplier=1.0
)


def _msgs(*contents: str, role: str = "user") -> list[dict]:
    return [{"role": role, "content": content} for content in contents]


def _segments(*contents: str, role: str = "user"):
    return segment_messages(_msgs(*contents, role=role))


# --------------------------------------------------------------------------
# Rate card
# --------------------------------------------------------------------------


def test_rate_card_costs_are_relative_to_a_miss():
    assert CARD.miss_cost(100) == 100.0
    assert CARD.write_cost(100) == 125.0
    assert CARD.read_cost(100) == pytest.approx(10.0)


def test_rate_card_validates_multipliers():
    with pytest.raises(ValueError, match="must be non-negative"):
        CacheRateCard(cache_read_multiplier=-0.1)
    with pytest.raises(ValueError, match="miss_multiplier must be > 0"):
        CacheRateCard(miss_multiplier=0.0)


def test_rate_card_serialises():
    assert CARD.to_dict()["cache_read_multiplier"] == 0.1


def test_token_ratio_matches_the_compaction_estimator():
    """Both estimates must stay in the same unit or budgets silently skew."""
    from core.agent_runtime import compaction

    assert CHARS_PER_TOKEN == compaction._CHARS_PER_TOKEN


def test_estimate_tokens_handles_non_strings():
    assert estimate_tokens(None) == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens({"a": 1}) > 0


# --------------------------------------------------------------------------
# Segmentation
# --------------------------------------------------------------------------


def test_segments_are_ordered_and_attributed():
    segments = _segments("one", "two", "three")
    assert [s.role for s in segments] == ["user", "user", "user"]
    assert len({s.digest for s in segments}) == 3


def test_identical_content_produces_identical_digests():
    assert _segments("same")[0].digest == _segments("same")[0].digest


def test_tool_signature_is_prepended_as_a_head_segment():
    segments = segment_messages(_msgs("hello"), tool_signature="read: {path}")
    assert segments[0].role == "tools"
    assert len(segments) == 2


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------


def test_identical_prefix_is_append_only_and_fully_cacheable():
    report = observe_prefix(_segments("a", "b"), _segments("a", "b"), rate_card=CARD)
    assert report.append_only
    assert report.diverged_at is None
    assert report.cache_saving > 0
    assert report.cost_with_cache < report.cost_without_cache


def test_growing_history_is_append_only():
    report = observe_prefix(
        _segments("a", "b"), _segments("a", "b", "c"), rate_card=CARD
    )
    assert report.append_only
    assert report.stable_segments == 2
    assert report.churned_tokens == 0
    assert report.diverged_at is None


def test_body_divergence_is_located_and_attributed():
    report = observe_prefix(
        _segments("a", "old", "c"), _segments("a", "new", "c"), rate_card=CARD
    )
    assert not report.append_only
    assert report.stable_segments == 1
    assert report.diverged_at == 1
    assert report.diverged_role == "user"
    assert not report.head_diverged


def test_head_divergence_is_flagged():
    """A changed system block invalidates every segment behind it."""
    previous = segment_messages([{"role": "system", "content": "v1"}, *_msgs("task")])
    current = segment_messages([{"role": "system", "content": "v2"}, *_msgs("task")])
    report = observe_prefix(previous, current, rate_card=CARD)
    assert report.diverged_at == 0
    assert report.head_diverged
    assert report.stable_tokens == 0


def test_rewriting_the_prefix_costs_more_than_appending():
    appended = observe_prefix(
        _segments("a", "b"), _segments("a", "b", "c"), rate_card=CARD
    )
    rewritten = observe_prefix(
        _segments("a", "b", "c"), _segments("a", "b", "d"), rate_card=CARD
    )
    assert rewritten.churned_tokens > appended.churned_tokens
    assert rewritten.cost_with_cache > appended.cost_with_cache


def test_cost_arithmetic_is_exact_for_a_known_case():
    """Four 40-char segments: 10 tokens each, 10 re-written, 20 new."""
    previous = _segments("x" * 40, "y" * 40, "z" * 40)
    current = _segments("x" * 40, "q" * 40, "r" * 40)
    report = observe_prefix(previous, current, rate_card=CARD)
    assert report.stable_tokens == 10
    assert report.churned_tokens == 20
    assert report.cost_with_cache == pytest.approx(10 * 0.1 + 20 * 1.25 + 20 * 1.0)
    assert report.cost_without_cache == pytest.approx(30 * 1.0)


def test_report_serialises_for_the_ledger():
    report = observe_prefix(_segments("a"), _segments("a", "b"), rate_card=CARD)
    payload = report.to_dict()
    assert payload["append_only"] is True
    assert payload["saving_fraction"] > 0
    assert payload["head_diverged"] is False


# --------------------------------------------------------------------------
# Tracker
# --------------------------------------------------------------------------


def test_tracker_needs_a_baseline_first():
    tracker = PrefixChurnTracker(rate_card=CARD)
    assert tracker.observe(_msgs("a", "b")) is None
    assert tracker.observe(_msgs("a", "b")) is not None


def test_tracker_compares_consecutive_requests():
    """Per-turn churn is a statement about adjacent requests, not about drift."""
    tracker = PrefixChurnTracker(rate_card=CARD)
    tracker.observe(_msgs("a", "b"))  # baselined
    first = tracker.observe(_msgs("a", "b", "c"))  # append: baseline advances
    second = tracker.observe(
        _msgs("a", "b", "d")
    )  # diverges from the advanced baseline
    assert first is not None and first.append_only
    assert second is not None
    assert second.diverged_at == 2
    assert second.stable_segments == 2


def test_tracker_advances_the_baseline_on_append():
    tracker = PrefixChurnTracker(rate_card=CARD)
    tracker.observe(_msgs("a"))
    tracker.observe(_msgs("a", "b"))
    report = tracker.observe(_msgs("a", "b", "c"))
    assert report is not None
    assert report.append_only
    assert report.stable_segments == 2


def test_tracker_summary_counts_stability():
    tracker = PrefixChurnTracker(rate_card=CARD)
    tracker.observe(_msgs("a"))
    tracker.observe(_msgs("a", "b"))
    tracker.observe(_msgs("a", "b", "c"))
    summary = tracker.summary()
    assert summary["observed"] == 2
    assert summary["append_only_turns"] == 2
    assert summary["stable_fraction"] == 1.0
    assert summary["head_divergences"] == 0
    assert summary["cache_saving"] > 0


def test_tracker_summary_is_empty_before_any_comparison():
    summary = PrefixChurnTracker().summary()
    assert summary == {"observed": 0, "append_only_turns": 0, "cache_saving": 0.0}


def test_tracker_reset_starts_a_new_session():
    tracker = PrefixChurnTracker(rate_card=CARD)
    tracker.observe(_msgs("a"))
    tracker.reset()
    assert tracker.observe(_msgs("a")) is None
    assert tracker.reports == ()


# --------------------------------------------------------------------------
# Verdict
# --------------------------------------------------------------------------


def test_classify_without_data():
    assert classify_churn([])["verdict"] == "no_data"


def test_classify_append_only():
    reports = [observe_prefix(_segments("a"), _segments("a", "b"), rate_card=CARD)]
    verdict = classify_churn(reports)
    assert verdict["verdict"] == "append_only"
    assert "fixed point" in verdict["advice"]


def test_classify_head_churn_advises_tail_placement():
    reports = [
        observe_prefix(
            segment_messages([{"role": "system", "content": "v1"}, *_msgs("t")]),
            segment_messages([{"role": "system", "content": "v2"}, *_msgs("t")]),
            rate_card=CARD,
        )
    ]
    verdict = classify_churn(reports)
    assert verdict["verdict"] == "head_churn"
    assert verdict["roles"] == ["system"]
    assert "turn tail" in verdict["advice"]


def test_classify_body_rewrite_is_not_flagged_as_broken():
    reports = [observe_prefix(_segments("a", "b"), _segments("a", "c"), rate_card=CARD)]
    verdict = classify_churn(reports)
    assert verdict["verdict"] == "body_rewrite"
    assert "Expected in moderation" in verdict["advice"]


# --------------------------------------------------------------------------
# Integration with the real composition path
# --------------------------------------------------------------------------


def test_turn_context_placement_keeps_the_stable_prefix_growing():
    """Pins the current design's real property, measured rather than assumed.

    ``_with_transient_context`` inserts user-role turn context immediately before
    the newest user message and folds developer/system context into the head
    block. Because each turn's transient block is discarded once the turn ends,
    the previous request can never be a strict prefix of the next one — so turns
    cannot be append-only. What matters is that the *stable* prefix keeps growing
    with the durable history instead of being reset, and that is what this pins.
    """
    from core.agent_runtime.runner import AgentRunner

    system = [{"role": "system", "content": "you are deepcode"}]
    tracker = PrefixChurnTracker(rate_card=CARD)

    views = []
    for turn in range(1, 5):
        history = list(system)
        for prior in range(1, turn):
            history.append({"role": "user", "content": f"task {prior}"})
            history.append({"role": "assistant", "content": f"answer {prior}"})
        history.append({"role": "user", "content": f"task {turn}"})
        views.append(
            AgentRunner._with_transient_context(
                history,
                ({"role": "user", "content": f"turn context {turn}"},),
            )
        )

    tracker.observe(views[0])
    reports = [tracker.observe(view) for view in views[1:]]
    assert all(report is not None for report in reports)

    stable = [report.stable_segments for report in reports if report is not None]
    assert stable == sorted(stable), stable  # the stable prefix never shrinks
    assert stable[-1] >= 3  # ...and it has grown past the system block
    # The churn is bounded to the tail, never the head: the head is stable.
    assert all(not report.head_diverged for report in reports if report is not None)
    assert classify_churn([r for r in reports if r])["verdict"] == "body_rewrite"


def test_volatile_developer_context_would_bust_the_head():
    """The actionable warning: role decides placement, placement decides cost.

    ``_with_transient_context`` folds developer/system-role context into the
    single leading system block. Content passed that way is head-positioned, so
    if it changes per turn the entire prefix is invalidated — which is why
    per-turn content must be passed with role ``user``.
    """
    from core.agent_runtime.runner import AgentRunner

    history = [
        {"role": "system", "content": "you are deepcode"},
        {"role": "user", "content": "task"},
    ]
    volatile = AgentRunner._with_transient_context(
        history, ({"role": "developer", "content": "now: 12:00:01"},)
    )
    stable = AgentRunner._with_transient_context(
        history, ({"role": "user", "content": "now: 12:00:01"},)
    )

    # Developer-role context lands in the head block...
    assert volatile[0]["role"] == "system"
    assert "12:00:01" in str(volatile[0]["content"])
    # ...while user-role context lands just before the request.
    assert stable[0]["content"] == "you are deepcode"
    assert len(stable) == 3
    assert "12:00:01" in str(stable[1]["content"])  # inserted before the request

    later = AgentRunner._with_transient_context(
        history + [{"role": "assistant", "content": "x"}],
        ({"role": "developer", "content": "now: 12:00:02"},),
    )
    head_report = observe_prefix(
        segment_messages(volatile), segment_messages(later), rate_card=CARD
    )
    assert head_report.head_diverged
    assert classify_churn([head_report])["verdict"] == "head_churn"


def test_stable_head_and_changing_tail_is_the_cheap_shape():
    """The shape the harness should aim for: volatile content only at the tail."""
    from core.agent_runtime.runner import AgentRunner

    system = [{"role": "system", "content": "you are deepcode"}]
    first = AgentRunner._with_transient_context(
        [*system, {"role": "user", "content": "task 1"}],
        ({"role": "user", "content": "ctx 1"},),
    )
    second = AgentRunner._with_transient_context(
        [
            *system,
            {"role": "user", "content": "task 1"},
            {"role": "assistant", "content": "a"},
        ],
        ({"role": "user", "content": "ctx 2"},),
    )
    report = observe_prefix(
        segment_messages(first), segment_messages(second), rate_card=CARD
    )
    assert not report.head_diverged
    assert report.stable_tokens > 0
