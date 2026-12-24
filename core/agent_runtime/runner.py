"""Shared execution loop for tool-using agents.

Ported from ``nanobot.agent.runner`` and adapted for DeepCode:

- All ``nanobot.*`` imports rewritten to ``core.*``.
- The single ``render_template`` call for the max-iterations message is
  replaced with an inline string so that no Jinja2 templates folder is
  required.
"""

from __future__ import annotations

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

_PERSISTED_MODEL_ERROR_PLACEHOLDER = "[Assistant reply unavailable due to model error.]"
# CodeMender P0-4: tool result recorded for a skipped identical tool-call batch.
_DEGENERATE_TOOL_LOOP_RESULT = (
    "[skipped] identical tool-call batch not re-executed (degenerate loop guard)."
)
_DEFAULT_MAX_ITERATIONS_MESSAGE = (
    "I reached the maximum number of tool call iterations ({max_iterations}) and "
    "stopped here. Those iterations ran {tool_calls} tool calls, and any file "
    "changes they made are still in place — so check the current state before "
    "assuming the work is unfinished. To continue, ask me to carry on from here."
)
_NO_PROGRESS_MESSAGE = (
    "I stopped because {reason} in this turn, so I was not making progress. "
    "Tell me how you would like to proceed."
)
_DEFAULT_INTEGRATION_STEP_MESSAGE = (
    "I stopped at the harness integration step: {count} consecutive tool "
    "results added no new evidence and tool calls were disabled, but I kept "
    "requesting tools instead of answering, so the run ended here. Those "
    "{tool_calls} earlier tool calls already ran and their effects are still "
    "in place — so check the current state before assuming the work is "
    "unfinished. To continue, ask me to carry on from here."
)
# Denial hint for a tool call refused at the integration step. Deliberately
# NOT _HINT below: "try a different approach" would invite exactly the
# querying this step exists to stop.
_MAX_EMPTY_RETRIES = 2
# Replies in a row that only call nameless tools before the reply is taken as
# one without tool calls (and so ends the Turn like any reply without them).
_MAX_NAMELESS_RETRIES = 2
_MAX_PSEUDO_TOOL_NUDGES = 1
# Said to the model when its reply carried a tool call that names no function.
# Such a call is not run (nothing to run) and not kept (the API rejects every
# later request that replays one), so without this the model never learns its
# call went nowhere and sends the same reply again.
_NAMELESS_CALL_NOTE = (
    "Your previous reply contained a tool call with no function name, so it "
    "was not run. If you meant to call a tool, call it again by its name."
)
# Said once when a reply ends the turn but its text encodes a tool call as
# prose (e.g. ``call:api:read_file{...}`` or ``<tool_call>``). Such text does
# nothing; a single bounded nudge asks for a real function-calling turn.
_PSEUDO_TOOL_CALL_NOTE = (
    "Your previous reply ended the run without doing the work: the text looks "
    "like a tool call written as prose (for example 'call:api:read_file{...}' "
    "or a <tool_call> block), which does nothing. Tool calls must go through "
    "the function-calling interface. Continue the task with real tool calls."
)
_MAX_LENGTH_RECOVERIES = 3
# Claude Code asks for one retry after an unparseable tool call, then reports
# that the retry also failed. The malformed call is never executed, so the
# budget is about giving the model a chance to re-emit valid arguments, not
# about tolerating broken payloads.
_MAX_MALFORMED_TOOL_CALL_RECOVERIES = 1
_SNIP_SAFETY_BUFFER = 1024

# Tool-produced images (screenshots, rendered PDF pages) ride one ephemeral
# user message in the request view: they must stay visible for the rest of the
# run (a follow-up turn reasons about the screenshot it just took), but writing
# base64 into the persisted history would bloat the transcript, the database,
# and every later token estimate. The caps bound one run's image payload.
# A text-only model cannot receive tool-produced images at all. Dropping them
# is right for the turn — the tool's text result still describes the file — but
# the model must be told, or it will answer about an image it never saw.

# Summarization-based compaction (C4a). When the prompt nears the context
# budget, a model call condenses the conversation into a handoff summary that
# replaces old turns — semantic compaction, unlike the drop-based _snip_history
# fallback. The compacted history is returned and persisted by the session, so
# it survives across turns and is not re-summarized every step.

# --------------------------------------------------------------------------
# P1-2 — tool-call anomaly screen (soft defence)
# --------------------------------------------------------------------------
# ``core/harness/toolcall_anomaly.py`` scores a *parsed* tool call on locally
# observable features — shell risk, secret-looking arguments, deviation from
# the tool's declared schema, argument entropy, tool-name rarity — to catch the
# one thing the router supply-chain threat model (AC-1) is indifferent to: a
# relay that terminates the client's own TLS and rewrites a **schema-valid**
# tool call before the client ever sees it. Judging the *response* is the only
# vantage point from which that tampering is visible.
#
# The wiring here is deliberately one-directional and non-fatal:
#
# * It only ever fires where the permission engine would have said ``allow``.
#   A call the engine already asks or denies about keeps its own reason, so the
#   screen can add friction but can never remove it.
# * A flagged call is downgraded to ``ask``, never to ``deny``: the existing
#   approval path then decides (see ``_check_permission``). A heuristic must not
#   be able to block work on its own.
# * Self-reported failure boundary, stated plainly: in a non-interactive run
#   with no approver attached, ``ask`` is the runner's existing "autonomy never
#   silently escalates" rule and resolves to a blocked call carrying the reason.
#   A false positive therefore costs one blocked tool call in headless runs,
#   not merely a prompt. ``DEEPCODE_TOOLCALL_ANOMALY=0`` disables screening
#   outright and ``DEEPCODE_TOOLCALL_ANOMALY_THRESHOLD`` retunes the cut-off.
#
# The import is lazy by design. ``core/harness/*`` already imports
# ``core/agent_runtime/*`` (tools.base, injections, processes), so a module
# -level import would make this kernel file depend on the whole harness package
# at import time — for a check most runs never reach. It is also wrapped so a
# missing or broken screen degrades to "no screening" rather than to a broken
# tool loop.


from core.agent_runtime.runner_finish_turn import RunnerFinishTurnMixin
from core.agent_runtime.runner_tool_turn import RunnerToolTurnMixin

_TOOL_BRANCH_LOCALS = ('_', '_all_chars', '_event', '_idle_key', '_initial_policy', '_json', '_now', '_overflow_policy', '_overflow_state', '_req_t0', '_result', '_run_start', '_sys_chars', '_tool_chars', '_tools', 'active_model', 'assistant_message', 'call_arguments', 'candidate', 'candidate_code', 'check_stop', 'cited', 'clean', 'clean_text', 'closing_reminder', 'command_text', 'completed_tool_results', 'completion_attempts', 'context', 'continuation', 'current_iteration', 'degenerate_reason', 'degenerate_tracker', 'delay', 'directive', 'drained', 'e', 'empty_content_retries', 'error', 'event', 'events', 'evidence_ledger', 'external_lookup_counts', 'failed_plan_ids', 'failure_class', 'failure_route', 'fallback_candidates', 'fallback_model', 'fatal_error', 'final_content', 'flagged', 'had_injections', 'hook', 'idle_seconds', 'initial_drained', 'integration_denial_rounds', 'integration_directive', 'integration_enforced', 'integration_trip_streak', 'iteration', 'last_model_response_at', 'length_exhausted', 'length_recovery_count', 'm', 'malformed_calls', 'malformed_tool_call_count', 'memory_context', 'memory_context_loaded', 'messages', 'messages_for_model', 'missing_toolchain', 'missing_toolchain_reminder', 'named', 'nameless_dropped', 'nameless_retries', 'new_events', 'note_source', 'overflow_recoveries', 'plan_reminder', 'plan_tool', 'plan_tracker', 'prefetch', 'prestarted', 'pruned', 'pseudo_tool_nudges', 'query', 'raw_command', 'raw_exit_code', 'raw_metadata', 'raw_result', 'raw_usage', 'record_compaction_response', 'record_response', 'refusal', 'refusal_tracker', 'reminder', 'reminders', 'repeat_boundary', 'repeat_tracker', 'repeated_batch', 'repeated_tool_tracker', 'requirement', 'response', 'response_ordinal', 'result', 'result_message', 'results', 'resumed', 'retry_usage', 'run_steps_reminder', 'run_steps_tracker', 'sampling_limit', 'should_continue', 'skip_stop_check_once', 'sleep_poll_reminder', 'sleep_poll_tracker', 'spec', 'stall', 'step_results', 'stop_hook_active', 'stop_hook_blocks', 'stop_reason', 'stop_requested', 't', 'take_new_input', 'tc', 'template', 'time_plan', 'tool', 'tool_call', 'tool_events', 'tool_message', 'tools_used', 'truncated_tool_calls', 'turn_media', 'usage', 'useless_streak', 'warning')

class AgentRunner(RunnerToolTurnMixin, RunnerFinishTurnMixin, 
    RunnerHistoryMixin,
    RunnerCompactionMixin,
    RunnerSafetyMixin,
    RunnerToolsMixin,
    RunnerRequestsMixin,
    RunnerLifecycleMixin,
):
    """Run a tool-capable LLM loop without product-layer concerns."""

    def __init__(self, provider: LLMProvider):
        self.provider = provider
        # The signature of a history whose automatic compaction was already
        # refused. Under sustained pressure the gate fires on every step, and
        # a history with nothing older to replace — one long turn — gets the
        # same summary refused every time by the convergence rule. Paying a
        # model round-trip per step to relearn that is pure waste; the memo
        # clears itself the moment the history actually changes.
        self._refused_compaction: tuple[tuple[str, int], ...] | None = None
        # P1-2 soft screen state (see ``_screen_tool_call``): the per-session
        # tool-name frequency baseline and the session key that owns it. A
        # runner reused for a later session must not inherit the frequency
        # profile of the previous one, so the key is compared on every call
        # and ``_ANOMALY_UNSET`` distinguishes "no profile yet" from a genuine
        # ``session_key is None``.
        self._anomaly_profile: Any | None = None
        self._anomaly_profile_key: Any = _ANOMALY_UNSET
        # Session-scoped markers for credentials that appear in tool output.
        # Empty (and unused) unless DEEPCODE_SECRET_PLACEHOLDERS=1.
        self._ph = SecretPlaceholderRegistry()
        # Consecutive compaction summarization failures, per session. A
        # context that is irrecoverably over the limit would otherwise pay a
        # doomed model round-trip on every step; the breaker trips after
        # ``spec.compaction_failure_limit`` and resets on a success.
        self._compaction_failures = 0
        self._compaction_failure_key: Any = _ANOMALY_UNSET
        # P0-5: the report of the last post-session Python shadow sweep
        # (core.harness.sandbox_shadow.ShadowSweepReport); None when the run
        # had no workspace or the sweep is disabled.
        self.last_shadow_report: Any | None = None
        # Per-session prefix-cache observer (core.agent_runtime.prefix_churn):
        # logs where consecutive requests diverge so cache-busting content in
        # the head (system/tools) is visible instead of silently expensive.
        self._prefix_churn: PrefixChurnTracker | None = None
        self._prefix_churn_key: Any = _ANOMALY_UNSET
        self._last_prefix_churn: dict[str, Any] | None = None
        # 2.1.353 idle-compaction controllers and per-session thrash state,
        # keyed by session_key so a reused runner never shares them.
        self._idle_controllers: dict[Any, Any] = {}
        self._auto_compact_states: dict[Any, Any] = {}
        # Background threshold-triggered precompute tasks, keyed by session.
        self._precompute_tasks: dict[Any, asyncio.Task] = {}
        # Last model response time per session, persisted across turns so the
        # idle clock measures real user-away time, not just this run()'s uptime.
        self._last_model_response_at: dict[Any, float] = {}

    async def _run(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
    ) -> AgentRunResult:
        hook = spec.hook or AgentHook()
        _run_start = __import__("time").perf_counter()
        if __import__("os").environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from loguru import logger as _lg

            _lg.info("perf-phase run-entry")
        renew_tool_result_references(spec.workspace, messages)
        if spec.refresh_tools is not None:
            try:
                await spec.refresh_tools()
            except Exception as exc:  # noqa: BLE001 - a stale catalog is not fatal
                logger.debug(
                    "tool catalog refresh failed at Turn start: {}: {}",
                    type(exc).__name__,
                    exc,
                )
        final_content: str | None = None
        tools_used: list[str] = []
        turn_media = _TurnMedia(accepts_images=_provider_accepts_images(self.provider))
        usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
        error: str | None = None
        stop_reason = "completed"
        failure_class = ""
        failure_route = ""
        tool_events: list[ToolEvent] = []
        external_lookup_counts: dict[str, int] = {}
        repeat_tracker = (
            RepeatCallTracker(spec.repeat_call_thresholds)
            if spec.repeat_call_thresholds is not None
            else None
        )
        # Armed when the repeat guard proves a loop; consumed by the next compaction
        # decision. The loop leaves no plan update behind, so the history cannot
        # show it — the harness has to declare it (see compaction_policy).
        repeat_boundary: BoundarySignal | None = None
        evidence_ledger = (
            EvidenceLedger(spec.evidence_ledger_threshold, stop=spec.no_progress_stop)
            if spec.evidence_ledger_threshold is not None
            else None
        )
        useless_streak = (
            UselessStreakTracker(spec.useless_streak_threshold)
            if spec.useless_streak_threshold is not None
            else None
        )
        # The user sees the checklist live, so a plan that is only updated at
        # the start and the end looks frozen. Nudge a stale in_progress step.
        plan_tracker = (
            PlanProgressNudge()
            if (spec.tools.has("update_plan") or spec.tools.has("plan"))
            else None
        )
        # Known shell sequences belong in one run_steps call, not several bash
        # calls. Remind after a violation when both tools are available.
        run_steps_tracker = (
            RunStepsNudge()
            if spec.tools.has("run_steps") and spec.tools.has("bash")
            else None
        )
        # Polling loops (``sleep N`` / ``while ... sleep`` / ``timeout N sleep``)
        # get one CodeMender EXECUTION HINT after three in a row.
        sleep_poll_tracker = SleepPollNudge() if spec.tools.has("bash") else None
        # Set once the integration step has issued its directive: from then on
        # every tool batch is denied instead of executed (see the dispatch
        # below), and two denial rounds end the run.
        integration_enforced = False
        integration_denial_rounds = 0
        integration_trip_streak = 0
        empty_content_retries = 0
        length_recovery_count = 0
        malformed_tool_call_count = 0
        # True once the guided length recoveries are spent. The final
        # fallback then names the output limit instead of the generic
        # "narrow the task" text (Claude Code's failure is actionable too).
        length_exhausted = False
        nameless_retries = 0
        overflow_recoveries = 0
        had_injections = False
        stop_hook_active = False  # C3.1: set once a Stop hook has forced a continuation
        stop_hook_blocks = 0  # consecutive blocks, for the cap below
        completion_attempts = 0  # reminders sent for spec.completion_requirement
        pseudo_tool_nudges = 0
        skip_stop_check_once = False
        response_ordinal = 0
        _idle_key = spec.session_key or "default"
        _now = asyncio.get_running_loop().time()
        last_model_response_at = self._last_model_response_at.setdefault(
            _idle_key, _now
        )
        # One auto-compact turn per run(): feeds the rapid-refill thrash window.
        _initial_policy = self._window_policy(spec)
        if _initial_policy is not None:
            self._auto_compact_state(spec, _initial_policy).begin_turn()
        memory_context: str | None = None
        memory_context_loaded = False
        # CodeMender P0-4: response-quality state lives for the whole run.
        active_model = spec.model
        fallback_candidates: list[str] = [
            candidate.strip()
            for candidate in dict.fromkeys(spec.model_fallbacks or ())
            if isinstance(candidate, str)
            and candidate.strip()
            and candidate.strip() != spec.model
        ]
        refusal_tracker = RefusalTracker(spec.max_refusal_fallbacks)
        degenerate_tracker = DegenerateOutputTracker(spec.max_degenerate_continues)
        repeated_tool_tracker = (
            RepeatedToolBatchTracker(spec.repeated_tool_batch_threshold)
            if spec.repeated_tool_batch_threshold > 0
            else None
        )

        async def record_response(
            response: LLMResponse,
            context: AgentHookContext,
        ) -> dict[str, int]:
            """Account a provider response before any cancellable tool work."""

            nonlocal response_ordinal
            response_ordinal += 1
            raw_usage = self._with_total(self._usage_dict(response.usage))
            self._accumulate_usage(usage, raw_usage)
            if spec.cost_budget is not None:
                try:
                    spec.cost_budget.charge(active_model, raw_usage)
                except Exception:  # noqa: BLE001 - accounting must not break a run
                    logger.exception(
                        "cost budget charge failed for {}; ignoring",
                        spec.session_key or "default",
                    )
            # The provider just priced this exact history; that number is a
            # better anchor than any estimate of it (§9.1).
            spec.token_meter.observe(raw_usage, messages)
            context.response_ordinal = response_ordinal
            context.response = response
            context.usage = dict(raw_usage)
            context.tool_calls = list(response.tool_calls)
            await hook.on_model_response(context)
            return raw_usage

        initial_drained = await self._try_drain_injections(
            spec,
            messages,
            None,
            phase="before the first model call",
        )
        if initial_drained:
            had_injections = True

        iteration = 0
        sampling_limit = _SamplingLimit(spec.max_iterations)
        time_plan: dict[str, Any] | None = None
        if spec.time_budget_s is not None and spec.time_budget_s > 0:
            time_plan = plan_budget(
                duration_seconds=float(spec.time_budget_s),
                now=asyncio.get_running_loop().time(),
                targets=["turn"],
                turns=1,
                triage_reserve=min(
                    float(TRIAGE_RESERVE_SECONDS), float(spec.time_budget_s) / 2
                ),
            )

        def take_new_input() -> None:
            # Input from outside the run (a user Steer, a sub-agent result)
            # starts the step limit and the stall streaks over.
            sampling_limit.reset()
            if evidence_ledger is not None:
                evidence_ledger.reset_streaks()

        while True:
            if sampling_limit.exhausted:
                resumed = await self._try_drain_injections(
                    spec,
                    messages,
                    None,
                    phase="at the iteration boundary",
                    close_if_empty=True,
                )
                if resumed:
                    had_injections = True
                    take_new_input()
                else:
                    stop_reason = "max_iterations"
                    template = (
                        spec.max_iterations_message or _DEFAULT_MAX_ITERATIONS_MESSAGE
                    )
                    # The ceiling ends the *sampling*, not the work. The runner
                    # cannot see whether what is on disk already solves the task
                    # (a cancelled run with a passing patch is a known outcome),
                    # so it reports what it does know — the budget is spent,
                    # this many tool calls ran, their effects persist — instead
                    # of asserting an outcome it never inspected.
                    final_content = template.format(
                        max_iterations=spec.max_iterations,
                        tool_calls=len(tools_used),
                    )
                    logger.info(
                        "Run hit the iteration ceiling for {}: {} iterations, "
                        "{} tool calls executed; stopping without inspecting "
                        "whether the work is complete",
                        spec.session_key or "default",
                        spec.max_iterations,
                        len(tools_used),
                    )
                    self._append_final_message(messages, final_content)
                    break

            stall = evidence_ledger.stalled if evidence_ledger is not None else None
            if stall is not None:
                resumed = await self._try_drain_injections(
                    spec,
                    messages,
                    None,
                    phase="at a no-progress stop",
                    close_if_empty=True,
                )
                if resumed:
                    had_injections = True
                    take_new_input()
                else:
                    stop_reason = "no_progress"
                    final_content = _NO_PROGRESS_MESSAGE.format(reason=stall)
                    self._append_final_message(messages, final_content)
                    break

            if spec.cost_budget is not None and getattr(
                spec.cost_budget, "exceeded", False
            ):
                stop_reason = "budget_usd"
                final_content = str(spec.cost_budget.stop_message())
                logger.info(
                    "Run hit max_budget_usd for {}: {}",
                    spec.session_key or "default",
                    spec.cost_budget.stop_message(),
                )
                self._append_final_message(messages, final_content)
                break

            if self._token_allowance_spent(spec, usage):
                stop_reason = "token_budget"
                final_content = await self._wrap_up_after_budget(
                    spec,
                    messages,
                    hook,
                    record_response,
                    iteration=iteration,
                    model=active_model,
                )
                self._append_final_message(messages, final_content)
                break

            if (
                time_plan is not None
                and asyncio.get_running_loop().time() >= time_plan["exploration_end"]
            ):
                stop_reason = "time_budget"
                final_content = await self._wrap_up_after_budget(
                    spec,
                    messages,
                    hook,
                    record_response,
                    iteration=iteration,
                    model=active_model,
                )
                self._append_final_message(messages, final_content)
                break

            current_iteration = iteration
            iteration += 1
            sampling_limit.consume()

            check_stop = not skip_stop_check_once
            skip_stop_check_once = False
            if spec.should_stop_callback is not None and check_stop:
                try:
                    stop_requested = await spec.should_stop_callback()
                except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
                    logger.exception(
                        "should_stop_callback failed for {}; continuing run",
                        spec.session_key or "default",
                    )
                    stop_requested = None
                if stop_requested:
                    stop_reason = "callback_stop"
                    logger.info(
                        "Run stopped by callback for {}: {}",
                        spec.session_key or "default",
                        stop_requested,
                    )
                    resumed = await self._try_drain_injections(
                        spec,
                        messages,
                        None,
                        phase="before callback stop",
                        close_if_empty=True,
                    )
                    if resumed:
                        had_injections = True
                        take_new_input()
                        skip_stop_check_once = True
                        continue
                    break

            # Summarization-based compaction (C4a): when the running history
            # nears the budget, replace old turns with a model summary. Persisted
            # in `messages` so later iterations (and turns) reuse it.
            async def record_compaction_response(
                response: LLMResponse, iteration: int = current_iteration
            ) -> None:
                await record_response(
                    response,
                    AgentHookContext(
                        iteration=iteration,
                        messages=messages,
                    ),
                )

            # Cache-cold microcompact: when the gap since the previous model
            # response exceeds the policy's idle arm, the provider's prefix
            # cache has expired. Clearing stale tool results then shrinks the
            # prompt the next request is about to rewrite in full — a free
            # win the pressure-gated ladder below cannot see, because the
            # prompt may still be far below the budget.
            idle_seconds = asyncio.get_running_loop().time() - last_model_response_at
            self._maybe_idle_microcompact(spec, messages, idle_seconds)

            messages[:] = await self._maybe_compact(
                spec,
                messages,
                response_observer=record_compaction_response,
                extra_boundary=repeat_boundary,
                on_summarized=(
                    evidence_ledger.out_of_view if evidence_ledger is not None else None
                ),
            )
            # 2.1.353 idle compaction (precompute / cache-expiry swap / idle
            # summarization). Dormant unless idle_compaction_settings is set.
            if getattr(spec, "idle_compaction_settings", None) is not None:
                messages[:] = await self._maybe_idle_compact(
                    spec,
                    messages,
                    idle_seconds,
                    response_observer=record_compaction_response,
                    on_summarized=(
                        evidence_ledger.out_of_view
                        if evidence_ledger is not None
                        else None
                    ),
                )
            # Consume the loop signal: it buys one early compaction per threshold
            # crossing. The tracker re-arms it at the next threshold.
            repeat_boundary = None
            # What the model is about to read is on record before it reads it.
            self._report_history(spec, messages)

            messages_for_model = self._request_view(
                spec,
                messages,
                iteration=current_iteration,
                media=turn_media.message(),
            )
            if not memory_context_loaded and spec.memory_selector is not None:
                memory_context_loaded = True
                query = self._last_user_text(messages)
                if query:
                    try:
                        memory_context = await spec.memory_selector(query)
                    except Exception:  # noqa: BLE001 - optional recall must not break the turn
                        logger.exception(
                            "memory selector failed for {}; continuing without it",
                            spec.session_key or "default",
                        )
            if memory_context:
                messages_for_model = self._append_system_note(
                    messages_for_model, memory_context
                )
            context = AgentHookContext(
                iteration=current_iteration,
                messages=messages,
            )
            await hook.before_iteration(context)
            await hook.before_model_request(context)
            if __import__("os").environ.get(
                "DEEPCODE_PERF_LOG", ""
            ).strip().lower() in {"1", "true", "yes", "on"}:
                from loguru import logger as _lg2

                _lg2.info(
                    "perf-phase pre-model elapsed_s={}",
                    round(__import__("time").perf_counter() - _run_start, 2),
                )
            _req_t0 = __import__("time").perf_counter()
            prefetch = (
                EarlyToolPrefetch(
                    lambda call: self._run_tool(spec, call, external_lookup_counts),
                    spec,
                )
                if spec.streaming_tool_prefetch
                else None
            )
            response = await self._request_model(
                spec,
                messages_for_model,
                hook,
                context,
                on_tool_call_ready=prefetch.on_tool_call_ready if prefetch else None,
                model=active_model,
            )
            last_model_response_at = asyncio.get_running_loop().time()
            self._last_model_response_at[_idle_key] = last_model_response_at
            raw_usage = await record_response(response, context)
            raw_usage = dict(raw_usage)
            raw_usage["latency_s"] = round(
                __import__("time").perf_counter() - _req_t0, 2
            )
            context.usage = raw_usage
            # Hard USD fuse: checked after every API call (never before — one
            # in-flight response may carry the spend past the cap). No tool
            # calls from this response run, and no further request is issued.
            if spec.cost_budget is not None and getattr(
                spec.cost_budget, "exceeded", False
            ):
                stop_reason = "budget_usd"
                final_content = str(spec.cost_budget.stop_message())
                if hook.wants_streaming():
                    await hook.on_stream_end(context, resuming=False)
                self._append_final_message(messages, final_content)
                context.final_content = final_content
                context.stop_reason = stop_reason
                await hook.after_iteration(context)
                logger.info(
                    "Run hit max_budget_usd after a response for {}: {}",
                    spec.session_key or "default",
                    spec.cost_budget.stop_message(),
                )
                break
            # Perf/prefix breakdown (P0-2/P2-7): what makes up each prompt —
            # tool schemas vs system/env block vs conversation. Only when
            # DEEPCODE_PERF_LOG=1 (measure, then tune).
            if __import__("os").environ.get(
                "DEEPCODE_PERF_LOG", ""
            ).strip().lower() in {"1", "true", "yes", "on"}:
                from loguru import logger as _lg

                _json = __import__("json")
                _tools = spec.tool_definitions()
                _sys_chars = sum(
                    len(str(m.get("content", "")))
                    for m in messages_for_model
                    if isinstance(m, dict) and m.get("role") == "system"
                )
                _all_chars = sum(
                    len(str(m.get("content", "")))
                    for m in messages_for_model
                    if isinstance(m, dict)
                )
                _tool_chars = sum(
                    len(_json.dumps(t, ensure_ascii=False, default=str)) for t in _tools
                )
                _lg.info(
                    "perf-breakdown n_tools={} tool_est={} sys_est={} msgs_est={} prompt_tok={} cache_hit={} latency_s={}",
                    len(_tools),
                    _tool_chars // 4,
                    _sys_chars // 4,
                    _all_chars // 4,
                    raw_usage.get("prompt_tokens"),
                    raw_usage.get("cached_tokens"),
                    raw_usage.get("latency_s"),
                )

            # A tool call whose arguments could not be decoded is not
            # runnable. Claude Code tombstones it, asks once for a valid call,
            # and gives up if the retry also fails; doing anything else risks
            # executing `{}` as if the model had asked for it (a `bash` call
            # that silently runs nothing, a `write` that creates an empty
            # file). The malformed calls are dropped from the response, so no
            # assistant message carrying them enters history or storage.
            malformed_calls = [tc for tc in response.tool_calls if tc.arguments_error]
            if malformed_calls and response.finish_reason != "error":
                malformed_tool_call_count += 1
                if hook.wants_streaming():
                    await hook.on_stream_end(context, resuming=True)
                if malformed_tool_call_count <= _MAX_MALFORMED_TOOL_CALL_RECOVERIES:
                    logger.warning(
                        "Discarding {} malformed tool call(s) on turn {} for "
                        "{} ({}/{}); asking the model to retry",
                        len(malformed_calls),
                        current_iteration,
                        spec.session_key or "default",
                        malformed_tool_call_count,
                        _MAX_MALFORMED_TOOL_CALL_RECOVERIES,
                    )
                    clean_text = hook.finalize_content(context, response.content)
                    if not is_blank_text(clean_text):
                        messages.append(
                            build_assistant_message(
                                clean_text,
                                reasoning_content=response.reasoning_content,
                                reasoning_summary=response.reasoning_summary,
                                provider_state=response.provider_state,
                                thinking_blocks=response.thinking_blocks,
                            )
                        )
                    self._enter_noted(
                        spec,
                        messages,
                        {
                            "role": "user",
                            "content": MALFORMED_TOOL_CALL_RETRY_PROMPT,
                        },
                        "malformed_tool_call",
                    )
                    await hook.after_iteration(context)
                    continue
                logger.error(
                    "Model kept producing unparseable tool calls for {}; "
                    "ending the run",
                    spec.session_key or "default",
                )
                stop_reason = "malformed_tool_call"
                final_content = MALFORMED_TOOL_CALL_FAILURE_MESSAGE
                error = final_content
                self._append_final_message(messages, final_content)
                context.final_content = final_content
                context.error = error
                context.stop_reason = stop_reason
                await hook.after_iteration(context)
                should_continue = await self._try_drain_injections(
                    spec,
                    messages,
                    None,
                    phase="after malformed tool call",
                    close_if_empty=True,
                )
                if should_continue:
                    had_injections = True
                    take_new_input()
                    stop_reason = "completed"
                    error = None
                    continue
                break

            # A call that names no function cannot run, and replaying it would
            # make the provider reject every later request: drop it here and
            # tell the model, rather than running it into an "unknown tool"
            # error that the request view then hides from the model.
            named = [
                tc
                for tc in response.tool_calls
                if isinstance(tc.name, str) and tc.name.strip()
            ]
            nameless_dropped = len(named) != len(response.tool_calls)
            if not nameless_dropped or named:
                nameless_retries = 0
            if nameless_dropped:
                response.tool_calls = named
                # Hooks read the calls from the context (tool events pair them
                # with results): keep it in step with what will run.
                context.tool_calls = list(named)
                logger.warning(
                    "Dropped a tool call with no function name for {}",
                    spec.session_key or "default",
                )
                if not response.tool_calls:
                    nameless_retries += 1
                if (
                    not response.tool_calls
                    and nameless_retries <= _MAX_NAMELESS_RETRIES
                ):
                    # Also for a reply the output limit cut off: length
                    # recovery needs text to continue from, and a tool-call
                    # reply usually has none.
                    # Nothing left to run. Keep what the reply said, tell the
                    # model, and ask again instead of ending the Turn on a
                    # reply that meant to call a tool.
                    if hook.wants_streaming():
                        await hook.on_stream_end(context, resuming=True)
                    if not is_blank_text(response.content or ""):
                        messages.append(
                            build_assistant_message(
                                response.content or "",
                                reasoning_content=response.reasoning_content,
                                reasoning_summary=response.reasoning_summary,
                                provider_state=response.provider_state,
                                thinking_blocks=response.thinking_blocks,
                            )
                        )
                    self._enter_noted(
                        spec,
                        messages,
                        {"role": "user", "content": _NAMELESS_CALL_NOTE},
                        "nameless_tool_call",
                    )
                    await hook.after_iteration(context)
                    continue

            if response.should_execute_tools:
                _branch_state = types.SimpleNamespace(**({_n: None for _n in _TOOL_BRANCH_LOCALS} | locals()))
                _branch_action = await self._run_tool_branch(_branch_state)
                _, _all_chars, _event, _idle_key = (_branch_state._, _branch_state._all_chars, _branch_state._event, _branch_state._idle_key)
                _initial_policy, _json, _now, _overflow_policy = (_branch_state._initial_policy, _branch_state._json, _branch_state._now, _branch_state._overflow_policy)
                _overflow_state, _req_t0, _result, _run_start = (_branch_state._overflow_state, _branch_state._req_t0, _branch_state._result, _branch_state._run_start)
                _sys_chars, _tool_chars, _tools, active_model = (_branch_state._sys_chars, _branch_state._tool_chars, _branch_state._tools, _branch_state.active_model)
                assistant_message, call_arguments, candidate, candidate_code = (_branch_state.assistant_message, _branch_state.call_arguments, _branch_state.candidate, _branch_state.candidate_code)
                check_stop, cited, clean, clean_text = (_branch_state.check_stop, _branch_state.cited, _branch_state.clean, _branch_state.clean_text)
                closing_reminder, command_text, completed_tool_results, completion_attempts = (_branch_state.closing_reminder, _branch_state.command_text, _branch_state.completed_tool_results, _branch_state.completion_attempts)
                context, continuation, current_iteration, degenerate_reason = (_branch_state.context, _branch_state.continuation, _branch_state.current_iteration, _branch_state.degenerate_reason)
                degenerate_tracker, delay, directive, drained = (_branch_state.degenerate_tracker, _branch_state.delay, _branch_state.directive, _branch_state.drained)
                e, empty_content_retries, error, event = (_branch_state.e, _branch_state.empty_content_retries, _branch_state.error, _branch_state.event)
                events, evidence_ledger, external_lookup_counts, failed_plan_ids = (_branch_state.events, _branch_state.evidence_ledger, _branch_state.external_lookup_counts, _branch_state.failed_plan_ids)
                failure_class, failure_route, fallback_candidates, fallback_model = (_branch_state.failure_class, _branch_state.failure_route, _branch_state.fallback_candidates, _branch_state.fallback_model)
                fatal_error, final_content, flagged, had_injections = (_branch_state.fatal_error, _branch_state.final_content, _branch_state.flagged, _branch_state.had_injections)
                hook, idle_seconds, initial_drained, integration_denial_rounds = (_branch_state.hook, _branch_state.idle_seconds, _branch_state.initial_drained, _branch_state.integration_denial_rounds)
                integration_directive, integration_enforced, integration_trip_streak, iteration = (_branch_state.integration_directive, _branch_state.integration_enforced, _branch_state.integration_trip_streak, _branch_state.iteration)
                last_model_response_at, length_exhausted, length_recovery_count, m = (_branch_state.last_model_response_at, _branch_state.length_exhausted, _branch_state.length_recovery_count, _branch_state.m)
                malformed_calls, malformed_tool_call_count, memory_context, memory_context_loaded = (_branch_state.malformed_calls, _branch_state.malformed_tool_call_count, _branch_state.memory_context, _branch_state.memory_context_loaded)
                messages, messages_for_model, missing_toolchain, missing_toolchain_reminder = (_branch_state.messages, _branch_state.messages_for_model, _branch_state.missing_toolchain, _branch_state.missing_toolchain_reminder)
                named, nameless_dropped, nameless_retries, new_events = (_branch_state.named, _branch_state.nameless_dropped, _branch_state.nameless_retries, _branch_state.new_events)
                note_source, overflow_recoveries, plan_reminder, plan_tool = (_branch_state.note_source, _branch_state.overflow_recoveries, _branch_state.plan_reminder, _branch_state.plan_tool)
                plan_tracker, prefetch, prestarted, pruned = (_branch_state.plan_tracker, _branch_state.prefetch, _branch_state.prestarted, _branch_state.pruned)
                pseudo_tool_nudges, query, raw_command, raw_exit_code = (_branch_state.pseudo_tool_nudges, _branch_state.query, _branch_state.raw_command, _branch_state.raw_exit_code)
                raw_metadata, raw_result, raw_usage, record_compaction_response = (_branch_state.raw_metadata, _branch_state.raw_result, _branch_state.raw_usage, _branch_state.record_compaction_response)
                record_response, refusal, refusal_tracker, reminder = (_branch_state.record_response, _branch_state.refusal, _branch_state.refusal_tracker, _branch_state.reminder)
                reminders, repeat_boundary, repeat_tracker, repeated_batch = (_branch_state.reminders, _branch_state.repeat_boundary, _branch_state.repeat_tracker, _branch_state.repeated_batch)
                repeated_tool_tracker, requirement, response, response_ordinal = (_branch_state.repeated_tool_tracker, _branch_state.requirement, _branch_state.response, _branch_state.response_ordinal)
                result, result_message, results, resumed = (_branch_state.result, _branch_state.result_message, _branch_state.results, _branch_state.resumed)
                retry_usage, run_steps_reminder, run_steps_tracker, sampling_limit = (_branch_state.retry_usage, _branch_state.run_steps_reminder, _branch_state.run_steps_tracker, _branch_state.sampling_limit)
                should_continue, skip_stop_check_once, sleep_poll_reminder, sleep_poll_tracker = (_branch_state.should_continue, _branch_state.skip_stop_check_once, _branch_state.sleep_poll_reminder, _branch_state.sleep_poll_tracker)
                spec, stall, step_results, stop_hook_active = (_branch_state.spec, _branch_state.stall, _branch_state.step_results, _branch_state.stop_hook_active)
                stop_hook_blocks, stop_reason, stop_requested, t = (_branch_state.stop_hook_blocks, _branch_state.stop_reason, _branch_state.stop_requested, _branch_state.t)
                take_new_input, tc, template, time_plan = (_branch_state.take_new_input, _branch_state.tc, _branch_state.template, _branch_state.time_plan)
                tool, tool_call, tool_events, tool_message = (_branch_state.tool, _branch_state.tool_call, _branch_state.tool_events, _branch_state.tool_message)
                tools_used, truncated_tool_calls, turn_media, usage = (_branch_state.tools_used, _branch_state.truncated_tool_calls, _branch_state.turn_media, _branch_state.usage)
                useless_streak, warning = (_branch_state.useless_streak, _branch_state.warning)
                if _branch_action == "continue":
                    continue
                if _branch_action == "break":
                    break

            _branch_state = types.SimpleNamespace(**({_n: None for _n in _TOOL_BRANCH_LOCALS} | locals()))
            _branch_action = await self._run_finish_branch(_branch_state)
            _, _all_chars, _event, _idle_key = (_branch_state._, _branch_state._all_chars, _branch_state._event, _branch_state._idle_key)
            _initial_policy, _json, _now, _overflow_policy = (_branch_state._initial_policy, _branch_state._json, _branch_state._now, _branch_state._overflow_policy)
            _overflow_state, _req_t0, _result, _run_start = (_branch_state._overflow_state, _branch_state._req_t0, _branch_state._result, _branch_state._run_start)
            _sys_chars, _tool_chars, _tools, active_model = (_branch_state._sys_chars, _branch_state._tool_chars, _branch_state._tools, _branch_state.active_model)
            assistant_message, call_arguments, candidate, candidate_code = (_branch_state.assistant_message, _branch_state.call_arguments, _branch_state.candidate, _branch_state.candidate_code)
            check_stop, cited, clean, clean_text = (_branch_state.check_stop, _branch_state.cited, _branch_state.clean, _branch_state.clean_text)
            closing_reminder, command_text, completed_tool_results, completion_attempts = (_branch_state.closing_reminder, _branch_state.command_text, _branch_state.completed_tool_results, _branch_state.completion_attempts)
            context, continuation, current_iteration, degenerate_reason = (_branch_state.context, _branch_state.continuation, _branch_state.current_iteration, _branch_state.degenerate_reason)
            degenerate_tracker, delay, directive, drained = (_branch_state.degenerate_tracker, _branch_state.delay, _branch_state.directive, _branch_state.drained)
            e, empty_content_retries, error, event = (_branch_state.e, _branch_state.empty_content_retries, _branch_state.error, _branch_state.event)
            events, evidence_ledger, external_lookup_counts, failed_plan_ids = (_branch_state.events, _branch_state.evidence_ledger, _branch_state.external_lookup_counts, _branch_state.failed_plan_ids)
            failure_class, failure_route, fallback_candidates, fallback_model = (_branch_state.failure_class, _branch_state.failure_route, _branch_state.fallback_candidates, _branch_state.fallback_model)
            fatal_error, final_content, flagged, had_injections = (_branch_state.fatal_error, _branch_state.final_content, _branch_state.flagged, _branch_state.had_injections)
            hook, idle_seconds, initial_drained, integration_denial_rounds = (_branch_state.hook, _branch_state.idle_seconds, _branch_state.initial_drained, _branch_state.integration_denial_rounds)
            integration_directive, integration_enforced, integration_trip_streak, iteration = (_branch_state.integration_directive, _branch_state.integration_enforced, _branch_state.integration_trip_streak, _branch_state.iteration)
            last_model_response_at, length_exhausted, length_recovery_count, m = (_branch_state.last_model_response_at, _branch_state.length_exhausted, _branch_state.length_recovery_count, _branch_state.m)
            malformed_calls, malformed_tool_call_count, memory_context, memory_context_loaded = (_branch_state.malformed_calls, _branch_state.malformed_tool_call_count, _branch_state.memory_context, _branch_state.memory_context_loaded)
            messages, messages_for_model, missing_toolchain, missing_toolchain_reminder = (_branch_state.messages, _branch_state.messages_for_model, _branch_state.missing_toolchain, _branch_state.missing_toolchain_reminder)
            named, nameless_dropped, nameless_retries, new_events = (_branch_state.named, _branch_state.nameless_dropped, _branch_state.nameless_retries, _branch_state.new_events)
            note_source, overflow_recoveries, plan_reminder, plan_tool = (_branch_state.note_source, _branch_state.overflow_recoveries, _branch_state.plan_reminder, _branch_state.plan_tool)
            plan_tracker, prefetch, prestarted, pruned = (_branch_state.plan_tracker, _branch_state.prefetch, _branch_state.prestarted, _branch_state.pruned)
            pseudo_tool_nudges, query, raw_command, raw_exit_code = (_branch_state.pseudo_tool_nudges, _branch_state.query, _branch_state.raw_command, _branch_state.raw_exit_code)
            raw_metadata, raw_result, raw_usage, record_compaction_response = (_branch_state.raw_metadata, _branch_state.raw_result, _branch_state.raw_usage, _branch_state.record_compaction_response)
            record_response, refusal, refusal_tracker, reminder = (_branch_state.record_response, _branch_state.refusal, _branch_state.refusal_tracker, _branch_state.reminder)
            reminders, repeat_boundary, repeat_tracker, repeated_batch = (_branch_state.reminders, _branch_state.repeat_boundary, _branch_state.repeat_tracker, _branch_state.repeated_batch)
            repeated_tool_tracker, requirement, response, response_ordinal = (_branch_state.repeated_tool_tracker, _branch_state.requirement, _branch_state.response, _branch_state.response_ordinal)
            result, result_message, results, resumed = (_branch_state.result, _branch_state.result_message, _branch_state.results, _branch_state.resumed)
            retry_usage, run_steps_reminder, run_steps_tracker, sampling_limit = (_branch_state.retry_usage, _branch_state.run_steps_reminder, _branch_state.run_steps_tracker, _branch_state.sampling_limit)
            should_continue, skip_stop_check_once, sleep_poll_reminder, sleep_poll_tracker = (_branch_state.should_continue, _branch_state.skip_stop_check_once, _branch_state.sleep_poll_reminder, _branch_state.sleep_poll_tracker)
            spec, stall, step_results, stop_hook_active = (_branch_state.spec, _branch_state.stall, _branch_state.step_results, _branch_state.stop_hook_active)
            stop_hook_blocks, stop_reason, stop_requested, t = (_branch_state.stop_hook_blocks, _branch_state.stop_reason, _branch_state.stop_requested, _branch_state.t)
            take_new_input, tc, template, time_plan = (_branch_state.take_new_input, _branch_state.tc, _branch_state.template, _branch_state.time_plan)
            tool, tool_call, tool_events, tool_message = (_branch_state.tool, _branch_state.tool_call, _branch_state.tool_events, _branch_state.tool_message)
            tools_used, truncated_tool_calls, turn_media, usage = (_branch_state.tools_used, _branch_state.truncated_tool_calls, _branch_state.turn_media, _branch_state.usage)
            useless_streak, warning = (_branch_state.useless_streak, _branch_state.warning)
            if _branch_action == "continue":
                continue
            if _branch_action == "break":
                break

        if spec.memory_extractor is not None:
            # After the loop, before the result is returned: the run is over,
            # so a slow side query only delays the caller by its own timeout.
            # Extraction is additive; nothing here can change the outcome.
            try:
                await spec.memory_extractor(list(messages))
            except Exception:  # noqa: BLE001 - optional recall must not fail the turn
                logger.exception(
                    "memory extractor failed for {}; ignoring",
                    spec.session_key or "default",
                )

        if spec.memory_citer is not None and final_content and memory_context:
            # The model saw recalled notes this run: record which ones its
            # final reply cited so usage stats track reliance, not surfacing.
            try:
                cited = spec.memory_citer(final_content)
                if inspect.isawaitable(cited):
                    await cited
            except Exception:  # noqa: BLE001 - bookkeeping must not fail the turn
                logger.exception(
                    "memory citation recorder failed for {}; ignoring",
                    spec.session_key or "default",
                )

        return AgentRunResult(
            final_content=final_content,
            messages=messages,
            tools_used=tools_used,
            usage=usage,
            stop_reason=stop_reason,
            error=error,
            tool_events=tool_events,
            had_injections=had_injections,
            failure_class=failure_class,
            failure_route=failure_route,
        )

    async def _emit_checkpoint(
        self,
        spec: AgentRunSpec,
        payload: dict[str, Any],
    ) -> None:
        callback = spec.checkpoint_callback
        if callback is not None:
            await callback(payload)

    @staticmethod
    def _append_final_message(
        messages: list[dict[str, Any]], content: str | None
    ) -> None:
        if not content:
            return
        if (
            messages
            and messages[-1].get("role") == "assistant"
            and not messages[-1].get("tool_calls")
            and messages[-1].get("content") == content
        ):
            return
        # Appended, never written over: what the model said stays in its
        # history (and on record) as it said it.
        messages.append(build_assistant_message(content))

    @staticmethod
    def _append_model_error_placeholder(messages: list[dict[str, Any]]) -> None:
        if (
            messages
            and messages[-1].get("role") == "assistant"
            and not messages[-1].get("tool_calls")
        ):
            return
        messages.append(build_assistant_message(_PERSISTED_MODEL_ERROR_PLACEHOLDER))

import sys as _sys
from . import runner_tool_turn as _tool_turn_mod
for _k, _v in list(globals().items()):
    if _k not in _tool_turn_mod.__dict__:
        _tool_turn_mod.__dict__[_k] = _v
from . import runner_finish_turn as _finish_turn_mod
for _k, _v in list(globals().items()):
    if _k not in _finish_turn_mod.__dict__:
        _finish_turn_mod.__dict__[_k] = _v
