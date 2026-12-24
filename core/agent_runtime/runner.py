"""Shared execution loop for tool-using agents.

Ported from ``nanobot.agent.runner`` and adapted for DeepCode:

- All ``nanobot.*`` imports rewritten to ``core.*``.
- The single ``render_template`` call for the max-iterations message is
  replaced with an inline string so that no Jinja2 templates folder is
  required.
"""

from __future__ import annotations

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
from deepcode_security.prompt_corpus import is_xml_tool_turn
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


class AgentRunner(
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
                if hook.wants_streaming():
                    await hook.on_stream_end(context, resuming=True)

                repeated_batch = (
                    repeated_tool_tracker.observe(response.tool_calls)
                    if repeated_tool_tracker is not None
                    else 0
                )
                if repeated_batch >= spec.repeated_tool_batch_threshold:
                    # CodeMender P0-4: an identical tool-call batch repeated
                    # turn after turn is a degenerate loop. Do not replay it:
                    # record the call with skipped results so the history stays
                    # valid, then ask once more ("Continue.") or end the run.
                    assistant_message = build_assistant_message(
                        response.content or "",
                        tool_calls=[
                            tc.to_openai_tool_call() for tc in response.tool_calls
                        ],
                        reasoning_content=response.reasoning_content,
                        reasoning_summary=response.reasoning_summary,
                        provider_state=response.provider_state,
                        thinking_blocks=response.thinking_blocks,
                    )
                    messages.append(assistant_message)
                    self._report_history(spec, messages)
                    for tool_call in response.tool_calls:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "name": tool_call.name,
                                "content": _DEGENERATE_TOOL_LOOP_RESULT,
                            }
                        )
                    continuation = degenerate_tracker.next_continue()
                    if continuation is not None:
                        logger.warning(
                            "Identical tool-call batch repeated {}/{} times on "
                            "turn {} for {}; asking again ({}/{})",
                            repeated_batch,
                            spec.repeated_tool_batch_threshold,
                            current_iteration,
                            spec.session_key or "default",
                            degenerate_tracker.continues,
                            degenerate_tracker.max_continues,
                        )
                        self._enter_noted(
                            spec,
                            messages,
                            {
                                "role": "user",
                                "content": DEGENERATE_TOOL_LOOP_NOTE.format(
                                    count=repeated_batch
                                ),
                            },
                            "degenerate_output",
                        )
                        await hook.after_iteration(context)
                        continue
                    logger.warning(
                        "Identical tool-call batch kept repeating on turn {} "
                        "for {}; ending the run",
                        current_iteration,
                        spec.session_key or "default",
                    )
                    stop_reason = "degenerate_output"
                    final_content = DEGENERATE_OUTPUT_MESSAGE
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
                        phase="after degenerate output",
                        close_if_empty=True,
                    )
                    if should_continue:
                        had_injections = True
                        take_new_input()
                        stop_reason = "completed"
                        error = None
                        continue
                    break

                assistant_message = build_assistant_message(
                    response.content or "",
                    tool_calls=[tc.to_openai_tool_call() for tc in response.tool_calls],
                    reasoning_content=response.reasoning_content,
                    reasoning_summary=response.reasoning_summary,
                    provider_state=response.provider_state,
                    thinking_blocks=response.thinking_blocks,
                )
                messages.append(assistant_message)
                # A call is on record before it runs: its effects may outlast
                # this process.
                self._report_history(spec, messages)
                tools_used.extend(tc.name for tc in response.tool_calls)
                await self._emit_checkpoint(
                    spec,
                    {
                        "phase": "awaiting_tools",
                        "iteration": current_iteration,
                        "model": active_model,
                        "assistant_message": assistant_message,
                        "completed_tool_results": [],
                        "pending_tool_calls": [
                            tc.to_openai_tool_call() for tc in response.tool_calls
                        ],
                    },
                )

                await hook.before_execute_tools(context)

                if integration_enforced:
                    # The integration step already told the model to answer;
                    # a further tool request means the directive was ignored.
                    # Deny the batch — counted as tool events, never executed —
                    # and let the hard stop below end the run after the second
                    # refusal instead of spinning on a dead loop.
                    results, new_events, fatal_error = _integration_denial_results(
                        response.tool_calls,
                        integration_trip_streak,
                    )
                    integration_denial_rounds += 1
                else:
                    prestarted = (
                        prefetch.take(response.tool_calls) if prefetch else None
                    )
                    results, new_events, fatal_error = await self._execute_tools(
                        spec,
                        response.tool_calls,
                        external_lookup_counts,
                        prestarted=prestarted,
                    )
                tool_events.extend(new_events)
                for _result, _event in zip(results, new_events):
                    if isinstance(_result, str):
                        self._annotate_tool_event(_result, _event)
                turn_media.add(list(results))
                context.tool_results = list(results)
                context.tool_events = list(new_events)
                completed_tool_results: list[dict[str, Any]] = []
                for tool_call, result in zip(response.tool_calls, results):
                    tool_message = {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "name": tool_call.name,
                        "content": self._normalize_tool_result(
                            spec,
                            tool_call.id,
                            tool_call.name,
                            result,
                        ),
                    }
                    messages.append(tool_message)
                    completed_tool_results.append(tool_message)
                self._report_history(spec, messages)
                # A shell error saying a binary is missing is terminal in
                # CodeMender: stop searching for it and end the run with the
                # cutoff text (also injected below as a nudge). The raw result
                # and the originating call are passed along so probing commands
                # (``mvn -v || true``, ``which mvn``) and commands that exited
                # 0 do not end the run on a false positive.
                missing_toolchain: str | None = None
                for tool_call, raw_result, tool_message in zip(
                    response.tool_calls, results, completed_tool_results
                ):
                    raw_metadata = getattr(raw_result, "metadata", None)
                    step_results = (
                        raw_metadata.get("step_results")
                        if isinstance(raw_metadata, dict)
                        else None
                    )
                    if isinstance(step_results, list):
                        # Fused commands (run_steps) carry one command, output
                        # and exit status per step. Check each step on its own
                        # so a guarded probe inside the sequence keeps the same
                        # exemption as a direct bash call.
                        missing_toolchain = detect_missing_toolchain_in_steps(
                            step_results
                        )
                    else:
                        call_arguments = getattr(tool_call, "arguments", None)
                        command_text = ""
                        if isinstance(call_arguments, dict):
                            raw_command = call_arguments.get(
                                "command"
                            ) or call_arguments.get("cmd")
                            if isinstance(raw_command, str):
                                command_text = raw_command
                        raw_exit_code: int | None = None
                        if isinstance(raw_metadata, dict):
                            candidate_code = raw_metadata.get("exit_code")
                            if isinstance(candidate_code, int) and not isinstance(
                                candidate_code, bool
                            ):
                                raw_exit_code = candidate_code
                        missing_toolchain = detect_missing_toolchain(
                            str(tool_message.get("content", "")),
                            command=command_text or None,
                            exit_code=raw_exit_code,
                        )
                    if missing_toolchain is not None:
                        break
                missing_toolchain_reminder: str | None = None
                if (
                    repeat_tracker is not None
                    or evidence_ledger is not None
                    or useless_streak is not None
                    or plan_tracker is not None
                    or run_steps_tracker is not None
                    or sleep_poll_tracker is not None
                    or missing_toolchain is not None
                    or nameless_dropped
                ):
                    # Observed at the result boundary so denied and failed
                    # calls count too — a model hammering a rejected call is
                    # exactly the loop worth interrupting. The reminder rides
                    # a user message AFTER the results, so the model reads
                    # what happened and then why it should change course.
                    # The repeat half keeps the structured event (tool name,
                    # count, gentle flag) because the compaction boundary below
                    # reads it; the reminder it produced joins the same batch.
                    events = []
                    reminders: list[str] = (
                        [_NAMELESS_CALL_NOTE] if nameless_dropped else []
                    )
                    flagged: set[str] = set()
                    integration_directive: str | None = None
                    plan_reminder: str | None = None
                    run_steps_reminder: str | None = None
                    sleep_poll_reminder: str | None = None
                    if repeat_tracker is not None:
                        for tc in response.tool_calls:
                            event = repeat_tracker.observe_event(tc.name, tc.arguments)
                            if event is not None:
                                events.append(event)
                                reminders.append(event.reminder)
                                flagged.add(tc.id)
                    if evidence_ledger is not None:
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
                        for tc, result_message in zip(
                            response.tool_calls, completed_tool_results
                        ):
                            tool = spec.tools.get(tc.name)
                            reminder = evidence_ledger.observe(
                                tc.name,
                                tc.arguments,
                                result_message.get("content", ""),
                                waits=getattr(tool, "waits", False) is True,
                            )
                            if reminder is not None and tc.id not in flagged:
                                reminders.append(reminder)
                        warning = evidence_ledger.take_warning()
                        if warning is not None:
                            reminders.append(warning)
                    if useless_streak is not None:
                        # The enforced half: unlike the advisory reminders
                        # above, this streak spans ALL tools and counts only
                        # results that added no new evidence. Every result in
                        # the batch is observed — no flagged hand-off — and the
                        # tracker fires exactly once per streak, so a batch
                        # yields at most one directive.
                        for tc, result_message in zip(
                            response.tool_calls, completed_tool_results
                        ):
                            directive = useless_streak.observe(
                                tc.name,
                                tc.arguments,
                                result_message.get("content", ""),
                            )
                            if directive is not None:
                                integration_directive = directive
                                integration_trip_streak = useless_streak.streak
                    if plan_tracker is not None:
                        plan_tool = spec.tools.get("update_plan") or spec.tools.get(
                            "plan"
                        )
                        failed_plan_ids = {
                            str(getattr(tc, "id", "") or "")
                            for tc, raw_result in zip(response.tool_calls, results)
                            if str(getattr(tc, "name", "") or "").lower()
                            in PLAN_TOOL_NAMES
                            and _tool_result_failed(raw_result)
                        }
                        plan_reminder = plan_tracker.observe(
                            response.tool_calls,
                            getattr(plan_tool, "plan", None),
                            failed_call_ids=failed_plan_ids,
                        )
                        if plan_reminder is not None:
                            reminders.append(plan_reminder)
                    if run_steps_tracker is not None:
                        run_steps_reminder = run_steps_tracker.observe(
                            response.tool_calls
                        )
                        if run_steps_reminder is not None:
                            reminders.append(run_steps_reminder)
                    if sleep_poll_tracker is not None:
                        sleep_poll_reminder = sleep_poll_tracker.observe(
                            response.tool_calls
                        )
                        if sleep_poll_reminder is not None:
                            reminders.append(sleep_poll_reminder)
                    if missing_toolchain is not None:
                        missing_toolchain_reminder = missing_toolchain_message(
                            len(tools_used), missing_toolchain
                        )
                        reminders.append(missing_toolchain_reminder)
                    if integration_directive is not None and not integration_enforced:
                        # The trip: fold the directive into the ONE shared user
                        # message — stacking consecutive user turns would not
                        # survive providers that require alternating roles —
                        # appended LAST so it reads after any reminders, then
                        # arm enforcement for every later batch.
                        reminders.append(integration_directive)
                        integration_enforced = True
                    if reminders:
                        note_source = (
                            "nameless_tool_call"
                            if reminders == [_NAMELESS_CALL_NOTE]
                            else "missing_toolchain"
                            if missing_toolchain_reminder is not None
                            and reminders == [missing_toolchain_reminder]
                            else "integration_step"
                            if integration_directive is not None
                            else "plan_progress"
                            if plan_reminder is not None
                            and reminders == [plan_reminder]
                            else "run_steps"
                            if run_steps_reminder is not None
                            and reminders == [run_steps_reminder]
                            else "sleep_poll"
                            if sleep_poll_reminder is not None
                            and reminders == [sleep_poll_reminder]
                            else "repeat_guard"
                        )
                        self._enter_noted(
                            spec,
                            messages,
                            {"role": "user", "content": "\n\n".join(reminders)},
                            note_source,
                        )
                        # Only a *measured* loop — past the first gentle nudge —
                        # is evidence the turn is stuck; the first nudge is just
                        # a hint and must not license a rewrite on its own. Armed
                        # here, consumed by the next compaction decision, so one
                        # crossing buys at most one early compaction.
                        if any(not e.gentle for e in events):
                            repeat_boundary = BoundarySignal(
                                REPEAT_LOOP_KIND,
                                (
                                    f"repeat guard: {events[-1].tool_name} "
                                    f"repeated {events[-1].count}x unchanged"
                                ),
                            )
                if missing_toolchain_reminder is not None:
                    # CodeMender ends the run when a shell reports a required
                    # binary is absent: the nudge is already in the history
                    # above, and the run returns the same text as its final
                    # content so the caller sees why it stopped.
                    stop_reason = "missing_toolchain"
                    final_content = missing_toolchain_reminder
                    logger.info(
                        "Run stopped after {} tool steps: required toolchain "
                        "{} is not installed in $PATH",
                        len(tools_used),
                        missing_toolchain,
                    )
                    self._append_final_message(messages, final_content)
                    context.final_content = final_content
                    context.stop_reason = stop_reason
                    await hook.after_iteration(context)
                    break
                if integration_denial_rounds >= 2:
                    # Two tool batches denied after the integration directive:
                    # the model will not answer on its own, so the harness
                    # ends the run here. Mirrors the fatal path's contract
                    # (final message + hook + context fields) with the
                    # max-iterations path's shape (first-person report, no
                    # error); a queued injection is drained once but a resume
                    # is not honored — the directive already had its chance.
                    await self._try_drain_injections(
                        spec,
                        messages,
                        None,
                        phase="at the integration step",
                        close_if_empty=True,
                    )
                    stop_reason = "integration_step"
                    final_content = _DEFAULT_INTEGRATION_STEP_MESSAGE.format(
                        count=integration_trip_streak,
                        tool_calls=len(tools_used),
                    )
                    logger.info(
                        "Run stopped at the integration step: {} consecutive "
                        "results added no new evidence, {} tool calls denied",
                        integration_trip_streak,
                        len(tools_used),
                    )
                    self._append_final_message(messages, final_content)
                    context.final_content = final_content
                    context.stop_reason = stop_reason
                    await hook.after_iteration(context)
                    break
                if fatal_error is not None:
                    error = f"Error: {type(fatal_error).__name__}: {fatal_error}"
                    final_content = error
                    stop_reason = "tool_error"
                    self._append_final_message(messages, final_content)
                    context.final_content = final_content
                    context.error = error
                    context.stop_reason = stop_reason
                    await hook.after_iteration(context)
                    should_continue = await self._try_drain_injections(
                        spec,
                        messages,
                        None,
                        phase="after tool error",
                        close_if_empty=True,
                    )
                    if should_continue:
                        had_injections = True
                        take_new_input()
                        stop_reason = "completed"
                        error = None
                        continue
                    break
                await self._emit_checkpoint(
                    spec,
                    {
                        "phase": "tools_completed",
                        "iteration": current_iteration,
                        "model": active_model,
                        "assistant_message": assistant_message,
                        "completed_tool_results": completed_tool_results,
                        "pending_tool_calls": [],
                    },
                )
                empty_content_retries = 0
                length_recovery_count = 0
                malformed_tool_call_count = 0
                drained = await self._try_drain_injections(
                    spec,
                    messages,
                    None,
                    phase="after tool execution",
                )
                if drained:
                    had_injections = True
                    take_new_input()
                await hook.after_iteration(context)
                continue

            truncated_tool_calls = (
                response.finish_reason == "length" and response.has_tool_calls
            )
            if response.has_tool_calls:
                logger.warning(
                    "Ignoring tool calls under finish_reason='{}' for {}",
                    response.finish_reason,
                    spec.session_key or "default",
                )

            clean = hook.finalize_content(context, response.content)
            # Truncation must be handled before the generic empty-response
            # retry: an empty retry re-sends the identical conversation, so
            # the model regenerates the same oversized call (observed as
            # 12k→24k→25k-char `write` arguments that never run). The recovery
            # prompt names the truncation and asks for chunked tool calls.
            if response.finish_reason == "length":
                length_recovery_count += 1
                if length_recovery_count <= _MAX_LENGTH_RECOVERIES:
                    logger.info(
                        "Output truncated on turn {} for {} ({}/{}){}; continuing",
                        current_iteration,
                        spec.session_key or "default",
                        length_recovery_count,
                        _MAX_LENGTH_RECOVERIES,
                        " mid tool call" if truncated_tool_calls else "",
                    )
                    if hook.wants_streaming():
                        await hook.on_stream_end(context, resuming=True)
                    if not is_blank_text(clean):
                        messages.append(
                            build_assistant_message(
                                clean,
                                reasoning_content=response.reasoning_content,
                                reasoning_summary=response.reasoning_summary,
                                provider_state=response.provider_state,
                                thinking_blocks=response.thinking_blocks,
                            )
                        )
                    # Model-visible means logged: this recovery prompt joins
                    # the persisted history, so canonical storage must see it.
                    self._enter_noted(
                        spec,
                        messages,
                        build_length_recovery_message(
                            tool_call_truncated=truncated_tool_calls
                        ),
                        "length_recovery",
                    )
                    await hook.after_iteration(context)
                    continue
                length_exhausted = True
                if is_blank_text(clean):
                    # Recovery budget spent with nothing to show. Another
                    # unguided empty retry would truncate the same way; skip
                    # them and let the block below go straight to the
                    # tool-free finalization pass.
                    empty_content_retries = _MAX_EMPTY_RETRIES

            if response.finish_reason != "error" and is_blank_text(clean):
                empty_content_retries += 1
                if empty_content_retries < _MAX_EMPTY_RETRIES:
                    logger.warning(
                        "Empty response on turn {} for {} ({}/{}); retrying",
                        current_iteration,
                        spec.session_key or "default",
                        empty_content_retries,
                        _MAX_EMPTY_RETRIES,
                    )
                    if hook.wants_streaming():
                        await hook.on_stream_end(context, resuming=False)
                    await hook.after_iteration(context)
                    continue
                logger.warning(
                    "Empty response on turn {} for {} after {} retries; attempting finalization",
                    current_iteration,
                    spec.session_key or "default",
                    empty_content_retries,
                )
                if hook.wants_streaming():
                    await hook.on_stream_end(context, resuming=False)
                await hook.before_model_request(context)
                response = await self._request_finalization_retry(
                    spec, messages_for_model, model=active_model
                )
                retry_usage = await record_response(response, context)
                raw_usage = self._merge_usage(raw_usage, retry_usage)
                context.usage = dict(raw_usage)
                clean = hook.finalize_content(context, response.content)

            # CodeMender P0-4: a refusal is not an answer. Attribute it
            # ([pictor]/[csi]/CSI phrase/conversational), keep the session
            # history intact, and retry once on the next fallback model.
            if response.finish_reason != "error":
                refusal = classify_session_refusal(clean)
                if refusal_tracker.observe(refusal):
                    fallback_model = refusal_tracker.take_fallback(
                        fallback_candidates, active_model=active_model
                    )
                    if fallback_model is not None:
                        logger.warning(
                            "Refusal ({}/{}) on turn {} for {}; switching "
                            "model {} -> {}",
                            refusal.category,
                            refusal.source,
                            current_iteration,
                            spec.session_key or "default",
                            active_model,
                            fallback_model,
                        )
                        active_model = fallback_model
                        if repeated_tool_tracker is not None:
                            repeated_tool_tracker.reset()
                        degenerate_tracker.reset()
                        empty_content_retries = 0
                        if hook.wants_streaming():
                            await hook.on_stream_end(context, resuming=True)
                        if not is_blank_text(clean):
                            messages.append(
                                build_assistant_message(
                                    clean,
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
                                "content": MODEL_FALLBACK_NOTE_TEMPLATE.format(
                                    category=refusal.category,
                                    source=refusal.source,
                                    model=active_model,
                                ),
                            },
                            "model_fallback",
                        )
                        await hook.after_iteration(context)
                        continue

                # Degenerate non-blank output (special tokens only, repeated
                # n-gram or line loop): CodeMender asks again in-session with
                # "Continue." up to a bounded number of times, then ends.
                degenerate_reason = ""
                if not is_blank_text(clean):
                    degenerate_reason = degenerate_tracker.observe(clean)
                if degenerate_reason:
                    continuation = degenerate_tracker.next_continue()
                    if continuation is not None:
                        logger.warning(
                            "Degenerate model output ({}) on turn {} for {}; "
                            "asking again ({}/{})",
                            degenerate_reason,
                            current_iteration,
                            spec.session_key or "default",
                            degenerate_tracker.continues,
                            degenerate_tracker.max_continues,
                        )
                        if hook.wants_streaming():
                            await hook.on_stream_end(context, resuming=True)
                        messages.append(
                            build_assistant_message(
                                clean,
                                reasoning_content=response.reasoning_content,
                                reasoning_summary=response.reasoning_summary,
                                provider_state=response.provider_state,
                                thinking_blocks=response.thinking_blocks,
                            )
                        )
                        self._enter_noted(
                            spec,
                            messages,
                            {"role": "user", "content": continuation},
                            "degenerate_output",
                        )
                        await hook.after_iteration(context)
                        continue
                    logger.warning(
                        "Degenerate model output ({}) persisted on turn {} "
                        "for {}; ending the run",
                        degenerate_reason,
                        current_iteration,
                        spec.session_key or "default",
                    )
                    stop_reason = "degenerate_output"
                    final_content = DEGENERATE_OUTPUT_MESSAGE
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
                        phase="after degenerate output",
                        close_if_empty=True,
                    )
                    if should_continue:
                        had_injections = True
                        take_new_input()
                        stop_reason = "completed"
                        error = None
                        continue
                    break

            assistant_message: dict[str, Any] | None = None
            if response.finish_reason != "error" and not is_blank_text(clean):
                assistant_message = build_assistant_message(
                    clean,
                    reasoning_content=response.reasoning_content,
                    reasoning_summary=response.reasoning_summary,
                    provider_state=response.provider_state,
                    thinking_blocks=response.thinking_blocks,
                )

            should_continue = await self._try_drain_injections(
                spec,
                messages,
                assistant_message,
                phase="after final response",
                iteration=current_iteration,
            )
            if should_continue:
                had_injections = True

            if hook.wants_streaming():
                await hook.on_stream_end(context, resuming=should_continue)

            if should_continue:
                take_new_input()
                await hook.after_iteration(context)
                continue

            if response.finish_reason == "error":
                if overflow_recoveries < 1 and is_context_window_error(
                    response, message=clean
                ):
                    overflow_recoveries += 1
                    logger.info(
                        "Context-window overflow on turn {} for {}; recovering once",
                        current_iteration,
                        spec.session_key or "default",
                    )
                    if spec.tool_result_pruner is not None:
                        pruned, _ = spec.tool_result_pruner.prune_messages(messages)
                        messages[:] = pruned
                    messages[:] = self._overflow_reduce(spec, messages)
                    sampling_limit.reset()
                    await hook.after_iteration(context)
                    continue
                final_content = clean or spec.error_message or _DEFAULT_ERROR_MESSAGE
                if is_context_window_error(response, message=clean):
                    # Recovery was already spent and the prompt still
                    # overflows: this is a prefix overflow, not something
                    # auto-compaction can fix. Latch the state so later
                    # turns do not keep buying doomed summaries.
                    _overflow_policy = self._window_policy(spec)
                    if _overflow_policy is not None:
                        _overflow_state = self._auto_compact_state(
                            spec, _overflow_policy
                        )
                        _overflow_state.prefix_overflow = True
                        from core.agent_runtime.auto_compact_window import (
                            PREFIX_OVERFLOW_CODE,
                        )

                        logger.warning(
                            "Auto-compact prefix overflow for {} ({}): "
                            "context-window error persists after recovery — "
                            "compaction cannot help",
                            spec.session_key or "default",
                            PREFIX_OVERFLOW_CODE,
                        )
                stop_reason = "error"
                failure_class = classify_failure(clean)
                failure_route = route_failure(clean, stage="run")["route"]
                error = final_content
                self._append_model_error_placeholder(messages)
                context.final_content = final_content
                context.error = error
                context.stop_reason = stop_reason
                await hook.after_iteration(context)
                should_continue = await self._try_drain_injections(
                    spec,
                    messages,
                    None,
                    phase="after LLM error",
                    close_if_empty=True,
                )
                if should_continue:
                    had_injections = True
                    take_new_input()
                    stop_reason = "completed"
                    error = None
                    continue
                break
            if is_blank_text(clean):
                final_content = (
                    output_limit_exhausted_message(
                        spec.max_tokens
                        if isinstance(spec.max_tokens, int)
                        else getattr(
                            getattr(self.provider, "generation", None),
                            "max_tokens",
                            None,
                        )
                    )
                    if length_exhausted
                    else EMPTY_FINAL_RESPONSE_MESSAGE
                )
                stop_reason = "empty_final_response"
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
                    phase="after empty response",
                    close_if_empty=True,
                )
                if should_continue:
                    had_injections = True
                    take_new_input()
                    stop_reason = "completed"
                    error = None
                    continue
                break

            messages.append(
                assistant_message
                or build_assistant_message(
                    clean,
                    reasoning_content=response.reasoning_content,
                    reasoning_summary=response.reasoning_summary,
                    provider_state=response.provider_state,
                    thinking_blocks=response.thinking_blocks,
                )
            )
            # A reply that ends the turn but encodes a tool call as prose
            # accomplishes nothing. One bounded nudge re-arms it through the
            # real function-calling path; after that the run ends normally.
            if (
                pseudo_tool_nudges < _MAX_PSEUDO_TOOL_NUDGES
                and not response.has_tool_calls
                and not tools_used
            ):
                from core.context_guards import detect_pseudo_tool_call

                if detect_pseudo_tool_call(clean) or is_xml_tool_turn(clean):
                    pseudo_tool_nudges += 1
                    self._enter_noted(
                        spec,
                        messages,
                        {"role": "user", "content": _PSEUDO_TOOL_CALL_NOTE},
                        "pseudo_tool_call",
                    )
                    await hook.after_iteration(context)
                    continue
            # A final answer that leaves this turn's plan open (for example a
            # last step like "summarise in the reply") is a bookkeeping slip,
            # not a finished checklist: remind the model once per plan revision
            # to either close the steps or say what is unfinished. Bounded, so
            # a model that ignores it still ends the turn normally.
            if plan_tracker is not None:
                plan_tool = spec.tools.get("update_plan") or spec.tools.get("plan")
                closing_reminder = plan_tracker.closing_reminder(
                    getattr(plan_tool, "plan", None)
                )
                if closing_reminder is not None:
                    logger.info(
                        "Plan still open at final answer for {}; reminding once",
                        spec.session_key or "default",
                    )
                    self._enter_noted(
                        spec,
                        messages,
                        {"role": "user", "content": closing_reminder},
                        "plan_progress",
                    )
                    await hook.after_iteration(context)
                    continue
            await self._emit_checkpoint(
                spec,
                {
                    "phase": "final_response",
                    "iteration": current_iteration,
                    "model": active_model,
                    "assistant_message": messages[-1],
                    "completed_tool_results": [],
                    "pending_tool_calls": [],
                },
            )
            final_content = clean
            context.final_content = final_content
            context.stop_reason = stop_reason
            await hook.after_iteration(context)
            # Completion requirement (Grok Build completionRequirement): the
            # run may not end until its tool has been called. Remind the model
            # and loop again, backed off and bounded so a stuck run still ends.
            requirement = spec.completion_requirement
            if requirement is not None and not requirement.satisfied(tools_used):
                if completion_attempts < requirement.recovery.max_retries:
                    delay = requirement.recovery.delay_seconds(completion_attempts)
                    completion_attempts += 1
                    if delay > 0:
                        await asyncio.sleep(delay)
                    had_injections = True
                    self._enter_noted(
                        spec,
                        messages,
                        {"role": "user", "content": requirement.reminder_text()},
                        "completion_requirement",
                    )
                    await hook.after_iteration(context)
                    continue
                logger.warning(
                    "Completion requirement not met after {} reminder(s): tool "
                    "`{}` was never called; ending the turn anyway",
                    completion_attempts,
                    getattr(requirement, "tool", "?"),
                )
            # Stop hook (C3.1): a last chance to keep the turn going. If it asks
            # to continue, inject its reason as a follow-up and loop again. The
            # `stop_hook_active` lets a well-behaved hook stand down after one
            # continuation so a closure check cannot loop on itself.
            continuation = await self._run_stop_hook(spec, stop_hook_active)
            if continuation is not None:
                stop_hook_blocks += 1
                if (
                    spec.stop_hook_block_cap > 0
                    and stop_hook_blocks > spec.stop_hook_block_cap
                ):
                    # The hook is not converging. Ending here is the only way
                    # out: the alternative is one model call per block until
                    # max_iterations, all of them producing the same ending.
                    logger.warning(
                        "A Stop hook blocked the turn from ending {} consecutive "
                        "times (cap {}); ending the turn anyway",
                        stop_hook_blocks - 1,
                        spec.stop_hook_block_cap,
                    )
                else:
                    stop_hook_active = True
                    had_injections = True
                    # Model-visible means logged: the continuation joins the
                    # persisted history, so canonical storage must see it.
                    self._enter_noted(
                        spec,
                        messages,
                        {"role": "user", "content": continuation},
                        "stop_hook",
                    )
                    await hook.after_iteration(context)
                    continue

            resumed = await self._try_drain_injections(
                spec,
                messages,
                None,
                phase="at final close",
                close_if_empty=True,
            )
            if resumed:
                had_injections = True
                take_new_input()
                continue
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
