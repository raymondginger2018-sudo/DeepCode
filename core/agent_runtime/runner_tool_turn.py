"""Shared execution loop for tool-using agents.

Ported from ``nanobot.agent.runner`` and adapted for DeepCode:

- All ``nanobot.*`` imports rewritten to ``core.*``.
- The single ``render_template`` call for the max-iterations message is
  replaced with an inline string so that no Jinja2 templates folder is
  required.
"""

from __future__ import annotations

from core.agent_runtime.runner_constants import (
    _DEFAULT_INTEGRATION_STEP_MESSAGE,
    _DEGENERATE_TOOL_LOOP_RESULT,
    _NAMELESS_CALL_NOTE,
)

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


class RunnerToolTurnMixin:
    async def _run_tool_branch(self, state):
        if state.hook.wants_streaming():
            await state.hook.on_stream_end(state.context, resuming=True)

        state.repeated_batch = (
            state.repeated_tool_tracker.observe(state.response.tool_calls)
            if state.repeated_tool_tracker is not None
            else 0
        )
        if (
            state.spec.repeated_tool_batch_threshold > 0
            and state.repeated_batch >= state.spec.repeated_tool_batch_threshold
        ):
            # CodeMender P0-4: an identical tool-call batch repeated
            # turn after turn is a degenerate loop. Do not replay it:
            # record the call with skipped results so the history stays
            # valid, then ask once more ("Continue.") or end the run.
            state.assistant_message = build_assistant_message(
                state.response.content or "",
                tool_calls=[
                    state.tc.to_openai_tool_call() for state.tc in state.response.tool_calls
                ],
                reasoning_content=state.response.reasoning_content,
                reasoning_summary=state.response.reasoning_summary,
                provider_state=state.response.provider_state,
                thinking_blocks=state.response.thinking_blocks,
            )
            state.messages.append(state.assistant_message)
            self._report_history(state.spec, state.messages)
            for state.tool_call in state.response.tool_calls:
                state.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": state.tool_call.id,
                        "name": state.tool_call.name,
                        "content": _DEGENERATE_TOOL_LOOP_RESULT,
                    }
                )
            state.continuation = state.degenerate_tracker.next_continue()
            if state.continuation is not None:
                logger.warning(
                    "Identical tool-call batch repeated {}/{} times on "
                    "turn {} for {}; asking again ({}/{})",
                    state.repeated_batch,
                    state.spec.repeated_tool_batch_threshold,
                    state.current_iteration,
                    state.spec.session_key or "default",
                    state.degenerate_tracker.continues,
                    state.degenerate_tracker.max_continues,
                )
                self._enter_noted(
                    state.spec,
                    state.messages,
                    {
                        "role": "user",
                        "content": DEGENERATE_TOOL_LOOP_NOTE.format(
                            count=state.repeated_batch
                        ),
                    },
                    "degenerate_output",
                )
                await state.hook.after_iteration(state.context)
                return "continue"
            logger.warning(
                "Identical tool-call batch kept repeating on turn {} "
                "for {}; ending the run",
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

        state.assistant_message = build_assistant_message(
            state.response.content or "",
            tool_calls=[state.tc.to_openai_tool_call() for state.tc in state.response.tool_calls],
            reasoning_content=state.response.reasoning_content,
            reasoning_summary=state.response.reasoning_summary,
            provider_state=state.response.provider_state,
            thinking_blocks=state.response.thinking_blocks,
        )
        state.messages.append(state.assistant_message)
        # A call is on record before it runs: its effects may outlast
        # this process.
        self._report_history(state.spec, state.messages)
        state.tools_used.extend(state.tc.name for state.tc in state.response.tool_calls)
        await self._emit_checkpoint(
            state.spec,
            {
                "phase": "awaiting_tools",
                "iteration": state.current_iteration,
                "model": state.active_model,
                "assistant_message": state.assistant_message,
                "completed_tool_results": [],
                "pending_tool_calls": [
                    state.tc.to_openai_tool_call() for state.tc in state.response.tool_calls
                ],
            },
        )

        await state.hook.before_execute_tools(state.context)

        if state.integration_enforced:
            # The integration step already told the model to answer;
            # a further tool request means the directive was ignored.
            # Deny the batch — counted as tool events, never executed —
            # and let the hard stop below end the run after the second
            # refusal instead of spinning on a dead loop.
            state.results, state.new_events, state.fatal_error = _integration_denial_results(
                state.response.tool_calls,
                state.integration_trip_streak,
            )
            state.integration_denial_rounds += 1
        else:
            state.prestarted = (
                state.prefetch.take(state.response.tool_calls) if state.prefetch else None
            )
            state.results, state.new_events, state.fatal_error = await self._execute_tools(
                state.spec,
                state.response.tool_calls,
                state.external_lookup_counts,
                prestarted=state.prestarted,
            )
        state.tool_events.extend(state.new_events)
        for state._result, state._event in zip(state.results, state.new_events):
            if isinstance(state._result, str):
                self._annotate_tool_event(state._result, state._event)
        state.turn_media.add(list(state.results))
        state.context.tool_results = list(state.results)
        state.context.tool_events = list(state.new_events)
        state.completed_tool_results: list[dict[str, Any]] = []
        for state.tool_call, state.result in zip(state.response.tool_calls, state.results):
            state.tool_message = {
                "role": "tool",
                "tool_call_id": state.tool_call.id,
                "name": state.tool_call.name,
                "content": self._normalize_tool_result(
                    state.spec,
                    state.tool_call.id,
                    state.tool_call.name,
                    state.result,
                ),
            }
            state.messages.append(state.tool_message)
            state.completed_tool_results.append(state.tool_message)
        self._report_history(state.spec, state.messages)
        # A shell error saying a binary is missing is terminal in
        # CodeMender: stop searching for it and end the run with the
        # cutoff text (also injected below as a nudge). The raw result
        # and the originating call are passed along so probing commands
        # (``mvn -v || true``, ``which mvn``) and commands that exited
        # 0 do not end the run on a false positive.
        state.missing_toolchain: str | None = None
        for state.tool_call, state.raw_result, state.tool_message in zip(
            state.response.tool_calls, state.results, state.completed_tool_results
        ):
            state.raw_metadata = getattr(state.raw_result, "metadata", None)
            state.step_results = (
                state.raw_metadata.get("step_results")
                if isinstance(state.raw_metadata, dict)
                else None
            )
            if isinstance(state.step_results, list):
                # Fused commands (run_steps) carry one command, output
                # and exit status per step. Check each step on its own
                # so a guarded probe inside the sequence keeps the same
                # exemption as a direct bash call.
                state.missing_toolchain = detect_missing_toolchain_in_steps(
                    state.step_results
                )
            else:
                state.call_arguments = getattr(state.tool_call, "arguments", None)
                state.command_text = ""
                if isinstance(state.call_arguments, dict):
                    state.raw_command = state.call_arguments.get(
                        "command"
                    ) or state.call_arguments.get("cmd")
                    if isinstance(state.raw_command, str):
                        state.command_text = state.raw_command
                state.raw_exit_code: int | None = None
                if isinstance(state.raw_metadata, dict):
                    state.candidate_code = state.raw_metadata.get("exit_code")
                    if isinstance(state.candidate_code, int) and not isinstance(
                        state.candidate_code, bool
                    ):
                        state.raw_exit_code = state.candidate_code
                state.missing_toolchain = detect_missing_toolchain(
                    str(state.tool_message.get("content", "")),
                    command=state.command_text or None,
                    exit_code=state.raw_exit_code,
                )
            if state.missing_toolchain is not None:
                break
        state.missing_toolchain_reminder: str | None = None
        if (
            state.repeat_tracker is not None
            or state.evidence_ledger is not None
            or state.useless_streak is not None
            or state.plan_tracker is not None
            or state.run_steps_tracker is not None
            or state.sleep_poll_tracker is not None
            or state.missing_toolchain is not None
            or state.nameless_dropped
        ):
            # Observed at the result boundary so denied and failed
            # calls count too — a model hammering a rejected call is
            # exactly the loop worth interrupting. The reminder rides
            # a user message AFTER the results, so the model reads
            # what happened and then why it should change course.
            # The repeat half keeps the structured event (tool name,
            # count, gentle flag) because the compaction boundary below
            # reads it; the reminder it produced joins the same batch.
            state.events = []
            state.reminders: list[str] = (
                [_NAMELESS_CALL_NOTE] if state.nameless_dropped else []
            )
            state.flagged: set[str] = set()
            state.integration_directive: str | None = None
            state.plan_reminder: str | None = None
            state.run_steps_reminder: str | None = None
            state.sleep_poll_reminder: str | None = None
            if state.repeat_tracker is not None:
                for state.tc in state.response.tool_calls:
                    state.event = state.repeat_tracker.observe_event(state.tc.name, state.tc.arguments)
                    if state.event is not None:
                        state.events.append(state.event)
                        state.reminders.append(state.event.reminder)
                        state.flagged.add(state.tc.id)
            if state.evidence_ledger is not None:
                # The evidence half: a call that keeps returning the
                # same result without ever repeating consecutively is
                # invisible to the tracker above. Every call is
                # counted, so the stall streaks see all of them, but a
                # call the tracker already flagged keeps only its
                # reminder: each call contributes at most one reminder
                # to this batch. Both halves share this one message
                # (and so one note source): stacking consecutive user
                # turns would not survive providers that require
                # alternating roles.
                for state.tc, state.result_message in zip(
                    state.response.tool_calls, state.completed_tool_results
                ):
                    state.tool = state.spec.tools.get(state.tc.name)
                    state.reminder = state.evidence_ledger.observe(
                        state.tc.name,
                        state.tc.arguments,
                        state.result_message.get("content", ""),
                        waits=getattr(state.tool, "waits", False) is True,
                    )
                    if state.reminder is not None and state.tc.id not in state.flagged:
                        state.reminders.append(state.reminder)
                state.warning = state.evidence_ledger.take_warning()
                if state.warning is not None:
                    state.reminders.append(state.warning)
            if state.useless_streak is not None:
                # The enforced half: unlike the advisory reminders
                # above, this streak spans ALL tools and counts only
                # results that added no new evidence. Every result in
                # the batch is observed — no flagged hand-off — and the
                # tracker fires exactly once per streak, so a batch
                # yields at most one directive.
                for state.tc, state.result_message in zip(
                    state.response.tool_calls, state.completed_tool_results
                ):
                    state.directive = state.useless_streak.observe(
                        state.tc.name,
                        state.tc.arguments,
                        state.result_message.get("content", ""),
                    )
                    if state.directive is not None:
                        state.integration_directive = state.directive
                        state.integration_trip_streak = state.useless_streak.streak
            if state.plan_tracker is not None:
                state.plan_tool = state.spec.tools.get("update_plan") or state.spec.tools.get(
                    "plan"
                )
                state.failed_plan_ids = {
                    str(getattr(state.tc, "id", "") or "")
                    for state.tc, state.raw_result in zip(state.response.tool_calls, state.results)
                    if str(getattr(state.tc, "name", "") or "").lower()
                    in PLAN_TOOL_NAMES
                    and _tool_result_failed(state.raw_result)
                }
                state.plan_reminder = state.plan_tracker.observe(
                    state.response.tool_calls,
                    getattr(state.plan_tool, "plan", None),
                    failed_call_ids=state.failed_plan_ids,
                )
                if state.plan_reminder is not None:
                    state.reminders.append(state.plan_reminder)
            if state.run_steps_tracker is not None:
                state.run_steps_reminder = state.run_steps_tracker.observe(
                    state.response.tool_calls
                )
                if state.run_steps_reminder is not None:
                    state.reminders.append(state.run_steps_reminder)
            if state.sleep_poll_tracker is not None:
                state.sleep_poll_reminder = state.sleep_poll_tracker.observe(
                    state.response.tool_calls
                )
                if state.sleep_poll_reminder is not None:
                    state.reminders.append(state.sleep_poll_reminder)
            if state.missing_toolchain is not None:
                state.missing_toolchain_reminder = missing_toolchain_message(
                    len(state.tools_used), state.missing_toolchain
                )
                state.reminders.append(state.missing_toolchain_reminder)
            if state.integration_directive is not None and not state.integration_enforced:
                # The trip: fold the directive into the ONE shared user
                # message — stacking consecutive user turns would not
                # survive providers that require alternating roles —
                # appended LAST so it reads after any reminders, then
                # arm enforcement for every later batch.
                state.reminders.append(state.integration_directive)
                state.integration_enforced = True
            if state.reminders:
                state.note_source = (
                    "nameless_tool_call"
                    if state.reminders == [_NAMELESS_CALL_NOTE]
                    else "missing_toolchain"
                    if state.missing_toolchain_reminder is not None
                    and state.reminders == [state.missing_toolchain_reminder]
                    else "integration_step"
                    if state.integration_directive is not None
                    else "plan_progress"
                    if state.plan_reminder is not None
                    and state.reminders == [state.plan_reminder]
                    else "run_steps"
                    if state.run_steps_reminder is not None
                    and state.reminders == [state.run_steps_reminder]
                    else "sleep_poll"
                    if state.sleep_poll_reminder is not None
                    and state.reminders == [state.sleep_poll_reminder]
                    else "repeat_guard"
                )
                self._enter_noted(
                    state.spec,
                    state.messages,
                    {"role": "user", "content": "\n\n".join(state.reminders)},
                    state.note_source,
                )
                # Only a *measured* loop — past the first gentle nudge —
                # is evidence the turn is stuck; the first nudge is just
                # a hint and must not license a rewrite on its own. Armed
                # here, consumed by the next compaction decision, so one
                # crossing buys at most one early compaction.
                if any(not state.e.gentle for state.e in state.events):
                    state.repeat_boundary = BoundarySignal(
                        REPEAT_LOOP_KIND,
                        (
                            f"repeat guard: {state.events[-1].tool_name} "
                            f"repeated {state.events[-1].count}x unchanged"
                        ),
                    )
        if state.missing_toolchain_reminder is not None:
            # CodeMender ends the run when a shell reports a required
            # binary is absent: the nudge is already in the history
            # above, and the run returns the same text as its final
            # content so the caller sees why it stopped.
            state.stop_reason = "missing_toolchain"
            state.final_content = state.missing_toolchain_reminder
            logger.info(
                "Run stopped after {} tool steps: required toolchain "
                "{} is not installed in $PATH",
                len(state.tools_used),
                state.missing_toolchain,
            )
            self._append_final_message(state.messages, state.final_content)
            state.context.final_content = state.final_content
            state.context.stop_reason = state.stop_reason
            await state.hook.after_iteration(state.context)
            return "break"
        if state.integration_denial_rounds >= 2:
            # Two tool batches denied after the integration directive:
            # the model will not answer on its own, so the harness
            # ends the run here. Mirrors the fatal path's contract
            # (final message + hook + context fields) with the
            # max-iterations path's shape (first-person report, no
            # error); a queued injection is drained once but a resume
            # is not honored — the directive already had its chance.
            await self._try_drain_injections(
                state.spec,
                state.messages,
                None,
                phase="at the integration step",
                close_if_empty=True,
            )
            state.stop_reason = "integration_step"
            state.final_content = _DEFAULT_INTEGRATION_STEP_MESSAGE.format(
                count=state.integration_trip_streak,
                tool_calls=len(state.tools_used),
            )
            logger.info(
                "Run stopped at the integration step: {} consecutive "
                "results added no new evidence, {} tool calls denied",
                state.integration_trip_streak,
                len(state.tools_used),
            )
            self._append_final_message(state.messages, state.final_content)
            state.context.final_content = state.final_content
            state.context.stop_reason = state.stop_reason
            await state.hook.after_iteration(state.context)
            return "break"
        if state.fatal_error is not None:
            state.error = f"Error: {type(state.fatal_error).__name__}: {state.fatal_error}"
            state.final_content = state.error
            state.stop_reason = "tool_error"
            self._append_final_message(state.messages, state.final_content)
            state.context.final_content = state.final_content
            state.context.error = state.error
            state.context.stop_reason = state.stop_reason
            await state.hook.after_iteration(state.context)
            state.should_continue = await self._try_drain_injections(
                state.spec,
                state.messages,
                None,
                phase="after tool error",
                close_if_empty=True,
            )
            if state.should_continue:
                state.had_injections = True
                state.take_new_input()
                state.stop_reason = "completed"
                state.error = None
                return "continue"
            return "break"
        await self._emit_checkpoint(
            state.spec,
            {
                "phase": "tools_completed",
                "iteration": state.current_iteration,
                "model": state.active_model,
                "assistant_message": state.assistant_message,
                "completed_tool_results": state.completed_tool_results,
                "pending_tool_calls": [],
            },
        )
        state.empty_content_retries = 0
        state.length_recovery_count = 0
        state.malformed_tool_call_count = 0
        state.drained = await self._try_drain_injections(
            state.spec,
            state.messages,
            None,
            phase="after tool execution",
        )
        if state.drained:
            state.had_injections = True
            state.take_new_input()
        await state.hook.after_iteration(state.context)
        return "continue"
