"""Shared execution loop for tool-using agents.

Ported from ``nanobot.agent.runner`` and adapted for DeepCode:

- All ``nanobot.*`` imports rewritten to ``core.*``.
- The single ``render_template`` call for the max-iterations message is
  replaced with an inline string so that no Jinja2 templates folder is
  required.
"""

from __future__ import annotations

from core.agent_runtime.runner_constants import (
    _MAX_EMPTY_RETRIES,
    _MAX_LENGTH_RECOVERIES,
    _MAX_PSEUDO_TOOL_NUDGES,
    _PSEUDO_TOOL_CALL_NOTE,
)

import types
import asyncio
import inspect
from typing import Any
from loguru import logger
from core.agent_runtime.compaction import (
    SUMMARIZATION_PROMPT as _SUMMARIZATION_PROMPT,  # noqa: F401 - re-exported for callers
)
from core.agent_runtime.compaction_policy import (
    PLAN_TOOL_NAMES,
    REPEAT_LOOP_KIND,
    BoundarySignal,
)
from core.agent_runtime.evidence_ledger import (
    EvidenceLedger,
    UselessStreakTracker,
)
from core.agent_runtime.helpers import (
    build_assistant_message,
    renew_tool_result_references,
)
from core.agent_runtime.hook import AgentHook, AgentHookContext, ToolEvent
from core.agent_runtime.plan_progress import PlanProgressNudge
from core.agent_runtime.prefix_churn import PrefixChurnTracker
from core.agent_runtime.repeat_guard import (
    RepeatCallTracker,
)
from core.agent_runtime.response_quality import (
    DEGENERATE_OUTPUT_MESSAGE,
    DEGENERATE_TOOL_LOOP_NOTE,
    MODEL_FALLBACK_NOTE_TEMPLATE,
    DegenerateOutputTracker,
    RefusalTracker,
    RepeatedToolBatchTracker,
    classify_session_refusal,
)
from core.agent_runtime.run_steps_nudge import RunStepsNudge
from core.agent_runtime.runner_compaction import RunnerCompactionMixin
from core.agent_runtime.runner_spec import (
    AgentRunSpec,
    _DEFAULT_ERROR_MESSAGE,
)
from core.agent_runtime.runner_history import RunnerHistoryMixin
from core.agent_runtime.runner_lifecycle import RunnerLifecycleMixin
from core.agent_runtime.runner_requests import RunnerRequestsMixin
from core.agent_runtime.runner_safety import RunnerSafetyMixin
from core.agent_runtime.runner_tools import RunnerToolsMixin
from core.agent_runtime.runner_support import (
    _BatchApprovalGate,  # noqa: F401 - re-exported for callers
    _Refusal,  # noqa: F401 - re-exported for callers
    _TurnMedia,
    _integration_denial_results,
    _provider_accepts_images,
    _tool_result_failed,
)
from core.agent_runtime.runner_types import (
    UNSET as _ANOMALY_UNSET,
    _PRECOMPACT_CHECKPOINT_PREFIX,  # noqa: F401 - re-exported for callers
    _PRECOMPACT_CONTEXT_LIMIT,  # noqa: F401 - re-exported for callers
    _PRECOMPACT_TOTAL_LIMIT,  # noqa: F401 - re-exported for callers
    AgentRunResult,
    _SamplingLimit,
    _build_precompact_checkpoint,  # noqa: F401 - re-exported for callers
)
from core.agent_runtime.runtime import (
    EMPTY_FINAL_RESPONSE_MESSAGE,
    MALFORMED_TOOL_CALL_FAILURE_MESSAGE,
    MALFORMED_TOOL_CALL_RETRY_PROMPT,
    build_length_recovery_message,
    is_blank_text,
    output_limit_exhausted_message,
)
from core.agent_runtime.streaming_tools import EarlyToolPrefetch
from core.bench_protocol import classify_failure
from core.budget_grace import (
    SleepPollNudge,
    detect_missing_toolchain,
    detect_missing_toolchain_in_steps,
    missing_toolchain_message,
)
from core.context_guidance import TRIAGE_RESERVE_SECONDS, plan_budget
from core.failure_router import route_failure
from core.agent_runtime.tool_turn import is_xml_tool_turn
from core.providers.base import (
    LLMProvider,
    LLMResponse,
    is_context_window_error,
)
from core.secret_placeholders import (
    SecretPlaceholderRegistry,
)
from core.agent_runtime.runner_tool_turn import RunnerToolTurnMixin


class RunnerFinishTurnMixin:
    async def _run_finish_branch(self, state):
        state.truncated_tool_calls = (
            state.response.finish_reason == "length" and state.response.has_tool_calls
        )
        if state.response.has_tool_calls:
            logger.warning(
                "Ignoring tool calls under finish_reason='{}' for {}",
                state.response.finish_reason,
                state.spec.session_key or "default",
            )

        state.clean = state.hook.finalize_content(state.context, state.response.content)
        # Truncation must be handled before the generic empty-response
        # retry: an empty retry re-sends the identical conversation, so
        # the model regenerates the same oversized call (observed as
        # 12k→24k→25k-char `write` arguments that never run). The recovery
        # prompt names the truncation and asks for chunked tool calls.
        if state.response.finish_reason == "length":
            state.length_recovery_count += 1
            if state.length_recovery_count <= _MAX_LENGTH_RECOVERIES:
                logger.info(
                    "Output truncated on turn {} for {} ({}/{}){}; continuing",
                    state.current_iteration,
                    state.spec.session_key or "default",
                    state.length_recovery_count,
                    _MAX_LENGTH_RECOVERIES,
                    " mid tool call" if state.truncated_tool_calls else "",
                )
                if state.hook.wants_streaming():
                    await state.hook.on_stream_end(state.context, resuming=True)
                if not is_blank_text(state.clean):
                    state.messages.append(
                        build_assistant_message(
                            state.clean,
                            reasoning_content=state.response.reasoning_content,
                            reasoning_summary=state.response.reasoning_summary,
                            provider_state=state.response.provider_state,
                            thinking_blocks=state.response.thinking_blocks,
                        )
                    )
                # Model-visible means logged: this recovery prompt joins
                # the persisted history, so canonical storage must see it.
                self._enter_noted(
                    state.spec,
                    state.messages,
                    build_length_recovery_message(
                        tool_call_truncated=state.truncated_tool_calls
                    ),
                    "length_recovery",
                )
                await state.hook.after_iteration(state.context)
                return "continue"
            state.length_exhausted = True
            if is_blank_text(state.clean):
                # Recovery budget spent with nothing to show. Another
                # unguided empty retry would truncate the same way; skip
                # them and let the block below go straight to the
                # tool-free finalization pass.
                state.empty_content_retries = _MAX_EMPTY_RETRIES

        if state.response.finish_reason != "error" and is_blank_text(state.clean):
            state.empty_content_retries += 1
            if state.empty_content_retries < _MAX_EMPTY_RETRIES:
                logger.warning(
                    "Empty response on turn {} for {} ({}/{}); retrying",
                    state.current_iteration,
                    state.spec.session_key or "default",
                    state.empty_content_retries,
                    _MAX_EMPTY_RETRIES,
                )
                if state.hook.wants_streaming():
                    await state.hook.on_stream_end(state.context, resuming=False)
                await state.hook.after_iteration(state.context)
                return "continue"
            logger.warning(
                "Empty response on turn {} for {} after {} retries; attempting finalization",
                state.current_iteration,
                state.spec.session_key or "default",
                state.empty_content_retries,
            )
            if state.hook.wants_streaming():
                await state.hook.on_stream_end(state.context, resuming=False)
            await state.hook.before_model_request(state.context)
            state.response = await self._request_finalization_retry(
                state.spec, state.messages_for_model, model=state.active_model
            )
            state.retry_usage = await state.record_response(state.response, state.context)
            state.raw_usage = self._merge_usage(state.raw_usage, state.retry_usage)
            state.context.usage = dict(state.raw_usage)
            state.clean = state.hook.finalize_content(state.context, state.response.content)

        # CodeMender P0-4: a refusal is not an answer. Attribute it
        # ([pictor]/[csi]/CSI phrase/conversational), keep the session
        # history intact, and retry once on the next fallback model.
        if state.response.finish_reason != "error":
            state.refusal = classify_session_refusal(state.clean)
            if state.refusal_tracker.observe(state.refusal):
                state.fallback_model = state.refusal_tracker.take_fallback(
                    state.fallback_candidates, active_model=state.active_model
                )
                if state.fallback_model is not None:
                    logger.warning(
                        "Refusal ({}/{}) on turn {} for {}; switching "
                        "model {} -> {}",
                        state.refusal.category,
                        state.refusal.source,
                        state.current_iteration,
                        state.spec.session_key or "default",
                        state.active_model,
                        state.fallback_model,
                    )
                    state.active_model = state.fallback_model
                    if state.repeated_tool_tracker is not None:
                        state.repeated_tool_tracker.reset()
                    state.degenerate_tracker.reset()
                    state.empty_content_retries = 0
                    if state.hook.wants_streaming():
                        await state.hook.on_stream_end(state.context, resuming=True)
                    if not is_blank_text(state.clean):
                        state.messages.append(
                            build_assistant_message(
                                state.clean,
                                reasoning_content=state.response.reasoning_content,
                                reasoning_summary=state.response.reasoning_summary,
                                provider_state=state.response.provider_state,
                                thinking_blocks=state.response.thinking_blocks,
                            )
                        )
                    self._enter_noted(
                        state.spec,
                        state.messages,
                        {
                            "role": "user",
                            "content": MODEL_FALLBACK_NOTE_TEMPLATE.format(
                                category=state.refusal.category,
                                source=state.refusal.source,
                                model=state.active_model,
                            ),
                        },
                        "model_fallback",
                    )
                    await state.hook.after_iteration(state.context)
                    return "continue"

            # Degenerate non-blank output (special tokens only, repeated
            # n-gram or line loop): CodeMender asks again in-session with
            # "Continue." up to a bounded number of times, then ends.
            state.degenerate_reason = ""
            if not is_blank_text(state.clean):
                state.degenerate_reason = state.degenerate_tracker.observe(state.clean)
            if state.degenerate_reason:
                state.continuation = state.degenerate_tracker.next_continue()
                if state.continuation is not None:
                    logger.warning(
                        "Degenerate model output ({}) on turn {} for {}; "
                        "asking again ({}/{})",
                        state.degenerate_reason,
                        state.current_iteration,
                        state.spec.session_key or "default",
                        state.degenerate_tracker.continues,
                        state.degenerate_tracker.max_continues,
                    )
                    if state.hook.wants_streaming():
                        await state.hook.on_stream_end(state.context, resuming=True)
                    state.messages.append(
                        build_assistant_message(
                            state.clean,
                            reasoning_content=state.response.reasoning_content,
                            reasoning_summary=state.response.reasoning_summary,
                            provider_state=state.response.provider_state,
                            thinking_blocks=state.response.thinking_blocks,
                        )
                    )
                    self._enter_noted(
                        state.spec,
                        state.messages,
                        {"role": "user", "content": state.continuation},
                        "degenerate_output",
                    )
                    await state.hook.after_iteration(state.context)
                    return "continue"
                logger.warning(
                    "Degenerate model output ({}) persisted on turn {} "
                    "for {}; ending the run",
                    state.degenerate_reason,
                    state.current_iteration,
                    state.spec.session_key or "default",
                )
                state.stop_reason = "degenerate_output"
                state.final_content = DEGENERATE_OUTPUT_MESSAGE
                state.error = state.final_content
                self._append_final_message(state.messages, state.final_content)
                state.context.final_content = state.final_content
                state.context.error = state.error
                state.context.stop_reason = state.stop_reason
                await state.hook.after_iteration(state.context)
                state.should_continue = await self._try_drain_injections(
                    state.spec,
                    state.messages,
                    None,
                    phase="after degenerate output",
                    close_if_empty=True,
                )
                if state.should_continue:
                    state.had_injections = True
                    state.take_new_input()
                    state.stop_reason = "completed"
                    state.error = None
                    return "continue"
                return "break"

        state.assistant_message: dict[str, Any] | None = None
        if state.response.finish_reason != "error" and not is_blank_text(state.clean):
            state.assistant_message = build_assistant_message(
                state.clean,
                reasoning_content=state.response.reasoning_content,
                reasoning_summary=state.response.reasoning_summary,
                provider_state=state.response.provider_state,
                thinking_blocks=state.response.thinking_blocks,
            )

        state.should_continue = await self._try_drain_injections(
            state.spec,
            state.messages,
            state.assistant_message,
            phase="after final response",
            iteration=state.current_iteration,
        )
        if state.should_continue:
            state.had_injections = True

        if state.hook.wants_streaming():
            await state.hook.on_stream_end(state.context, resuming=state.should_continue)

        if state.should_continue:
            state.take_new_input()
            await state.hook.after_iteration(state.context)
            return "continue"

        if state.response.finish_reason == "error":
            if state.overflow_recoveries < 1 and is_context_window_error(
                state.response, message=state.clean
            ):
                state.overflow_recoveries += 1
                logger.info(
                    "Context-window overflow on turn {} for {}; recovering once",
                    state.current_iteration,
                    state.spec.session_key or "default",
                )
                if state.spec.tool_result_pruner is not None:
                    state.pruned, state._ = state.spec.tool_result_pruner.prune_messages(state.messages)
                    state.messages[:] = state.pruned
                state.messages[:] = self._overflow_reduce(state.spec, state.messages)
                state.sampling_limit.reset()
                await state.hook.after_iteration(state.context)
                return "continue"
            state.final_content = state.clean or state.spec.error_message or _DEFAULT_ERROR_MESSAGE
            if is_context_window_error(state.response, message=state.clean):
                # Recovery was already spent and the prompt still
                # overflows: this is a prefix overflow, not something
                # auto-compaction can fix. Latch the state so later
                # turns do not keep buying doomed summaries.
                state._overflow_policy = self._window_policy(state.spec)
                if state._overflow_policy is not None:
                    state._overflow_state = self._auto_compact_state(
                        state.spec, state._overflow_policy
                    )
                    state._overflow_state.prefix_overflow = True
                    from core.agent_runtime.auto_compact_window import (
                        PREFIX_OVERFLOW_CODE,
                    )

                    logger.warning(
                        "Auto-compact prefix overflow for {} ({}): "
                        "context-window error persists after recovery — "
                        "compaction cannot help",
                        state.spec.session_key or "default",
                        PREFIX_OVERFLOW_CODE,
                    )
            state.stop_reason = "error"
            state.failure_class = classify_failure(state.clean)
            state.failure_route = route_failure(state.clean, stage="run")["route"]
            state.error = state.final_content
            self._append_model_error_placeholder(state.messages)
            state.context.final_content = state.final_content
            state.context.error = state.error
            state.context.stop_reason = state.stop_reason
            await state.hook.after_iteration(state.context)
            state.should_continue = await self._try_drain_injections(
                state.spec,
                state.messages,
                None,
                phase="after LLM error",
                close_if_empty=True,
            )
            if state.should_continue:
                state.had_injections = True
                state.take_new_input()
                state.stop_reason = "completed"
                state.error = None
                return "continue"
            return "break"
        if is_blank_text(state.clean):
            state.final_content = (
                output_limit_exhausted_message(
                    state.spec.max_tokens
                    if isinstance(state.spec.max_tokens, int)
                    else getattr(
                        getattr(self.provider, "generation", None),
                        "max_tokens",
                        None,
                    )
                )
                if state.length_exhausted
                else EMPTY_FINAL_RESPONSE_MESSAGE
            )
            state.stop_reason = "empty_final_response"
            state.error = state.final_content
            self._append_final_message(state.messages, state.final_content)
            state.context.final_content = state.final_content
            state.context.error = state.error
            state.context.stop_reason = state.stop_reason
            await state.hook.after_iteration(state.context)
            state.should_continue = await self._try_drain_injections(
                state.spec,
                state.messages,
                None,
                phase="after empty response",
                close_if_empty=True,
            )
            if state.should_continue:
                state.had_injections = True
                state.take_new_input()
                state.stop_reason = "completed"
                state.error = None
                return "continue"
            return "break"

        state.messages.append(
            state.assistant_message
            or build_assistant_message(
                state.clean,
                reasoning_content=state.response.reasoning_content,
                reasoning_summary=state.response.reasoning_summary,
                provider_state=state.response.provider_state,
                thinking_blocks=state.response.thinking_blocks,
            )
        )
        # A reply that ends the turn but encodes a tool call as prose
        # accomplishes nothing. One bounded nudge re-arms it through the
        # real function-calling path; after that the run ends normally.
        if (
            state.pseudo_tool_nudges < _MAX_PSEUDO_TOOL_NUDGES
            and not state.response.has_tool_calls
            and not state.tools_used
        ):
            from core.context_guards import detect_pseudo_tool_call

            if detect_pseudo_tool_call(state.clean) or is_xml_tool_turn(state.clean):
                state.pseudo_tool_nudges += 1
                self._enter_noted(
                    state.spec,
                    state.messages,
                    {"role": "user", "content": _PSEUDO_TOOL_CALL_NOTE},
                    "pseudo_tool_call",
                )
                await state.hook.after_iteration(state.context)
                return "continue"
        # A final answer that leaves this turn's plan open (for example a
        # last step like "summarise in the reply") is a bookkeeping slip,
        # not a finished checklist: remind the model once per plan revision
        # to either close the steps or say what is unfinished. Bounded, so
        # a model that ignores it still ends the turn normally.
        if state.plan_tracker is not None:
            state.plan_tool = state.spec.tools.get("update_plan") or state.spec.tools.get("plan")
            state.closing_reminder = state.plan_tracker.closing_reminder(
                getattr(state.plan_tool, "plan", None)
            )
            if state.closing_reminder is not None:
                logger.info(
                    "Plan still open at final answer for {}; reminding once",
                    state.spec.session_key or "default",
                )
                self._enter_noted(
                    state.spec,
                    state.messages,
                    {"role": "user", "content": state.closing_reminder},
                    "plan_progress",
                )
                await state.hook.after_iteration(state.context)
                return "continue"
        await self._emit_checkpoint(
            state.spec,
            {
                "phase": "final_response",
                "iteration": state.current_iteration,
                "model": state.active_model,
                "assistant_message": state.messages[-1],
                "completed_tool_results": [],
                "pending_tool_calls": [],
            },
        )
        state.final_content = state.clean
        state.context.final_content = state.final_content
        state.context.stop_reason = state.stop_reason
        await state.hook.after_iteration(state.context)
        # Completion requirement (Grok Build completionRequirement): the
        # run may not end until its tool has been called. Remind the model
        # and loop again, backed off and bounded so a stuck run still ends.
        state.requirement = state.spec.completion_requirement
        if state.requirement is not None and not state.requirement.satisfied(state.tools_used):
            if state.completion_attempts < state.requirement.recovery.max_retries:
                state.delay = state.requirement.recovery.delay_seconds(state.completion_attempts)
                state.completion_attempts += 1
                if state.delay > 0:
                    await asyncio.sleep(state.delay)
                state.had_injections = True
                self._enter_noted(
                    state.spec,
                    state.messages,
                    {"role": "user", "content": state.requirement.reminder_text()},
                    "completion_requirement",
                )
                await state.hook.after_iteration(state.context)
                return "continue"
            logger.warning(
                "Completion requirement not met after {} reminder(s): tool "
                "`{}` was never called; ending the turn anyway",
                state.completion_attempts,
                getattr(state.requirement, "tool", "?"),
            )
        # Stop hook (C3.1): a last chance to keep the turn going. If it asks
        # to continue, inject its reason as a follow-up and loop again. The
        # `stop_hook_active` lets a well-behaved hook stand down after one
        # continuation so a closure check cannot loop on itself.
        state.continuation = await self._run_stop_hook(state.spec, state.stop_hook_active)
        if state.continuation is not None:
            state.stop_hook_blocks += 1
            if (
                state.spec.stop_hook_block_cap > 0
                and state.stop_hook_blocks > state.spec.stop_hook_block_cap
            ):
                # The hook is not converging. Ending here is the only way
                # out: the alternative is one model call per block until
                # max_iterations, all of them producing the same ending.
                logger.warning(
                    "A Stop hook blocked the turn from ending {} consecutive "
                    "times (cap {}); ending the turn anyway",
                    state.stop_hook_blocks - 1,
                    state.spec.stop_hook_block_cap,
                )
            else:
                state.stop_hook_active = True
                state.had_injections = True
                # Model-visible means logged: the continuation joins the
                # persisted history, so canonical storage must see it.
                self._enter_noted(
                    state.spec,
                    state.messages,
                    {"role": "user", "content": state.continuation},
                    "stop_hook",
                )
                await state.hook.after_iteration(state.context)
                return "continue"

        state.resumed = await self._try_drain_injections(
            state.spec,
            state.messages,
            None,
            phase="at final close",
            close_if_empty=True,
        )
        if state.resumed:
            state.had_injections = True
            state.take_new_input()
            return "continue"
        return "break"
        return "continue"
