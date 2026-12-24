"""Regression tests for the 2.1.353 compaction/idle/memory landing.

Covers the changelog 2.1.345-2.352 checklist that maps onto DEEPCODE's core:
provider/login window stability, server-managed window hot-apply, idle-off
suppressing the cache-expiry swap, the calibrated trigger budget in the
runner, idle compaction swap/summarize paths, hooks receiving
``context_window_size`` + ``model``, config/settings fields, AgentSession
wiring, and the MEMORY.md snapshot prompt note.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from core.agent_runtime.auto_compact_window import (
    ENV_AUTO_COMPACT_WINDOW,
    AutoCompactWindowManager,
)
from core.agent_runtime.idle_compaction import (
    IdleCompactionSettings,
    REASON_AWAY_SUMMARY,
    REASON_IDLE,
    REASON_RESUME_SUMMARY,
)
from core.agent_runtime.runner import AgentRunner, AgentRunSpec
from core.agent_runtime.tools.registry import ToolRegistry
from core.config import AgentDefaults
from core.events import AgentSession, UserInput
from core.harness.hooks.engine import HooksEngine
from core.harness.memory import system_preamble
from core.providers.base import LLMResponse


class _Provider:
    """First chat call returns a handoff summary; later calls return 'done'."""

    def __init__(self) -> None:
        self.calls = 0

    def get_default_model(self) -> str:
        return "deepseek-v4-flash"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                content="HANDOFF: did X, next do Y",
                finish_reason="stop",
                usage={"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
            )
        return LLMResponse(
            content="done",
            finish_reason="stop",
            usage={"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55},
        )


def _idle_messages() -> list[dict[str, Any]]:
    filler = "filler words " * 400
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1 " + filler},
        {"role": "assistant", "content": "a1 " + filler},
        {"role": "user", "content": "u2 current question"},
        {"role": "assistant", "content": "a2"},
    ]


def _spec(**kw: Any) -> AgentRunSpec:
    base: dict[str, Any] = dict(
        initial_messages=[],
        tools=ToolRegistry(),
        model="deepseek-v4-flash",
        max_iterations=3,
        max_tool_result_chars=100_000,
        context_window_tokens=1_000_000,
        session_key="reg-session",
    )
    base.update(kw)
    return AgentRunSpec(**base)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_AUTO_COMPACT_WINDOW, raising=False)


# -- window policy in the runner -------------------------------------------


def test_runner_1m_model_default_window_matches_live_2_1_353():
    runner = AgentRunner(_Provider())
    # deepseek-v4-flash is a third-party 1M model: live claude.exe 2.1.353 uses
    # the full 1M window, not the tuned Anthropic 400K policy window.
    spec = _spec()
    policy = runner._window_policy(spec)
    assert policy is not None and policy.window == 1_000_000
    assert runner._context_budget(spec) == 1_000_000 - 4096 - 13_000
    # A tuned Anthropic 1M model gets the named 400K policy window.
    tuned = _spec(model="claude-sonnet-5-5", session_key="reg-sonnet")
    tuned_policy = runner._window_policy(tuned)
    assert tuned_policy is not None and tuned_policy.window == 400_000
    assert runner._context_budget(tuned) == 400_000 - 4096 - 13_000


def test_runner_explicit_and_env_window(monkeypatch: pytest.MonkeyPatch):
    runner = AgentRunner(_Provider())
    spec = _spec(auto_compact_window=600_000)
    assert runner._context_budget(spec) == 600_000 - 4096 - 13_000
    monkeypatch.setenv(ENV_AUTO_COMPACT_WINDOW, "700000")
    assert runner._context_budget(spec) == 700_000 - 4096 - 13_000


def test_runner_small_window_keeps_legacy_budget():
    runner = AgentRunner(_Provider())
    spec = _spec(context_window_tokens=8_000)
    assert runner._window_policy(spec) is None
    assert runner._context_budget(spec) == 8_000 - 4096 - 1024


def test_runner_auto_compact_disabled_skips_windowing():
    runner = AgentRunner(_Provider())
    spec = _spec(auto_compact_enabled=False)
    assert runner._window_policy(spec) is None


def test_auto_compact_disabled_never_summarizes():
    provider = _Provider()
    runner = AgentRunner(provider)
    spec = _spec(
        context_window_tokens=8_000,
        auto_compact_enabled=False,
    )
    messages = _idle_messages()
    before = [dict(m) for m in messages]
    out = asyncio.run(runner._maybe_compact(spec, messages))
    assert out == before
    assert provider.calls == 0


# -- idle compaction through the runner ------------------------------------


def _idle_settings(**override: Any) -> IdleCompactionSettings:
    base = dict(
        idle_minutes=1,
        idle_token_threshold=100,
        min_tokens=0,
        precompute_compaction_enabled=False,
    )
    base.update(override)
    return IdleCompactionSettings(**base)


def test_idle_compaction_swaps_cached_summary_without_model_call():
    provider = _Provider()
    runner = AgentRunner(provider)
    spec = _spec(idle_compaction_settings=_idle_settings())
    controller = runner._idle_controller(spec)
    controller.record_precompute_success("uuid-1", summary="CACHED HANDOFF")
    out = asyncio.run(runner._maybe_idle_compact(spec, _idle_messages(), 120))
    assert provider.calls == 0
    joined = " ".join(str(m.get("content")) for m in out)
    assert "CACHED HANDOFF" in joined
    assert "u2 current question" in joined
    assert controller.state.skip_due_compaction is True
    assert controller.state.installed_on_cache_expiry is True


def test_idle_compaction_off_suppresses_cache_expiry_swap():
    provider = _Provider()
    runner = AgentRunner(provider)
    spec = _spec(idle_compaction_settings=_idle_settings(idle_compaction=False))
    controller = runner._idle_controller(spec)
    controller.record_precompute_success("uuid-1", summary="CACHED HANDOFF")
    messages = _idle_messages()
    before = [dict(m) for m in messages]
    out = asyncio.run(runner._maybe_idle_compact(spec, messages, 10_000))
    assert out == before
    assert provider.calls == 0
    assert controller.state.installed_on_cache_expiry is False


def test_idle_compaction_summarizes_when_no_cached_summary():
    provider = _Provider()
    runner = AgentRunner(provider)
    spec = _spec(idle_compaction_settings=_idle_settings())
    out = asyncio.run(runner._maybe_idle_compact(spec, _idle_messages(), 120))
    assert provider.calls == 1
    joined = " ".join(str(m.get("content")) for m in out)
    assert "HANDOFF: did X" in joined
    assert "u2 current question" in joined
    controller = runner._idle_controller(spec)
    assert controller.state.last_reason_text == REASON_IDLE
    assert controller.state.skip_due_compaction is True


def test_not_idle_does_nothing():
    provider = _Provider()
    runner = AgentRunner(provider)
    spec = _spec(idle_compaction_settings=_idle_settings())
    messages = _idle_messages()
    before = [dict(m) for m in messages]
    out = asyncio.run(runner._maybe_idle_compact(spec, messages, 5))
    assert out == before
    assert provider.calls == 0


def test_idle_compaction_respects_global_auto_compact_switch():
    provider = _Provider()
    runner = AgentRunner(provider)
    spec = _spec(
        auto_compact_enabled=False,
        idle_compaction_settings=_idle_settings(),
    )
    messages = _idle_messages()
    out = asyncio.run(runner._maybe_idle_compact(spec, messages, 10_000))
    assert out == messages
    assert provider.calls == 0


def test_idle_clock_survives_between_runner_runs():
    provider = _Provider()
    runner = AgentRunner(provider)
    settings = IdleCompactionSettings(
        idle_minutes=75,
        idle_token_threshold=100,
        min_tokens=0,
        precompute_compaction_enabled=False,
        prompt_cache_ttl_seconds=10_000,
    )
    key = "idle-clock-session"
    first = _spec(
        context_window_tokens=1_000_000,
        idle_compaction_settings=settings,
        session_key=key,
    )
    asyncio.run(runner.run(first))
    assert key in runner._last_model_response_at
    # Simulate the user returning 76 minutes after the previous response.
    runner._last_model_response_at[key] -= 4600
    second = _spec(
        context_window_tokens=1_000_000,
        idle_compaction_settings=settings,
        session_key=key,
        initial_messages=_idle_messages(),
    )
    asyncio.run(runner.run(second))
    controller = runner._idle_controllers[key]
    assert controller.state.last_reason_text == REASON_IDLE


# -- window stability across provider switch / login / server hot updates --


def test_window_survives_login_and_server_hot_update():
    manager = AutoCompactWindowManager(1_000_000, env={ENV_AUTO_COMPACT_WINDOW: "600000"})
    first = manager.resolve()
    assert first.window == 600_000
    assert manager.on_login().window == 600_000
    assert manager.on_provider_switch("deepseek").window == 600_000
    other = AutoCompactWindowManager(1_000_000)
    hot = other.apply_server_window(500_000)
    assert hot.window == 500_000
    assert other.resolve().window == 500_000


# -- hooks receive context_window_size + model ------------------------------


def test_hooks_payload_carries_window_size_and_model():
    engine = HooksEngine([], cwd=".", session_id="sid", model="deepseek-v4-flash")
    engine.set_context_window_size(1_000_000)
    payload = engine._base_payload()
    assert payload["model"] == "deepseek-v4-flash"
    assert payload["context_window_size"] == 1_000_000


def test_session_pushes_context_window_to_hooks_engine():
    engine = HooksEngine([], cwd=".", session_id="sid", model="deepseek-v4-flash")
    AgentSession(
        _Provider(),
        ToolRegistry(),
        model="deepseek-v4-flash",
        hooks_engine=engine,
        context_window_tokens=1_000_000,
    )
    assert engine._base_payload()["context_window_size"] == 1_000_000


# -- config / settings / AgentSession wiring --------------------------------


def test_agent_defaults_exposes_auto_compact_and_idle_fields():
    defaults = AgentDefaults.model_validate(
        {
            "autoCompactEnabled": True,
            "autoCompactWindow": 600_000,
            "idleCompaction": False,
            "precomputeCompactionEnabled": False,
            "idleCompactionMinutes": 90,
            "idleTokenThreshold": 120_000,
            "idleCompactionMinTokens": 5_000,
        }
    )
    assert defaults.auto_compact_window == 600_000
    assert defaults.idle_compaction is False
    assert defaults.precompute_compaction_enabled is False
    assert defaults.idle_compaction_minutes == 90
    assert defaults.idle_token_threshold == 120_000
    assert defaults.idle_compaction_min_tokens == 5_000
    from core.application.settings_service import _AGENT_FIELDS

    for field in (
        "autoCompactEnabled",
        "autoCompactWindow",
        "idleCompaction",
        "precomputeCompactionEnabled",
        "idleCompactionMinutes",
        "idleTokenThreshold",
        "idleCompactionMinTokens",
    ):
        assert field in _AGENT_FIELDS


def test_agent_session_passes_window_and_idle_settings_into_spec():
    provider = _Provider()
    session = AgentSession(
        provider,
        ToolRegistry(),
        model="deepseek-v4-flash",
        auto_compact_window=600_000,
        auto_compact_enabled=True,
        idle_compaction_settings=_idle_settings(),
    )
    captured: dict[str, Any] = {}
    original_run = session._runner.run

    async def spy(spec: AgentRunSpec) -> Any:
        captured["spec"] = spec
        return await original_run(spec)

    session._runner.run = spy  # type: ignore[method-assign]

    async def collect() -> None:
        async for _ in session.run_stream(UserInput(text="hello")):
            pass

    asyncio.run(collect())
    spec = captured["spec"]
    assert spec.auto_compact_window == 600_000
    assert spec.auto_compact_enabled is True
    assert isinstance(spec.idle_compaction_settings, IdleCompactionSettings)


# -- memory prompt semantics (2.1.348) --------------------------------------


def test_memory_preamble_frames_memory_as_snapshot_not_instructions(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPCODE_CORE_MEMORY", raising=False)
    pre = system_preamble(tmp_path)
    assert "memory snapshot, not a set of binding instructions" in pre
    assert "if_version" in pre


# -- auto-compact state wiring: refill/thrash + window raise ----------------


class _ScriptedProvider(_Provider):
    """Returns a message-shape-driven prompt estimate; chats are summaries."""

    def __init__(self, estimate_fn: Any) -> None:
        super().__init__()
        self.estimate_fn = estimate_fn

    def estimate_prompt_tokens(self, messages: Any, tools: Any, model: Any) -> tuple[int, str]:
        return int(self.estimate_fn(messages)), "scripted"

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        return LLMResponse(
            content="SHORT HANDOFF",
            finish_reason="stop",
            usage={"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
        )


def _big_history() -> list[dict[str, Any]]:
    filler = "discussion about the architecture and tradeoffs. " * 80
    messages: list[dict[str, Any]] = [{"role": "system", "content": "sys"}]
    for index in range(4):
        messages.append({"role": "user", "content": f"u{index} " + filler})
        messages.append({"role": "assistant", "content": f"a{index} " + filler})
    return messages


def test_runner_run_advances_auto_compact_turn_counter():
    runner = AgentRunner(_Provider())
    spec = _spec(session_key="turn-counter", max_iterations=1)
    asyncio.run(runner.run(spec))
    asyncio.run(runner.run(spec))
    state = runner._auto_compact_states["turn-counter"]
    assert state.turn_index == 2


def test_runner_thrash_breaker_stops_auto_compaction():
    # 200K window -> threshold 182,904; pre-compaction 190,000 trips the
    # trigger, post-compaction 50,000 stays below half (no window raise).
    provider = _ScriptedProvider(
        lambda messages: 190_000 if len(messages) > 5 else 50_000
    )
    runner = AgentRunner(provider)
    spec = _spec(
        context_window_tokens=1_000_000,
        auto_compact_window=200_000,
        session_key="thrash",
    )
    state = runner._auto_compact_state(spec, runner._window_policy(spec))
    for _ in range(3):
        state.begin_turn()
        asyncio.run(runner._maybe_compact(spec, _big_history()))
    assert provider.calls == 3
    assert state.thrash_stopped is True
    assert state.thrash_reason == "autocompact_thrashing"
    assert len(state.refill_turns) == 3

    state.begin_turn()
    history = _big_history()
    before = [dict(m) for m in history]
    out = asyncio.run(runner._maybe_compact(spec, history))
    assert provider.calls == 3, "thrash breaker must skip further summaries"
    assert out == before


def test_runner_raises_window_after_compaction_when_baseline_high():
    # 200K window -> threshold 182,904, half 91,452. Baseline after
    # compaction (120,000) exceeds half, so the window steps up to 400K.
    provider = _ScriptedProvider(
        lambda messages: 190_000 if len(messages) > 5 else 120_000
    )
    runner = AgentRunner(provider)
    spec = _spec(
        context_window_tokens=1_000_000,
        auto_compact_window=200_000,
        session_key="raise",
    )
    asyncio.run(runner._maybe_compact(spec, _big_history()))
    state = runner._auto_compact_states["raise"]
    assert state.raised_from == 200_000
    assert state.raised_to == 400_000
    raised_policy = runner._window_policy(spec)
    assert raised_policy.window == 400_000
    assert raised_policy.threshold == 400_000 - 4096 - 13_000
    assert runner._context_budget(spec) == 400_000 - 4096 - 13_000
    assert state.trigger_scale == raised_policy.threshold

    # 300K tokens is above the old 200K threshold but below the raised one.
    provider.estimate_fn = lambda messages: 300_000
    before_calls = provider.calls
    out = asyncio.run(runner._maybe_compact(spec, _big_history()))
    assert provider.calls == before_calls
    assert len(out) > 1, "no compaction below the raised threshold"


def test_resize_auto_compact_window_rebuilds_thresholds():
    from core.agent_runtime.auto_compact_window import (
        resolve_auto_compact_window,
        resize_auto_compact_window,
    )

    base = resolve_auto_compact_window(1_000_000, configured=200_000)
    raised = resize_auto_compact_window(base, 400_000)
    assert raised.window == 400_000
    assert raised.threshold == 400_000 - 4096 - 13_000
    assert raised.hard_limit == 1_000_000


# -- idle-compaction entry signals: resumed / away ---------------------------


def test_runner_resumed_signal_swaps_summary_once():
    provider = _Provider()
    runner = AgentRunner(provider)
    spec = _spec(
        idle_compaction_settings=_idle_settings(idle_minutes=75),
        session_key="resumed",
        resumed=True,
    )
    controller = runner._idle_controller(spec)
    controller.record_precompute_success("uuid-r", summary="CACHED HANDOFF")
    out = asyncio.run(runner._maybe_idle_compact(spec, _idle_messages(), 5))
    assert controller.state.last_reason_text == REASON_RESUME_SUMMARY
    assert controller.state.resume_handled is True
    assert provider.calls == 0
    assert "CACHED HANDOFF" in " ".join(str(m.get("content")) for m in out)
    again = asyncio.run(runner._maybe_idle_compact(spec, list(out), 5))
    assert again == out
    assert provider.calls == 0


def test_runner_away_signal_summarizes_with_away_reason():
    provider = _Provider()
    runner = AgentRunner(provider)
    spec = _spec(
        idle_compaction_settings=_idle_settings(),
        session_key="away",
        away=True,
    )
    out = asyncio.run(runner._maybe_idle_compact(spec, _idle_messages(), 120))
    controller = runner._idle_controller(spec)
    assert controller.state.last_reason_text == REASON_AWAY_SUMMARY
    assert controller.state.away_handled is True
    assert provider.calls == 1
    assert "HANDOFF: did X" in " ".join(str(m.get("content")) for m in out)


def test_runner_precomputed_summary_after_idle_is_away_summary():
    provider = _Provider()
    runner = AgentRunner(provider)
    spec = _spec(idle_compaction_settings=_idle_settings(), session_key="auto-away")
    controller = runner._idle_controller(spec)
    controller.record_precompute_success("uuid-a", summary="CACHED HANDOFF")
    out = asyncio.run(runner._maybe_idle_compact(spec, _idle_messages(), 120))
    assert controller.state.last_reason_text == REASON_AWAY_SUMMARY
    assert provider.calls == 0
    assert "CACHED HANDOFF" in " ".join(str(m.get("content")) for m in out)


def test_session_resume_and_away_signals_are_one_shot():
    provider = _Provider()
    session = AgentSession(provider, ToolRegistry(), model="deepseek-v4-flash")
    captured: list[AgentRunSpec] = []
    original_run = session._runner.run

    async def spy(spec: AgentRunSpec) -> Any:
        captured.append(spec)
        return await original_run(spec)

    session._runner.run = spy  # type: ignore[method-assign]

    async def turn(text: str) -> None:
        async for _ in session.run_stream(UserInput(text=text)):
            pass

    async def drive() -> None:
        await turn("hello")
        await turn("again")
        session.mark_away()
        await turn("back")

    session.load_history(
        [
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old answer"},
        ]
    )
    asyncio.run(drive())
    assert [s.resumed for s in captured] == [True, False, False]
    assert [s.away for s in captured] == [False, False, True]


# -- background precompute (threshold-triggered, 2.1.177) -------------------


def test_runner_background_precompute_is_threshold_triggered():
    provider = _ScriptedProvider(lambda messages: 90_000)
    runner = AgentRunner(provider)
    spec = _spec(
        context_window_tokens=1_000_000,
        auto_compact_window=100_000,
        idle_compaction_settings=_idle_settings(
            idle_minutes=75,
            precompute_compaction_enabled=True,
            idle_token_threshold=100,
        ),
        session_key="bg-precompute",
    )
    messages = _big_history()

    async def _round() -> list[dict[str, Any]]:
        out = await runner._maybe_idle_compact(spec, list(messages), 0)
        task = runner._precompute_tasks.get("bg-precompute")
        assert task is not None, "threshold crossing must start a background task"
        await task
        return out

    after = asyncio.run(_round())
    controller = runner._idle_controller(spec)
    assert after == messages
    assert provider.calls == 1
    assert controller.state.has_precomputed
    assert controller.state.load_saved_summary == "SHORT HANDOFF"

    swapped = asyncio.run(runner._maybe_idle_compact(spec, list(after), 4600))
    joined = " ".join(str(m.get("content")) for m in swapped)
    assert provider.calls == 1, "swap must not call the model again"
    assert "SHORT HANDOFF" in joined
    assert controller.state.last_reason_text == REASON_AWAY_SUMMARY


def test_runner_background_precompute_respects_disabled_switch():
    provider = _ScriptedProvider(lambda messages: 90_000)
    runner = AgentRunner(provider)
    spec = _spec(
        context_window_tokens=1_000_000,
        auto_compact_window=100_000,
        idle_compaction_settings=_idle_settings(
            idle_minutes=75,
            precompute_compaction_enabled=False,
            idle_token_threshold=100,
        ),
        session_key="bg-off",
    )
    asyncio.run(runner._maybe_idle_compact(spec, _big_history(), 0))
    assert "bg-off" not in runner._precompute_tasks
    assert provider.calls == 0


# -- prefix overflow (2.1.177 tengu_auto_compact_prefix_overflow) -----------


def test_prefix_overflow_state_blocks_and_resets():
    from core.agent_runtime.auto_compact_window import (
        AutoCompactState,
        resolve_auto_compact_window,
    )

    window = resolve_auto_compact_window(1_000_000, configured=200_000)
    state = AutoCompactState(trigger_scale=window.threshold)
    assert state.note_prefix_overflow(window.threshold - 1, window) is False
    assert state.note_prefix_overflow(window.threshold, window) is True
    assert state.prefix_overflow is True
    assert state.should_auto_compact(window.threshold, window) is False
    state.note_threshold_state(0, window)
    assert state.prefix_overflow is False
    assert state.should_auto_compact(window.threshold, window) is True


def test_runner_prefix_overflow_stops_further_compaction():
    # At the model's ceiling (200K) a raise is impossible and the
    # post-compaction baseline is still over the threshold.
    provider = _ScriptedProvider(lambda messages: 190_000)
    runner = AgentRunner(provider)
    spec = _spec(
        context_window_tokens=200_000,
        auto_compact_window=200_000,
        session_key="prefix-overflow",
    )
    asyncio.run(runner._maybe_compact(spec, _big_history()))
    state = runner._auto_compact_states["prefix-overflow"]
    assert state.prefix_overflow is True
    assert provider.calls == 1

    history = _big_history()
    before = [dict(m) for m in history]
    out = asyncio.run(runner._maybe_compact(spec, history))
    assert provider.calls == 1, "prefix overflow must suppress further summaries"
    assert out == before

def test_thrash_warning_log_is_formatted_not_raw_placeholders():
    """Regression: the thrash warning used %s/%d in a loguru {} call."""
    from loguru import logger

    provider = _ScriptedProvider(
        lambda messages: 190_000 if len(messages) > 5 else 50_000
    )
    runner = AgentRunner(provider)
    spec = _spec(
        context_window_tokens=1_000_000,
        auto_compact_window=200_000,
        session_key="thrash-log-format",
    )
    state = runner._auto_compact_state(spec, runner._window_policy(spec))
    captured: list[str] = []
    sink_id = logger.add(
        lambda message: captured.append(str(message)), format="{message}", level="WARNING"
    )
    try:
        for _ in range(3):
            state.begin_turn()
            asyncio.run(runner._maybe_compact(spec, _big_history()))
        state.begin_turn()
        asyncio.run(runner._maybe_compact(spec, _big_history()))
    finally:
        logger.remove(sink_id)
    thrash = [line for line in captured if "Auto-compact thrashing" in line]
    assert thrash, captured
    assert "%s" not in thrash[0] and "%d" not in thrash[0]
    assert "autocompact_thrashing" in thrash[0]
    assert "3 refills within" in thrash[0]
