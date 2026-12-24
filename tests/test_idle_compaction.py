"""Tests for the 2.1.353-calibrated idle-compaction controller."""

from __future__ import annotations

from types import SimpleNamespace

from core.agent_runtime.idle_compaction import (
    ACTION_COMPACT_IDLE,
    ACTION_NONE,
    ACTION_SWAP_CACHED_SUMMARY,
    DEFAULT_IDLE_MINUTES,
    DEFAULT_IDLE_TOKEN_THRESHOLD,
    ENV_IDLE_COMPACT_MIN_TOKENS,
    ENV_IDLE_THRESHOLD_MINUTES,
    ENV_IDLE_TOKEN_THRESHOLD,
    FALLBACK_IDLE_MINUTES,
    IdleCompactionController,
    IdleCompactionSettings,
    MAX_IDLE_MINUTES,
    REASON_AWAY_SUMMARY,
    REASON_CACHE_EXPIRY,
    REASON_IDLE,
    REASON_RESUME_SUMMARY,
    USER_FACING_REASONS,
    resolve_idle_minutes,
    resolve_min_tokens,
    resolve_token_threshold,
)


def test_defaults_are_75_minutes_and_100k_tokens():
    assert DEFAULT_IDLE_MINUTES == 75
    assert DEFAULT_IDLE_TOKEN_THRESHOLD == 100_000
    assert MAX_IDLE_MINUTES == 5000
    assert resolve_idle_minutes() == 75
    assert resolve_token_threshold() == 100_000
    assert IdleCompactionSettings().idle_seconds == 75 * 60


def test_idle_minutes_parsing_caps_and_falls_back():
    assert resolve_idle_minutes("90") == 90
    assert resolve_idle_minutes(9999) == 5000
    assert resolve_idle_minutes("not-a-number") == FALLBACK_IDLE_MINUTES == 200
    assert resolve_idle_minutes(-5) == 200
    assert resolve_idle_minutes(0) == 200
    assert resolve_idle_minutes(10, env={ENV_IDLE_THRESHOLD_MINUTES: "45"}) == 45
    assert resolve_idle_minutes(
        10, env={ENV_IDLE_THRESHOLD_MINUTES: "bad"}
    ) == FALLBACK_IDLE_MINUTES


def test_token_threshold_and_min_tokens_env():
    assert resolve_token_threshold(50_000) == 50_000
    assert (
        resolve_token_threshold(50_000, env={ENV_IDLE_TOKEN_THRESHOLD: "250000"})
        == 250_000
    )
    assert resolve_token_threshold("oops") == DEFAULT_IDLE_TOKEN_THRESHOLD
    assert resolve_min_tokens(env={ENV_IDLE_COMPACT_MIN_TOKENS: "12345"}) == 12_345
    assert resolve_min_tokens("bad") > 0


def test_from_sources_mapping_namespace_and_env():
    settings = IdleCompactionSettings.from_sources(
        {"autoCompactEnabled": False, "idleCompaction": "off", "idleCompactionMinutes": 30}
    )
    assert settings.auto_compact_enabled is False
    assert settings.idle_compaction is False
    assert settings.idle_minutes == 30
    ns = SimpleNamespace(auto_compact_enabled=True, idle_compaction=True, idle_compaction_minutes=60)
    assert IdleCompactionSettings.from_sources(namespace=ns).idle_minutes == 60
    env_settings = IdleCompactionSettings.from_sources(
        {"idleCompactionMinutes": 30},
        env={ENV_IDLE_THRESHOLD_MINUTES: "120", ENV_IDLE_TOKEN_THRESHOLD: "50000"},
    )
    assert env_settings.idle_minutes == 120
    assert env_settings.idle_token_threshold == 50_000


def test_not_idle_returns_none():
    ctrl = IdleCompactionController()
    d = ctrl.decide(idle_seconds=60, tokens=500_000)
    assert d.action == ACTION_NONE
    assert d.details == "not_idle"


def test_below_token_threshold_returns_none():
    ctrl = IdleCompactionController()
    d = ctrl.decide(idle_seconds=10_000, tokens=99_999)
    assert d.action == ACTION_NONE
    assert "below_token_threshold" in (d.details or "")


def test_idle_without_saved_summary_requests_compaction():
    ctrl = IdleCompactionController()
    d = ctrl.decide(idle_seconds=76 * 60, tokens=150_000, cache_expired=False)
    assert d.action == ACTION_COMPACT_IDLE
    assert d.reason == "idle"
    assert d.reason_text == REASON_IDLE


def test_idle_cache_expired_uses_cache_expiry_reason():
    ctrl = IdleCompactionController()
    d = ctrl.decide(idle_seconds=76 * 60, tokens=150_000, cache_expired=True)
    assert d.action == ACTION_COMPACT_IDLE
    assert d.reason_text == REASON_CACHE_EXPIRY


def test_cached_expiry_defaults_from_prompt_cache_ttl():
    ctrl = IdleCompactionController(
        IdleCompactionSettings(idle_minutes=75, prompt_cache_ttl_seconds=3600)
    )
    # 75 min > 1h TTL -> expired by default.
    d = ctrl.decide(idle_seconds=75 * 60, tokens=150_000)
    assert d.reason_text == REASON_CACHE_EXPIRY


def test_precomputed_summary_is_swapped_not_resummarized():
    ctrl = IdleCompactionController()
    ctrl.record_precompute_success("uuid-1", summary="saved summary")
    d = ctrl.decide(idle_seconds=76 * 60, tokens=150_000, cache_expired=True)
    assert d.action == ACTION_SWAP_CACHED_SUMMARY
    assert d.reason == "cache_expiry"
    assert d.reason_text == REASON_CACHE_EXPIRY
    assert ctrl.state.installed_on_cache_expiry is True


def test_cache_expiry_swaps_held_summary_before_idle_threshold():
    # 2.1.353: once the prompt cache TTL (1h) has elapsed a held summary is
    # swapped in on the next turn without waiting for the 75-minute idle gate.
    ctrl = IdleCompactionController(
        IdleCompactionSettings(idle_minutes=75, prompt_cache_ttl_seconds=3600)
    )
    ctrl.record_precompute_success("uuid-1", summary="saved summary")
    d = ctrl.decide(idle_seconds=4000, tokens=150_000)
    assert d.action == ACTION_SWAP_CACHED_SUMMARY
    assert d.reason == "cache_expiry"
    assert d.reason_text == REASON_CACHE_EXPIRY
    assert ctrl.state.installed_on_cache_expiry is True


def test_idle_off_suppresses_cache_expiry_swap_too():
    settings = IdleCompactionSettings(idle_compaction=False)
    ctrl = IdleCompactionController(settings)
    ctrl.record_precompute_success("uuid-1", summary="saved summary")
    d = ctrl.decide(
        idle_seconds=10_000,
        tokens=500_000,
        has_precomputed_summary=True,
        cache_expired=True,
    )
    assert d.action == ACTION_NONE
    assert d.details == "idle_compaction_disabled"
    assert ctrl.state.installed_on_cache_expiry is False


def test_auto_compact_disabled_stops_everything():
    ctrl = IdleCompactionController(IdleCompactionSettings(auto_compact_enabled=False))
    d = ctrl.decide(idle_seconds=10_000, tokens=500_000, cache_expired=True)
    assert d.action == ACTION_NONE


def test_resumed_and_away_summary_reasons():
    ctrl = IdleCompactionController()
    d = ctrl.decide(idle_seconds=5, tokens=150_000, resumed=True)
    assert d.action == ACTION_COMPACT_IDLE
    assert d.reason == "resume_summary"
    assert d.reason_text == REASON_RESUME_SUMMARY
    ctrl.record_precompute_success("u", summary="s")
    d = ctrl.decide(idle_seconds=76 * 60, tokens=150_000, away=True)
    assert d.action == ACTION_SWAP_CACHED_SUMMARY
    assert d.reason_text == REASON_AWAY_SUMMARY
    assert set(USER_FACING_REASONS) == {
        REASON_IDLE,
        REASON_CACHE_EXPIRY,
        REASON_AWAY_SUMMARY,
        REASON_RESUME_SUMMARY,
    }


def test_precompute_gating_and_failure_breaker():
    ctrl = IdleCompactionController(
        IdleCompactionSettings(failure_breaker_threshold=3)
    )
    assert ctrl.should_precompute(50_000, precompute_threshold=100_000) is False
    assert ctrl.should_precompute(200_000, precompute_threshold=100_000) is True
    ctrl.record_precompute_started("src-key")
    assert ctrl.state.precompute_source_key == "src-key"
    ctrl.record_precompute_failure("timeout")
    ctrl.record_precompute_failure("timeout")
    assert ctrl.state.failure_breaker_open is False
    ctrl.record_precompute_failure("timeout")
    assert ctrl.state.failure_breaker_open is True
    assert ctrl.state.precomputed_failure_cause == "timeout"
    assert ctrl.should_precompute(500_000, precompute_threshold=100_000) is False
    d = ctrl.decide(idle_seconds=10_000, tokens=500_000)
    assert d.action == ACTION_NONE
    assert d.details == "failure_breaker_open"
    assert ctrl.state.breaker_skipped is True


def test_precompute_success_clears_failure_state():
    ctrl = IdleCompactionController()
    ctrl.record_precompute_failure("boom")
    ctrl.note_message()
    assert ctrl.state.messages_since_precompute == 1
    ctrl.record_precompute_success("uuid-2", summary="fresh")
    assert ctrl.state.precomputed_at_uuid == "uuid-2"
    assert ctrl.state.precomputed_failure_cause is None
    assert ctrl.state.messages_since_precompute == 0
    assert ctrl.state.failure_breaker_open is False
    assert ctrl.state.has_precomputed is True


def test_rehydrate_and_skip_due_compaction():
    ctrl = IdleCompactionController()
    ctrl.rehydrate_saved_summary("old summary")
    assert ctrl.state.precompute_rehydrated is True
    assert ctrl.state.load_saved_summary == "old summary"
    assert ctrl.state.has_precomputed is True
    assert ctrl.consume_skip_due() is False
    ctrl.mark_idle_compaction_applied(REASON_IDLE)
    assert ctrl.state.skip_due_compaction is True
    assert ctrl.state.installed_on_cache_expiry is True
    assert ctrl.state.precomputed_at_uuid is None
    assert ctrl.consume_skip_due() is True
    assert ctrl.consume_skip_due() is False


def test_precompute_disabled_switch():
    ctrl = IdleCompactionController(
        IdleCompactionSettings(precompute_compaction_enabled=False)
    )
    assert ctrl.should_precompute(500_000, precompute_threshold=100_000) is False
    d = ctrl.decide(
        idle_seconds=76 * 60,
        tokens=150_000,
        precompute_threshold=100_000,
        cache_expired=False,
    )
    assert d.precompute_eligible is False
    # Compaction itself still fires.
    assert d.action == ACTION_COMPACT_IDLE
