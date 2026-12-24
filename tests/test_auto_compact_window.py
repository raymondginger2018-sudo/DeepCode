"""Tests for the 2.1.353-calibrated auto-compaction window resolver."""

from __future__ import annotations

import pytest

from core.agent_runtime.auto_compact_window import (
    AutoCompactState,
    AutoCompactWindowManager,
    ENV_AUTO_COMPACT_WINDOW,
    MAX_CONFIGURED_WINDOW,
    MIN_CONFIGURED_WINDOW,
    POLICY_DEFAULT_WINDOW_1M,
    POLICY_MIN_WINDOW,
    PRECOMPUTE_FRACTION,
    STATE_BLOCKED,
    STATE_COMPACT,
    STATE_OK,
    STATE_WARN,
    SUMMARY_BUFFER_TOKENS,
    THRASH_CODE,
    THRASH_REFILL_LIMIT,
    maybe_raise_window,
    model_default_window,
    parse_configured_window,
    resolve_auto_compact_window,
    validate_model_policy_window,
)


def test_model_defaults_follow_live_2_1_353():
    # Tuned Anthropic 1M models keep the named 400K policy window; every other
    # model (deepseek-flash, unknown ids, 200K models) uses its own window.
    assert model_default_window(1_000_000, model_id="claude-sonnet-5-5") == POLICY_DEFAULT_WINDOW_1M == 400_000
    assert model_default_window(1_000_000, model_id="claude-haiku-5-5") == 400_000
    assert model_default_window(1_000_000) == 1_000_000
    assert model_default_window(1_000_000, model_id="deepseek-flash") == 1_000_000
    assert model_default_window(200_000) == 200_000
    with pytest.raises(ValueError):
        model_default_window(0)


def test_default_200k_thresholds():
    w = resolve_auto_compact_window(200_000, max_output_tokens=4096)
    assert w.window == 200_000
    assert w.configured is False
    assert w.source == "model"
    assert w.effective_window == 200_000 - 4096
    assert w.threshold == 200_000 - 4096 - SUMMARY_BUFFER_TOKENS
    assert w.precompute_threshold == min(
        int(w.effective_window * (1 - PRECOMPUTE_FRACTION)), w.threshold
    )
    assert w.warn_threshold == w.threshold - 20_000
    assert w.block_threshold == 200_000 - 3_000


def test_max_output_reserve_capped_at_20k():
    w = resolve_auto_compact_window(400_000, max_output_tokens=384_000)
    assert w.effective_window == 400_000 - 20_000
    assert w.threshold == 400_000 - 20_000 - 13_000


def test_env_override_wins_and_is_configured():
    w = resolve_auto_compact_window(
        1_000_000,
        env={ENV_AUTO_COMPACT_WINDOW: "600000"},
        max_output_tokens=16_000,
    )
    assert w.window == 600_000
    assert w.configured is True
    assert w.source == "env"
    assert w.threshold == 600_000 - 16_000 - 13_000


def test_resolution_priority_env_subagent_settings_server_model():
    model = 1_000_000
    w = resolve_auto_compact_window(
        model, configured=300_000, subagent_window=500_000, server_window=250_000
    )
    assert (w.window, w.source) == (500_000, "subagent")
    w = resolve_auto_compact_window(model, configured=300_000, server_window=250_000)
    assert (w.window, w.source) == (300_000, "settings")
    w = resolve_auto_compact_window(model, server_window=250_000)
    assert (w.window, w.source) == (250_000, "server")
    w = resolve_auto_compact_window(model)
    assert (w.window, w.source) == (1_000_000, "model")
    w = resolve_auto_compact_window(model, model_id="claude-sonnet-5-5")
    assert (w.window, w.source) == (400_000, "model")


def test_parse_configured_window_user_track():
    ok = parse_configured_window("400000")
    assert ok.valid and ok.value == 400_000
    assert parse_configured_window(100_000).valid
    assert parse_configured_window(1_000_000).valid
    assert not parse_configured_window(99_999).valid
    assert not parse_configured_window(1_000_001).valid
    assert not parse_configured_window("abc").valid
    assert not parse_configured_window(True).valid
    assert parse_configured_window("auto").is_auto
    assert parse_configured_window("auto").valid
    assert parse_configured_window(None).is_auto
    # Claude Code token shorthand: bare <1000 is thousands, k/m suffixes.
    assert parse_configured_window("200").value == 200_000
    assert parse_configured_window("500k").value == 500_000
    assert not parse_configured_window("1.5m").valid  # > 1M on this track


def test_model_policy_track_is_200k_exclusive_to_1m_inclusive():
    assert not validate_model_policy_window(200_000)
    assert validate_model_policy_window(200_001)
    assert validate_model_policy_window(1_000_000)
    assert not validate_model_policy_window(1_000_001)
    assert not validate_model_policy_window(True)
    assert MIN_CONFIGURED_WINDOW < POLICY_MIN_WINDOW


def test_auto_value_defers_to_model_default_and_invalid_falls_through():
    w = resolve_auto_compact_window(
        1_000_000, configured="auto", env={ENV_AUTO_COMPACT_WINDOW: "auto"}
    )
    assert w.window == 1_000_000 and w.configured is False
    w = resolve_auto_compact_window(
        1_000_000,
        env={ENV_AUTO_COMPACT_WINDOW: "nonsense"},
        configured=500_000,
    )
    assert w.window == 500_000 and w.source == "settings"
    assert any("env" in warning for warning in w.warnings)
    w = resolve_auto_compact_window(1_000_000, configured=12)
    assert w.window == 1_000_000
    assert any("settings" in warning for warning in w.warnings)
    # env "auto" defers to the next source (live 2.1.353), not the model default.
    w = resolve_auto_compact_window(
        1_000_000,
        configured=300_000,
        env={ENV_AUTO_COMPACT_WINDOW: "auto"},
    )
    assert (w.window, w.source) == (300_000, "settings")


def test_env_positive_values_clamp_to_user_window_track():
    # Live 2.1.353: env below 100k clamps to 100k; above the model window clamps
    # to the model window; non-positive input is ignored.
    low = resolve_auto_compact_window(
        1_000_000, configured=300_000, env={ENV_AUTO_COMPACT_WINDOW: "99999"}
    )
    assert (low.window, low.source) == (100_000, "env")
    high = resolve_auto_compact_window(
        1_000_000, configured=300_000, env={ENV_AUTO_COMPACT_WINDOW: "1500000"}
    )
    assert (high.window, high.source) == (1_000_000, "env")
    shorthand = resolve_auto_compact_window(
        1_000_000, configured=300_000, env={ENV_AUTO_COMPACT_WINDOW: "500k"}
    )
    assert shorthand.window == 500_000
    zero = resolve_auto_compact_window(
        1_000_000, configured=300_000, env={ENV_AUTO_COMPACT_WINDOW: "0"}
    )
    assert (zero.window, zero.source) == (300_000, "settings")
    assert any("env" in warning for warning in zero.warnings)


def test_cli_autocompact_flag_semantics():
    from core.agent_runtime.auto_compact_window import parse_autocompact_cli_value

    assert parse_autocompact_cli_value("auto") == "auto"
    assert parse_autocompact_cli_value("200") == 200_000
    assert parse_autocompact_cli_value("500k") == 500_000
    assert parse_autocompact_cli_value("1.5m") == 1_500_000
    with pytest.raises(ValueError):
        parse_autocompact_cli_value("99999")
    w = resolve_auto_compact_window(
        1_000_000, configured=300_000, cli_window=parse_autocompact_cli_value("200")
    )
    assert (w.window, w.source) == (200_000, "cli")


def test_pct_override_caps_threshold():
    w = resolve_auto_compact_window(400_000, max_output_tokens=4096, pct_override=50)
    assert w.threshold == 200_000
    w2 = resolve_auto_compact_window(400_000, max_output_tokens=4096, pct_override=99)
    assert w2.threshold == 400_000 - 4096 - 13_000


def test_state_transitions():
    w = resolve_auto_compact_window(200_000, max_output_tokens=4096)
    assert w.state_for(0) == STATE_OK
    assert w.state_for(w.warn_threshold) == STATE_WARN
    assert w.state_for(w.threshold) == STATE_COMPACT
    assert w.state_for(w.block_threshold) == STATE_BLOCKED


def test_thrash_stop_after_three_refills_in_three_turns():
    state = AutoCompactState(trigger_scale=1)
    w = resolve_auto_compact_window(200_000)
    for index in range(THRASH_REFILL_LIMIT):
        state.begin_turn()
        assert state.note_refill(100) is (index == THRASH_REFILL_LIMIT - 1)
    assert state.thrash_stopped is True
    assert state.thrash_reason == THRASH_CODE
    assert state.should_auto_compact(w.threshold, w) is False
    state.reset_thrash()
    assert state.should_auto_compact(w.threshold, w) is True


def test_refills_spread_beyond_window_do_not_stop():
    state = AutoCompactState(trigger_scale=1)
    state.begin_turn()
    state.note_refill(0)
    state.begin_turn()
    state.note_refill(0)
    for _ in range(5):
        state.begin_turn()
    state.note_refill(0)
    assert state.thrash_stopped is False


def test_window_raise_when_baseline_exceeds_half_trigger():
    w = resolve_auto_compact_window(1_000_000, configured=400_000)
    state = AutoCompactState(trigger_scale=w.threshold)
    assert maybe_raise_window(state, w, w.threshold // 2) is None
    raise_result = maybe_raise_window(state, w, w.threshold // 2 + 1)
    assert raise_result is not None
    assert raise_result.from_window == 400_000
    assert raise_result.to_window == 1_000_000
    assert state.raised_from == 400_000 and state.raised_to == 1_000_000


def test_window_raise_from_200k_goes_to_400k_on_1m_model():
    w = resolve_auto_compact_window(1_000_000, configured=200_000)
    state = AutoCompactState(trigger_scale=w.threshold)
    raise_result = maybe_raise_window(state, w, w.threshold)
    assert raise_result is not None
    assert raise_result.to_window == 400_000


def test_window_raise_noop_at_model_ceiling():
    w = resolve_auto_compact_window(1_000_000, configured=1_000_000)
    state = AutoCompactState(trigger_scale=w.threshold)
    assert maybe_raise_window(state, w, w.threshold) is None


def test_manager_provider_switch_and_login_keep_configured_window():
    manager = AutoCompactWindowManager(
        1_000_000, env={ENV_AUTO_COMPACT_WINDOW: "600000"}, max_output_tokens=16_000
    )
    first = manager.resolve()
    assert first.window == 600_000
    after_switch = manager.on_provider_switch("deepseek", model="deepseek-v4-pro")
    assert after_switch.window == 600_000
    assert after_switch.source == "env"
    after_login = manager.on_login(provider="anthropic")
    assert after_login.window == 600_000
    assert manager.active is not None and manager.active.window == 600_000


def test_login_without_configured_keeps_model_default():
    manager = AutoCompactWindowManager(1_000_000, max_output_tokens=4096)
    assert manager.resolve().window == 1_000_000
    assert manager.on_login().window == 1_000_000
    tuned = AutoCompactWindowManager(
        1_000_000, max_output_tokens=4096, model_id="claude-sonnet-5-5"
    )
    assert tuned.resolve().window == 400_000
    assert tuned.on_login().window == 400_000


def test_server_managed_window_hot_apply_and_cold_start():
    manager = AutoCompactWindowManager(1_000_000)
    assert manager.resolve().window == 1_000_000
    hot = manager.apply_server_window(500_000)
    assert hot.window == 500_000 and hot.source == "server" and hot.configured
    # A later plain resolve keeps the hot server value.
    assert manager.resolve().window == 500_000
    cleared = manager.clear_server_window()
    assert cleared.window == 1_000_000 and cleared.source == "model"
    manager.apply_server_window(550_000)
    manager.reset()
    assert manager.resolve().window == 1_000_000
    # Cold start with no cached value still resolves cleanly.
    cold = AutoCompactWindowManager(1_000_000)
    assert cold.resolve().window == 1_000_000


def test_manager_can_exceed_configured_max_via_server():
    w = parse_configured_window(MAX_CONFIGURED_WINDOW)
    assert w.valid and w.value == MAX_CONFIGURED_WINDOW
