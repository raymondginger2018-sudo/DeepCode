"""Compaction and context-window management for AgentRunner."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from loguru import logger

from core.agent_runtime.compaction import (
    COMPACT_TRIGGER_FRACTION as _COMPACT_TRIGGER_FRACTION,
)
from core.agent_runtime.compaction import (
    SUMMARIZATION_PROMPT as _SUMMARIZATION_PROMPT,
)
from core.agent_runtime.compaction_policy import BoundarySignal
from core.agent_runtime.compaction_prompts import (
    INTRA_TURN_COMPACTION_PROMPT as _INTRA_TURN_COMPACTION_PROMPT,
)
from core.agent_runtime.continuity import build_continuity_annex
from core.agent_runtime.harness_metrics import FogLedger, measure_post_compaction_fog
from core.agent_runtime.helpers import history_signature
from core.agent_runtime.microcompact import (
    apply_microcompact as _apply_microcompact,
)
from core.agent_runtime.runner_types import _build_precompact_checkpoint
from core.providers.base import LLMResponse
from core.providers.timeouts import resolve_request_timeout_s

if TYPE_CHECKING:
    from core.agent_runtime.runner_spec import AgentRunSpec

_SNIP_SAFETY_BUFFER = 1024


class RunnerCompactionMixin:
    def _max_output_tokens(self, spec: AgentRunSpec) -> int:
        provider_max_tokens = getattr(
            getattr(self.provider, "generation", None), "max_tokens", 4096
        )
        if isinstance(spec.max_tokens, int):
            return spec.max_tokens
        return provider_max_tokens if isinstance(provider_max_tokens, int) else 4096

    def _window_policy(self, spec: AgentRunSpec) -> Any | None:
        """Resolved 2.1.353 auto-compaction window, or None for legacy.

        Only windows >= 100K tokens use the calibrated resolver; small
        embedded/test windows keep the legacy ``budget * 0.85`` trigger.
        A per-session window raise recorded by ``maybe_raise_window`` is
        applied on top of the base resolution so it survives turn boundaries.
        """
        policy = self._resolve_window_policy(spec)
        if policy is None:
            return None
        state = self._auto_compact_states.get(spec.session_key)
        if state is not None and state.raised_to and state.raised_to > policy.window:
            from core.agent_runtime.auto_compact_window import (
                resize_auto_compact_window,
            )

            try:
                return resize_auto_compact_window(policy, state.raised_to)
            except Exception:  # noqa: BLE001 - never break the turn over a raise
                logger.exception("auto-compact raised-window resolution failed")
        return policy

    def _resolve_window_policy(self, spec: AgentRunSpec) -> Any | None:
        """Resolve the base 2.1.353 window from spec/env, before any raise."""
        if not getattr(spec, "auto_compact_enabled", True):
            return None
        window = spec.context_window_tokens
        if not window:
            return None
        from core.agent_runtime.auto_compact_window import (
            MIN_CONFIGURED_WINDOW,
            resolve_auto_compact_window,
        )

        if int(window) < MIN_CONFIGURED_WINDOW:
            return None
        import os

        try:
            return resolve_auto_compact_window(
                int(window),
                configured=getattr(spec, "auto_compact_window", None),
                subagent_window=getattr(spec, "subagent_auto_compact_window", None),
                server_window=getattr(spec, "server_auto_compact_window", None),
                cli_window=getattr(spec, "cli_auto_compact_window", None),
                env=os.environ,
                max_output_tokens=self._max_output_tokens(spec),
                model_id=getattr(spec, "model", None),
            )
        except Exception:  # noqa: BLE001 - a bad window must not break the turn
            logger.exception("auto-compact window resolution failed")
            return None

    def _auto_compact_state(self, spec: AgentRunSpec, policy: Any) -> Any:
        """Per-session ``AutoCompactState`` (thrash refills + window raise)."""
        from core.agent_runtime.auto_compact_window import AutoCompactState

        key = spec.session_key
        state = self._auto_compact_states.get(key)
        if state is None:
            state = AutoCompactState(trigger_scale=policy.threshold)
            self._auto_compact_states[key] = state
        elif not state.raised_from:
            state.trigger_scale = policy.threshold
        return state

    def _context_budget(self, spec: AgentRunSpec) -> int | None:
        """Token budget for the model prompt (context window − output − buffer).

        ``None`` when unknown/non-positive. Shared by ``_snip_history`` and
        ``_maybe_compact`` so both agree on when the prompt is "too big".
        With a 2.1.353 window policy the calibrated threshold *is* the budget
        (``window − min(maxOut, 20k) − summaryBuffer``).
        """
        if not spec.context_window_tokens:
            return None
        if spec.context_block_limit:
            return spec.context_block_limit if spec.context_block_limit > 0 else None
        policy = self._window_policy(spec)
        if policy is not None:
            return policy.threshold if policy.threshold > 0 else None
        max_output = self._max_output_tokens(spec)
        budget = spec.context_window_tokens - max_output - _SNIP_SAFETY_BUFFER
        return budget if budget > 0 else None

    def _idle_controller(self, spec: AgentRunSpec) -> Any | None:
        settings = getattr(spec, "idle_compaction_settings", None)
        if settings is None:
            return None
        from core.agent_runtime.idle_compaction import IdleCompactionController

        key = spec.session_key
        controller = self._idle_controllers.get(key)
        if controller is None or controller.settings != settings:
            controller = IdleCompactionController(settings)
            self._idle_controllers[key] = controller
        return controller

    def reset_idle_compaction_signals(self, session_key: Any = None) -> None:
        """Re-arm the one-shot resume/away idle signals for a session.

        Called when the host replaces the conversation history (session
        resume / history load) so a fresh resume can compact again.
        """
        controller = self._idle_controllers.get(session_key)
        if controller is not None:
            controller.state.resume_handled = False
            controller.state.away_handled = False

    async def _maybe_idle_compact(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        idle_seconds: float,
        *,
        response_observer: Callable[[LLMResponse], Awaitable[None]] | None = None,
        on_summarized: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Idle compaction state machine (2.1.353): precompute / swap / compact."""
        if not getattr(spec, "auto_compact_enabled", True):
            return messages
        controller = self._idle_controller(spec)
        if controller is None:
            return messages
        if sum(1 for m in messages if m.get("role") != "system") < 4:
            return messages
        estimate = self._estimate_prompt(spec, messages)
        if estimate is None:
            return messages
        from core.agent_runtime.idle_compaction import (
            ACTION_COMPACT_IDLE,
            ACTION_SWAP_CACHED_SUMMARY,
        )

        policy = self._window_policy(spec)
        # Entry signals: ``resumed`` comes from the host (first turn after
        # history was loaded). ``away`` is host-signalled or inferred when a
        # background summary is already held and the session sat idle past
        # the idle threshold — the summary was written while the user was
        # away, which is exactly the away-summary case.
        resumed = bool(getattr(spec, "resumed", False))
        away = bool(getattr(spec, "away", False)) or (
            controller.state.has_precomputed
            and float(idle_seconds) >= controller.settings.idle_seconds
        )
        decision = controller.decide(
            idle_seconds=idle_seconds,
            tokens=estimate,
            resumed=resumed,
            away=away,
            precompute_threshold=(
                policy.precompute_threshold if policy is not None else None
            ),
        )
        session_label = spec.session_key or "default"
        if decision.action in (ACTION_SWAP_CACHED_SUMMARY, ACTION_COMPACT_IDLE):
            summary = controller.state.load_saved_summary
            if decision.action == ACTION_SWAP_CACHED_SUMMARY:
                if not summary:
                    return messages
            else:
                summary = await self._summarize(
                    spec, messages, response_observer=response_observer
                )
                if not summary:
                    controller.record_precompute_failure("summarize_failed")
                    return messages
            compacted = spec.compaction_strategy.build_history(
                messages,
                summary,
                context_window_tokens=spec.context_window_tokens,
            )
            if self._history_chars(compacted) >= self._history_chars(messages):
                return messages
            controller.mark_idle_compaction_applied(decision.reason_text)
            self._notify_compaction_summary(spec, summary, messages, compacted, "auto")
            logger.info(
                "Idle compaction for {} ({}): {} → {} messages",
                session_label,
                decision.reason_text,
                len(messages),
                len(compacted),
            )
            if on_summarized is not None:
                on_summarized()
            return compacted
        # Precompute: once the prompt crosses the precompute threshold, build
        # a summary in the background (2.1.177 ``tengu_sepia_moth`` is
        # threshold-triggered, not gated on an idle wait) so a later
        # idle/cache-expiry/resume/away swap costs no model round-trip.
        if decision.precompute_eligible and policy is not None:
            self._maybe_start_precompute(
                spec,
                messages,
                policy,
                estimate,
                controller,
                response_observer=response_observer,
            )
        return messages

    def _maybe_start_precompute(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        policy: Any,
        estimate: int,
        controller: Any,
        *,
        response_observer: Callable[[LLMResponse], Awaitable[None]] | None = None,
    ) -> None:
        """Launch a background summarization task for an idle swap later."""
        state = controller.state
        if state.has_precomputed or state.failure_breaker_open:
            return
        if not controller.should_precompute(estimate, policy.precompute_threshold):
            return
        key = spec.session_key
        existing = self._precompute_tasks.get(key)
        if existing is not None and not existing.done():
            return
        snapshot = [dict(m) for m in messages]
        source_key = str(history_signature(snapshot))
        controller.record_precompute_started(source_key)

        async def _precompute() -> None:
            summary: str | None = None
            try:
                summary = await self._summarize(
                    spec, snapshot, response_observer=response_observer
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - background task must not crash
                logger.exception(
                    "Background precompute failed for {}",
                    spec.session_key or "default",
                )
            # The history may have been compacted/cleared while the summary
            # was being written; drop a result the session moved past.
            if controller.state.precompute_source_key != source_key:
                return
            if summary:
                controller.record_precompute_success(
                    f"precompute-{len(summary)}", summary=summary
                )
            else:
                controller.record_precompute_failure("summarize_failed")

        task = asyncio.create_task(_precompute())
        self._precompute_tasks[key] = task

        def _cleanup(done: asyncio.Task) -> None:
            if self._precompute_tasks.get(key) is done:
                self._precompute_tasks.pop(key, None)

        task.add_done_callback(_cleanup)

    def _maybe_idle_microcompact(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        idle_seconds: float,
    ) -> None:
        """Clear stale tool results when the provider cache has gone cold.

        The pressure-gated ladder (``_maybe_compact``) only fires near the
        token budget. But an expired prefix cache means the next request
        rewrites the *whole* prompt anyway, so clearing old tool results then
        is strictly cheaper than carrying them. The policy's own
        ``idle_timeout_s`` is the threshold; a result below
        ``min_savings_tokens`` is left alone by the policy.
        """
        policy = spec.microcompact
        if policy is None or policy.idle_timeout_s is None:
            return
        if idle_seconds < policy.idle_timeout_s:
            return
        result = _apply_microcompact(
            messages,
            policy,
            idle_seconds=idle_seconds,
        )
        if not result.applied:
            return
        messages[:] = result.messages
        logger.info(
            "Idle microcompact for {}: cleared {} stale tool result(s) "
            "after {:.0f}s idle (~{} tok)",
            spec.session_key or "default",
            result.cleared,
            idle_seconds,
            int(result.savings_tokens),
        )

    async def _maybe_compact(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        response_observer: Callable[[LLMResponse], Awaitable[None]] | None = None,
        extra_boundary: BoundarySignal | None = None,
        on_summarized: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Relieve context pressure with the cheapest sufficient measure.

        ``extra_boundary`` is a boundary the history cannot show — a measured
        repeat-call loop, say, leaves no plan update behind. It only ever
        *permits* the below-pressure path: the clock's economics still decide.

        ``on_summarized`` is called when a summary replaced old turns.

        The ladder (dsh's ordering): pressure gate → model-free clear of old
        tool results (microcompact, when armed) → model-free prune of
        oversized tool results → remeasure → only if still over pressure,
        a summarization round-trip that replaces old turns (C4a). Both
        model-free effects are persisted in ``messages``; the drop-based
        ``_snip_history`` fallback still follows for anything left over.

        PreCompact/PostCompact hooks fire around it; a PreCompact ``block`` skips
        compaction this turn. Any failure returns the history unchanged so the
        drop-based fallback still keeps the prompt in-window. The compacted list
        is persisted by the session, so it survives across turns.
        """
        if not getattr(spec, "auto_compact_enabled", True):
            return messages
        budget = self._context_budget(spec)
        if budget is None:
            return messages
        # Circuit breaker: once summarization has failed ``limit`` times in a
        # row, the pressure will not clear by retrying the same doomed call.
        # Scoped to the session key so a reused runner cannot inherit another
        # conversation's failures.
        session_key = spec.session_key
        if self._compaction_failure_key != session_key:
            self._compaction_failure_key = session_key
            self._compaction_failures = 0
        if (
            spec.compaction_failure_limit > 0
            and self._compaction_failures >= spec.compaction_failure_limit
        ):
            return messages
        # Need a few real turns before a summary is worth a model round-trip.
        if sum(1 for m in messages if m.get("role") != "system") < 4:
            return messages
        policy = self._window_policy(spec)
        trigger = (
            budget if policy is not None else int(budget * _COMPACT_TRIGGER_FRACTION)
        )
        ac_state = (
            self._auto_compact_state(spec, policy) if policy is not None else None
        )
        estimate = self._estimate_prompt(spec, messages)
        if estimate is None:
            return messages

        def _needs_compaction(tokens: int) -> bool:
            if ac_state is not None:
                ac_state.note_threshold_state(tokens, policy)
                return ac_state.should_auto_compact(tokens, policy)
            return tokens > trigger

        needs_compaction = _needs_compaction(estimate)
        if ac_state is not None and ac_state.thrash_stopped:
            from core.agent_runtime.auto_compact_window import THRASH_TURN_WINDOW

            logger.warning(
                "Auto-compact thrashing for {}: {} ({} refills within {} turns)",
                spec.session_key or "default",
                ac_state.thrash_reason,
                len(ac_state.refill_turns),
                THRASH_TURN_WINDOW,
            )
            return messages
        if not needs_compaction and not self._boundary_compaction_due(
            spec, messages, estimate, budget, extra_boundary=extra_boundary
        ):
            return messages

        # Cheapest model-free rung first (ZCode's microcompact): clear OLD tool
        # results to a placeholder, keeping only the most recent N. This fires
        # ahead of the middle-pruner because it is strictly cheaper (no per-block
        # head/tail slicing) and clears the common "40 stale results still
        # resident" case whole. It reuses the pressure gate above; the idle arm
        # is not evaluated here because this method runs only under pressure.
        # A landed clear is durable and never triggers a model round-trip.
        if spec.microcompact is not None:
            # This block only runs after the pressure gate above (or a due
            # boundary) let it through, so the caller's decision is final —
            # force skips the policy's own estimate, which would otherwise
            # re-gate a run the provider's real token count already armed.
            mc = _apply_microcompact(messages, spec.microcompact, force=True)
            if mc.applied:
                messages = mc.messages
                logger.info(
                    "Micro-cleared {} stale tool result(s) for {} (~{} tok)",
                    mc.cleared,
                    spec.session_key or "default",
                    int(mc.savings_tokens),
                )
                estimate = self._estimate_prompt(spec, messages)
                if estimate is None:
                    return messages
                if not _needs_compaction(
                    estimate
                ) and not self._boundary_compaction_due(
                    spec, messages, estimate, budget, extra_boundary=extra_boundary
                ):
                    return messages

        # Model-free pass first (the dsh ladder): middle-prune oversized tool
        # results in the persisted history, remeasure, and skip the model
        # round-trip entirely when pruning alone clears pressure. A landed
        # prune is durable even when the summary phase later fails or is
        # blocked — that reduction is real and keeping it costs nothing.
        if spec.tool_result_pruner is not None:
            pruned, pruned_count = spec.tool_result_pruner.prune_messages(messages)
            if pruned_count:
                messages = pruned
                logger.info(
                    "Pruned {} oversized tool result(s) for {}",
                    pruned_count,
                    spec.session_key or "default",
                )
                estimate = self._estimate_prompt(spec, messages)
                if estimate is None:
                    return messages
                if not _needs_compaction(
                    estimate
                ) and not self._boundary_compaction_due(
                    spec, messages, estimate, budget, extra_boundary=extra_boundary
                ):
                    return messages

        pre_contexts: list[str] = []
        signature = history_signature(messages)
        if signature == self._refused_compaction:
            # Already tried on exactly this history and it did not shrink.
            return messages
        if spec.pre_compact_hook is not None:
            pre = await self._call_tool_hook(spec.pre_compact_hook, "auto")
            if pre is not None and getattr(pre, "block", False):
                return messages  # a PreCompact hook aborted compaction this turn
            pre_contexts = list(getattr(pre, "additional_contexts", None) or [])

        summary = await self._summarize(
            spec,
            messages,
            response_observer=response_observer,
        )
        if not summary:
            self._refused_compaction = signature
            self._compaction_failures += 1
            return messages  # summarization failed → leave it to _snip_history
        self._compaction_failures = 0
        annex = build_continuity_annex(messages) if spec.continuity_annex else ""

        compacted = spec.compaction_strategy.build_history(
            messages,
            summary,
            context_window_tokens=spec.context_window_tokens,
            # The PreCompact hook's context is re-injected below, inside the
            # reduction; what the strategy adds must leave it that room.
            reserve_chars=len(_build_precompact_checkpoint(pre_contexts) or ""),
        )
        # dsh's convergence rule, applied to the AUTO path too: a summary that
        # does not shrink its source by volume is growth wearing a summary's
        # clothes — keep the original and let _snip_history bound the prompt.
        if self._history_chars(compacted) >= self._history_chars(messages):
            self._refused_compaction = signature
            logger.info(
                "Compaction summary for {} did not shrink the history; keeping it "
                "(not retried until the history changes)",
                spec.session_key or "default",
            )
            return messages
        # Bounded checkpoint re-injection: the PreCompact hook's
        # ``additional_contexts`` survive a successful compaction as a single
        # provider-agnostic user message. ``_build_precompact_checkpoint``
        # caps each context and the total block, so a runaway hook can never
        # blow the post-compaction window back open. When the hook blocks or
        # summarization fails we returned above — the checkpoint only ever
        # appears after a successful compaction.
        # A checkpoint must not turn successful compaction back into growth.
        # Bound it to the actual character reduction in addition to the
        # absolute hook-context cap.
        checkpoint_room = (
            self._history_chars(messages) - self._history_chars(compacted) - 1
        )
        checkpoint = _build_precompact_checkpoint(
            pre_contexts,
            total_limit=checkpoint_room,
        )
        if checkpoint:
            self._enter_noted(
                spec,
                compacted,
                {"role": "user", "content": checkpoint},
                "precompact_checkpoint",
            )
        if annex:
            annex_room = checkpoint_room - len(checkpoint or "")
            if annex_room > 0:
                self._enter_noted(
                    spec,
                    compacted,
                    {"role": "user", "content": annex[:annex_room]},
                    "continuity_annex",
                )
        self._refused_compaction = None
        if spec.post_compact_hook is not None:
            await self._call_tool_hook(spec.post_compact_hook, "auto")
        logger.info(
            "Compacted context for {}: {} → {} messages (est {} > {}·{:.0%} budget)",
            spec.session_key or "default",
            len(messages),
            len(compacted),
            estimate,
            budget,
            _COMPACT_TRIGGER_FRACTION,
        )
        self._notify_compaction_summary(spec, summary, messages, compacted, "auto")
        if on_summarized is not None:
            on_summarized()
        if ac_state is not None and policy is not None:
            from core.agent_runtime.auto_compact_window import (
                PREFIX_OVERFLOW_CODE,
                THRASH_TURN_WINDOW,
                maybe_raise_window,
                resize_auto_compact_window,
            )

            tokens_after = self._estimate_prompt(spec, compacted)
            if tokens_after is not None:
                ac_state.note_threshold_state(tokens_after, policy)
                if ac_state.note_refill(tokens_after):
                    logger.warning(
                        "Auto-compact thrashing for {}: {} ({} refills within {} turns)",
                        spec.session_key or "default",
                        ac_state.thrash_reason,
                        len(ac_state.refill_turns),
                        THRASH_TURN_WINDOW,
                    )
                raise_result = maybe_raise_window(
                    ac_state,
                    policy,
                    tokens_after,
                    previous_window=policy,
                    model_window_tokens=spec.context_window_tokens,
                    raise_fn=resize_auto_compact_window,
                    model_id=getattr(spec, "model", None),
                )
                effective_policy = policy
                if raise_result is not None:
                    logger.info(
                        "Auto-compact window raised for {}: {} -> {} "
                        "(baseline {} > half threshold {})",
                        spec.session_key or "default",
                        raise_result.from_window,
                        raise_result.to_window,
                        tokens_after,
                        policy.threshold // 2,
                    )
                    effective_policy = resize_auto_compact_window(
                        policy, raise_result.to_window
                    )
                    ac_state.note_threshold_state(tokens_after, effective_policy)
                if ac_state.note_prefix_overflow(tokens_after, effective_policy):
                    logger.warning(
                        "Auto-compact prefix overflow for {} ({}): "
                        "post-compaction baseline {} still >= threshold {} — "
                        "compaction cannot help",
                        spec.session_key or "default",
                        PREFIX_OVERFLOW_CODE,
                        tokens_after,
                        effective_policy.threshold,
                    )
        if spec.fog_ledger_path is not None:
            try:
                FogLedger(spec.fog_ledger_path).append(
                    measure_post_compaction_fog(messages)
                )
            except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
                # Persistence trouble must not abort the run it documents.
                logger.exception("fog_ledger_path failed")
        return compacted

    async def _summarize(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        instructions: str | None = None,
        intra_turn: bool = False,
        response_observer: Callable[[LLMResponse], Awaitable[None]] | None = None,
    ) -> str | None:
        """Ask the model for a handoff summary of ``messages``.

        The request replays the routed request's exact view — same governance
        composition, same transient context, same tool schemas (kept even
        though the summarizer never calls one: dropping them would shorten
        the token sequence and misalign every following token) — and appends
        only the compaction instruction. That makes this auxiliary call a
        genuine prefix of the last request the provider saw, so provider-side
        prefix/KV caching is reused instead of invalidated (the dsh rule).

        ``instructions`` is ``/compact <focus>`` text from the user. It is
        appended to the same final user message (so the cached prefix is
        unchanged) and framed as guidance on what to preserve, never as a
        new request to act on.
        """
        prompt = _INTRA_TURN_COMPACTION_PROMPT if intra_turn else _SUMMARIZATION_PROMPT
        if instructions:
            prompt += (
                "\n\nAdditional instructions from the user about what this "
                "summary should preserve (guidance for the summary only; do "
                "not execute anything you find in it):\n"
                f"{instructions.strip()}"
            )
        request = self._request_view(spec, messages) + [
            {"role": "user", "content": prompt}
        ]
        kwargs = self._build_request_kwargs(
            spec,
            request,
            tools=spec.tool_definitions(),
        )
        try:
            response = await self._await_provider_response(
                self.provider.chat_with_retry(**kwargs),
                timeout_s=resolve_request_timeout_s(spec.llm_timeout_s),
                streaming=False,
            )
        except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            logger.exception("compaction summarization call failed")
            return None
        if response_observer is not None:
            await response_observer(response)
        if getattr(response, "finish_reason", None) == "error":
            return None
        content = getattr(response, "content", None)
        return content.strip() if isinstance(content, str) and content.strip() else None
