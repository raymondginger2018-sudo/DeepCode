"""AgentSession — the engine behind the SQ/EQ protocol (L1).

Consumes :data:`~core.events.protocol.Op` submissions and emits
:class:`~core.events.protocol.Event` messages onto an event queue, driving
the shared kernel (:class:`~core.agent_runtime.runner.AgentRunner`) for a
turn. This is the reusable seam every frontend attaches to — a TUI, a
headless runner, the web backend, or a test all speak the same protocol and
never touch the kernel directly.

Design:
- one active turn at a time (a new ``UserInput`` while busy is rejected);
- conversation history persists across turns on the session;
- tool lifecycle + completion stream out as events *while* the turn runs,
  via an :class:`_EventEmittingHook` bridged onto the kernel's hook seam —
  so this is a live integration of the event vocabulary, not a post-hoc
  projection.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger

from core.agent_runtime.compaction import message_chars
from core.agent_runtime.compaction_policy import CompactionClock
from core.agent_runtime.context import EnvironmentContext
from core.agent_runtime.helpers import user_message
from core.agent_runtime.microcompact import MicrocompactPolicy
from core.agent_runtime.pruner import ToolResultPruner
from core.agent_runtime.runner import AgentRunSpec
from core.agent_runtime.runner_factory import new_agent_runner
from core.agent_runtime.token_meter import ProviderAnchoredTokenMeter
from core.agent_runtime.tools.registry import ToolRegistry
from core.events.protocol import (
    PLAN_TOOL_NAMES,
    AgentMessage,
    AgentMessagePhase,
    ErrorEvent,
    Event,
    Interrupt,
    Op,
    Shutdown,
    ShutdownComplete,
    SkillLoaded,
    SkillLoadFailed,
    Submission,
    TaskComplete,
    TurnStarted,
    UserInput,
    parse_plan_update,
)
from core.mcp.models import McpStartupError
from core.mcp.runtime import McpSessionRuntime
from core.providers.base import LLMProvider
from core.providers.catalog import context_window_for
from core.skills.models import SkillError
from core.skills.runtime import SkillRuntime, SkillTurnContext
from core.events.session_hooks import (
    SessionHookMixin,
    _EventEmittingHook,
    _stop_continuation_reason,
)
from core.events.session_hooks import display_preview  # noqa: F401 - re-exported for callers

# Claude-Code-shaped tool-result budget: a result larger than this is spilled
# to disk (full text recoverable via the returned path) and the model sees a
# short preview instead. 60k chars ≈ 15k tokens *per resident result* is the
# dominant per-turn history inflater on long sessions; 25k keeps whole diffs
# and log tails while old results stop crowding every request. Hosts can tune
# it via ``agents.defaults.max_tool_result_chars``.
_DEFAULT_MAX_TOOL_RESULT_CHARS = 25_000

# Sentinel for "host did not configure a tool-result pruner": the session then
# leaves the runner's default policy in place. ``None`` is a real choice —
# it disables the model-free middle-prune pass entirely.
_UNSET_PRUNER = object()

# P1-4 (GenAI course lesson 05): the tool loop + structured outputs run at a
# low temperature so repeated executions are reproducible (0.1 vs 0.9 variance
# is the lesson's canonical trap). Creative subtasks override explicitly via
# the execution profile / provider default. reasoning/effort models may ignore
# temperature — that is their documented behavior, not a wiring bug.
_DEFAULT_TOOL_LOOP_TEMPERATURE = 0.1


def _model_fallbacks_from_env() -> tuple[str, ...]:
    """P0-4 refusal fallback chain from ``DEEPCODE_MODEL_FALLBACKS``.

    Comma-separated model ids tried in order when the model replies with a
    policy refusal. Empty (the default) disables the switch — the refusal is
    then returned as the final answer, unchanged from before.
    """

    raw = os.environ.get("DEEPCODE_MODEL_FALLBACKS", "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


class AgentSession(SessionHookMixin):
    """A conversational agent addressed through the SQ/EQ protocol."""

    def __init__(
        self,
        provider: LLMProvider,
        tools: ToolRegistry,
        *,
        model: str,
        system_prompt: str | list[dict[str, Any]] = "",
        max_iterations: int | None = None,
        permission_checker: Any | None = None,
        approval_callback: Any | None = None,
        injection_callback: Any | None = None,
        context_note_sink: Any | None = None,
        history_sink: Any | None = None,
        hooks_engine: Any | None = None,
        # Extension-API intercept hooks composed after external policy hooks
        # (pre) and before external post hooks (post); None is zero cost.
        extra_pre_tool_hook: Any | None = None,
        extra_post_tool_hook: Any | None = None,
        agent_context: tuple[str, str] | None = None,
        context_window_tokens: int | None = None,
        microcompact: bool = False,
        auto_compact_enabled: bool = True,
        auto_compact_window: int | str | None = None,
        subagent_auto_compact_window: int | str | None = None,
        cli_auto_compact_window: int | str | None = None,
        server_auto_compact_window: int | str | None = None,
        completion_requirement: Any | None = None,
        idle_compaction_settings: Any | None = None,
        max_tool_result_chars: int | None = None,
        tool_result_pruner: ToolResultPruner | None | object = _UNSET_PRUNER,
        workspace: str | Path | None = None,
        streaming: bool = False,
        streaming_transport: bool | None = None,
        skill_runtime: SkillRuntime | None = None,
        execution_profile: Any | None = None,
        tool_filter: Any | None = None,
        closure_callback: Any | None = None,
        token_allowance: Any | None = None,
        cost_budget: Any | None = None,
        mcp_runtime: McpSessionRuntime | None = None,
        compaction_clock: CompactionClock | None = None,
        provider_cleanup: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._runner = new_agent_runner(provider)
        # Boundary-aware compaction clock: allows a rewrite just after the
        # agent closes or advances a plan step when the economics repay it.
        # The pressure gauge remains the unconditional backstop.
        self._compaction_clock = (
            compaction_clock if compaction_clock is not None else CompactionClock()
        )
        self._provider = provider
        self._provider_cleanup = provider_cleanup
        self._tools = tools
        self._model = model
        self._system_prompt = system_prompt
        self._max_iterations = max_iterations
        self._permission_checker = permission_checker
        self._approval_callback = approval_callback
        # Drains delegated sub-agents' results into this turn (see AgentControl).
        self._injection_callback = injection_callback
        # Records mid-turn model-visible messages into canonical history
        # (model-visible means logged); None keeps the kernel host-agnostic.
        self._context_note_sink = context_note_sink
        # Receives the model history each time the runner reports it, so a
        # host can record a Turn as it happens rather than when it ends.
        self._history_sink = history_sink
        # External-command hooks (C3). Fires SessionStart (once) + UserPromptSubmit
        # (each prompt) here, and PreToolUse/PostToolUse in the runner. None when
        # no hooks are configured, so the whole feature is dormant at zero cost.
        self._hooks_engine = hooks_engine
        self._extra_pre_tool_hook = extra_pre_tool_hook
        self._extra_post_tool_hook = extra_post_tool_hook
        if hooks_engine is not None:
            # Model-backed hooks (``type: prompt|agent``) need this session's
            # provider; attach it before any event can dispatch.
            hooks_engine.set_prompt_runner(self._run_model_hook)
        self._session_started = False
        self._session_end_fired = False
        self._session_end_lock = asyncio.Lock()
        # When this session is a spawned sub-agent, (agent_id, agent_type) — its
        # lifecycle fires SubagentStart/SubagentStop instead of SessionStart/Stop.
        self._agent_context = agent_context
        # Context-window budget that arms the runner's compaction ladder
        # (prune → summarize → _snip_history). Left unset it stays dormant and a
        # long enough session overflows the model; resolving it from the
        # model catalog is what makes "long sessions don't crash" (P2 exit
        # criterion) true for every AgentSession frontend — exec, TUI, web.
        self._context_window_tokens = context_window_tokens or context_window_for(model)
        # Perf/compact override: tighten or widen the compaction ladder from the
        # environment (DEEPCODE_CONTEXT_WINDOW) without editing model config —
        # a smaller budget compacts earlier → smaller prompts, less $, faster TTFT.
        import os as _os

        _cw = _os.environ.get("DEEPCODE_CONTEXT_WINDOW", "").strip()
        if _cw.isdigit():
            self._context_window_tokens = int(_cw)
        # User-facing microcompact switch: arms the model-free stale-tool-result
        # clear in the runner's pressure gate (see core.agent_runtime.
        # microcompact). Enabled by default in the config layer (Claude-Code-like
        # "clear old, already-consumed tool output"); a caller can still pass
        # False explicitly to opt out.
        self._microcompact = microcompact
        if self._hooks_engine is not None and hasattr(
            self._hooks_engine, "set_context_window_size"
        ):
            self._hooks_engine.set_context_window_size(self._context_window_tokens)
        # 2.1.353-calibrated auto-compaction window / idle compaction. A None
        # ``idle_compaction_settings`` resolves from env + defaults so every
        # AgentSession gets the mechanism; the runner keeps the legacy trigger
        # for small (< 100k) context windows.
        from core.agent_runtime.idle_compaction import IdleCompactionSettings

        self._auto_compact_enabled = bool(auto_compact_enabled)
        self._auto_compact_window = auto_compact_window
        self._subagent_auto_compact_window = subagent_auto_compact_window
        self._cli_auto_compact_window = cli_auto_compact_window
        self._server_auto_compact_window = server_auto_compact_window
        self._completion_requirement = completion_requirement
        # Lazily-built manager for server-managed window hot updates (2.1.352:
        # running sessions follow changes to a managed window). The runner
        # re-resolves the window every turn, so storing the value on the
        # session is enough for the next turn to see it.
        self._auto_compact_window_manager: Any | None = None
        self._idle_compaction_settings = (
            idle_compaction_settings
            if idle_compaction_settings is not None
            else IdleCompactionSettings.from_sources(env=_os.environ)
        )
        # One-shot idle-compaction entry signals (2.1.353): ``resumed`` is
        # armed by load_history (session resume), ``away`` by mark_away()
        # (host saw the user return after an absence). Both are consumed by
        # the next turn's AgentRunSpec.
        self._resume_compaction_pending = False
        self._away_compaction_pending = False
        # Resolved cap for tool results entering the model-visible history.
        # None keeps the module default; hosts wire it from user settings.
        self._max_tool_result_chars = (
            max_tool_result_chars or _DEFAULT_MAX_TOOL_RESULT_CHARS
        )
        # Model-free middle-prune of oversized tool results (see
        # core.agent_runtime.pruner). ``_UNSET_PRUNER`` keeps the runner's
        # default policy; ``None`` disables the pass; a ``ToolResultPruner``
        # replaces the thresholds (agents.defaults.tool_result_prune_*).
        self._tool_result_pruner = (
            ToolResultPruner()
            if tool_result_pruner is _UNSET_PRUNER
            else tool_result_pruner
        )
        # The execution root is model-visible Turn context, not just an
        # implementation detail of file and shell tools. This keeps Skill
        # resource paths from being mistaken for the task workspace.
        self._workspace = (
            Path(workspace).expanduser().resolve(strict=False)
            if workspace is not None
            else None
        )
        # When on, assistant text streams out as AgentMessageDelta events
        # (terminated by the authoritative AgentMessage). Interactive
        # frontends enable this; headless NDJSON consumers leave it off.
        self._streaming = streaming
        # Provider streaming is also the liveness mechanism for long reasoning.
        # It can remain enabled when a headless client does not want token
        # deltas projected into its event stream.
        self._streaming_transport = (
            streaming if streaming_transport is None else streaming_transport
        )
        # Skills are resolved here, at the frontend-neutral turn boundary.
        # A turn holds one immutable catalog snapshot, so a concurrent file
        # change can only affect the next turn.
        self._skill_runtime = skill_runtime
        # Application-owned dynamic capability narrowing (for example Goal
        # tools that exist only during a Goal-associated Turn). It composes with the
        # Skill visibility snapshot and can never add registry capabilities.
        self._tool_filter = tool_filter
        # Optional application-owned clean-exit check. Goal-associated Turns use
        # this to ask the model for one final complete/blocked/continue decision;
        # ordinary Turns leave it unset.
        self._closure_callback = closure_callback
        # Optional application-owned token limit, asked before every model
        # request (see ``AgentRunSpec.token_allowance``). Goal Turns use it so
        # a Goal's budget holds inside a Turn.
        self._token_allowance = token_allowance
        # Optional hard USD spend fuse (core.agent_runtime.cost_budget). Shared
        # across every run this session builds, so the cap is cumulative over
        # the session rather than per Turn.
        self._cost_budget = cost_budget
        # P1-5: compaction summaries → memory vault (compacted sessions stay
        # retrievable). Built once here so auto and manual compaction share it.
        self._compaction_summary_sink = self._make_compaction_summary_sink()
        from core.loop.side_query import (
            memory_citer_for,
            memory_extractor_for,
            memory_selector_for,
        )

        # Memory recall (per request) and extraction (per run) need a small
        # side model. Wired here, once, so the Turn boundary stays the only
        # place that decides; a workspace without a memory folder, or a host
        # without a side query, gets None and pays nothing.
        self._memory_selector = memory_selector_for(self._workspace)
        self._memory_extractor = memory_extractor_for(self._workspace)
        # Local citation bookkeeping: bumps usage for notes the final reply
        # cites, when memory context was injected this run.
        self._memory_citer = memory_citer_for(self._workspace)
        self._mcp_runtime = mcp_runtime
        # Session-teardown callbacks: run once from aclose() before resources
        # are released. Used by best-effort post-session reconciliation (e.g.
        # the protected-config guard restoring files a session touched).
        self._shutdown_callbacks: list[Callable[[], Any]] = []
        # Secret-free immutable selection used by persistence/frontends.
        self.execution_profile = execution_profile

        self._events: asyncio.Queue[Event] = asyncio.Queue()
        self._history: list[dict[str, Any]] = []
        self._seq = 0
        self._busy = False
        self._last_usage: dict[str, int] = {}
        # One meter for the whole conversation. The spec is rebuilt every
        # Turn, so a per-spec meter would lose its anchor at exactly the
        # boundary where an accurate one matters most: the first request of
        # a new Turn over a long history.
        self._token_meter = ProviderAnchoredTokenMeter()
        self._current_task: asyncio.Task | None = None
        self._active_turn_task: asyncio.Task | None = None
        self._submission_id: ContextVar[str | None] = ContextVar(
            f"deepcode_submission_{id(self)}", default=None
        )

    # -- event queue -------------------------------------------------------

    def _emit(self, msg) -> None:
        self._seq += 1
        self._events.put_nowait(
            Event(
                id=str(self._seq),
                msg=msg,
                submission_id=self._submission_id.get(),
            )
        )

    def _make_compaction_summary_sink(self):
        """P1-5: build the compaction → memory deposit callable (never raises).

        The sink runs the memory write on a daemon thread (non-blocking) so
        compaction never stalls the turn. Without a workspace there is no
        memory directory to write to, so the sink is a no-op. Fires the P1-3
        canonical ``memory.compaction.deposited`` event on success.
        """

        def _deposit(summary: str, anchor: dict[str, Any] | None = None) -> None:
            import threading

            if self._workspace is None:
                return

            def _work() -> None:
                try:
                    from core.harness.memory import write_compaction_summary

                    write_compaction_summary(self._workspace, summary, anchor)
                    try:
                        from core.observability.events import emit_event

                        emit_event(
                            "memory.compaction.deposited",
                            session=(anchor or {}).get("session_key"),
                            chars=len(summary or ""),
                            phase=(anchor or {}).get("phase"),
                        )
                    except Exception:  # noqa: BLE001, S110
                        pass
                except Exception:  # noqa: BLE001 - memory work never breaks turns
                    logger.debug("compaction summary deposit failed", exc_info=True)

            try:
                thread = threading.Thread(
                    target=_work,
                    name="compaction-memory",
                    daemon=True,
                )
                thread.start()
            except Exception:  # noqa: BLE001, S110
                pass

        return _deposit

    async def next_event(self) -> Event:
        return await self._events.get()

    async def settle_events(self, *, max_yields: int = 100) -> None:
        """Let the stream consumer take every event emitted so far.

        The Turn consumer records each event synchronously as it takes it, and
        it takes everything queued in one go, so once the queue is empty the
        Turn record shows every step reported before this call. Bounded: with
        no consumer running the queue never empties, and this simply returns.
        """

        for _ in range(max_yields):
            if self._events.empty():
                return
            await asyncio.sleep(0)

    async def run_stream(self, op: Op):
        """Submit ``op`` and yield events live until the turn ends.

        The streaming consumer API every frontend uses (``deepcode exec``,
        a TUI, the web backend): events arrive as they happen rather than
        all at once. A ``UserInput`` turn always ends with ``task_complete``
        (even on interrupt/error), and ``Shutdown`` with ``shutdown_complete``,
        so the loop terminates.
        """
        submission = Submission(id=uuid4().hex, op=op)
        async for event in self.run_stream_envelope(submission):
            yield event

    async def run_stream_envelope(self, submission: Submission):
        """Submit one SQ envelope and stream through its terminal event."""

        task = asyncio.ensure_future(self.submit_envelope(submission))
        try:
            while True:
                event = await self.next_event()
                yield event
                if event.submission_id == submission.id and event.msg.type in (
                    "task_complete",
                    "shutdown_complete",
                ):
                    break
        except BaseException:
            # Cancellation of the stream is the Turn interrupt boundary. Do
            # not keep awaiting a provider/tool submission that the caller has
            # explicitly abandoned; propagate cancellation into the active
            # task and wait only for its cleanup.
            if task.cancelling() == 0:
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        else:
            await task

    def drain_events(self) -> list[Event]:
        """Non-blocking: pop all currently queued events (handy for tests)."""
        out: list[Event] = []
        while not self._events.empty():
            out.append(self._events.get_nowait())
        return out

    @property
    def history(self) -> list[dict[str, Any]]:
        return list(self._history)

    @property
    def last_usage(self) -> dict[str, int]:
        """Usage observed so far in the current or most recent Turn."""

        return dict(self._last_usage)

    def _record_usage(self, usage: dict[str, int]) -> None:
        for key, value in usage.items():
            self._last_usage[key] = self._last_usage.get(key, 0) + value
        # Perf/cost visibility (P0-2): one line per model response when
        # DEEPCODE_PERF_LOG=1. DeepSeek reports cache hits as
        # prompt_cache_hit_tokens / prompt_cache_miss_tokens — a rising hit
        # ratio is what tells us prompt caching is actually working.
        import os as _os

        if _os.environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from loguru import logger as _lg

            _hit = (
                usage.get("prompt_cache_hit_tokens")
                or usage.get("cache_read_input_tokens")
                or usage.get("cached_tokens")
            )
            _miss = usage.get("prompt_cache_miss_tokens") or usage.get(
                "cache_creation_input_tokens"
            )
            _lg.info(
                "perf prompt={} completion={} cache_hit={} cache_miss={} latency_s={}",
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
                _hit,
                _miss,
                usage.get("latency_s"),
            )

    def _keep_history(self, messages: list[dict[str, Any]]) -> None:
        """Follow the runner's history as it grows.

        A Turn that is stopped or fails keeps what the model already saw and
        did, the same as one that finishes.
        """
        self._history = [m for m in messages if m.get("role") != "system"]
        if self._history_sink is not None:
            self._history_sink(self.history)

    def load_history(self, messages: list[dict[str, Any]]) -> None:
        """Replace the conversation history (session resume).

        ``messages`` are chat-format dicts (``{"role", "content"}``); the
        system prompt is prepended per turn, so it must not be included.
        A non-empty load arms the one-shot resume compaction signal so the
        first turn can swap in a summary ("Resumed from a summary").
        """
        self._history = [dict(m) for m in messages]
        self._resume_compaction_pending = bool(self._history)
        self._restore_plan_from_history()
        if self._history:
            # A fresh resume may compact again even if an earlier resume
            # already consumed the signal in this runner.
            try:
                self._runner.reset_idle_compaction_signals(None)
            except Exception:  # noqa: BLE001 - signal reset is best-effort
                pass

    def _restore_plan_from_history(self) -> None:
        """Seed the plan tool from the newest valid persisted plan call.

        App-server session rebuilds and CLI resumes create a fresh
        ``UpdatePlanTool``; replaying the last ``update_plan``/``plan``
        arguments keeps the checklist visible and lets the model continue it.
        An empty history (or no valid plan call) clears any stale state.
        """
        tools = self._tools
        if tools is None:
            return
        tool = tools.get("update_plan") or tools.get("plan")
        restore = getattr(tool, "restore_plan", None)
        if not callable(restore):
            return
        latest = None
        for message in self._history:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            calls = message.get("tool_calls")
            if not isinstance(calls, list):
                continue
            for call in calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function")
                if not isinstance(function, dict):
                    continue
                if (
                    str(function.get("name") or "").strip().lower()
                    not in PLAN_TOOL_NAMES
                ):
                    continue
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except json.JSONDecodeError:
                        continue
                if not isinstance(arguments, dict):
                    continue
                try:
                    latest = parse_plan_update(arguments)
                except ValueError:
                    continue
        restore(latest.plan if latest is not None else ())

    def mark_away(self) -> None:
        """Signal that the user returned after an absence.

        The next turn passes ``away=True`` to the runner; when the session
        is past the idle threshold a held summary is swapped in as the
        "Compacted using a summary written while you were away" summary.
        """
        self._away_compaction_pending = True

    def set_server_auto_compact_window(self, value: Any) -> Any:
        """Apply a server-managed ``autoCompactWindow`` hot (next turn).

        Mirrors Claude Code 2.1.352: running sessions follow changes to a
        managed window without a restart. The window is re-resolved on every
        turn from the session fields, so updating them is enough — the
        manager call validates/records the value the same way the standalone
        manager API does.
        """
        from core.agent_runtime.auto_compact_window import AutoCompactWindowManager

        if self._auto_compact_window_manager is None:
            self._auto_compact_window_manager = AutoCompactWindowManager(
                self._context_window_tokens,
                configured=self._auto_compact_window,
                model_id=self._model,
            )
        resolved = self._auto_compact_window_manager.apply_server_window(value)
        self._server_auto_compact_window = value
        return resolved

    def clear_server_auto_compact_window(self) -> None:
        """Remove a server-managed window; the next turn re-resolves normally."""
        if self._auto_compact_window_manager is not None:
            self._auto_compact_window_manager.clear_server_window()
        self._server_auto_compact_window = None

    def _sync_environment_context(self) -> None:
        """Keep one durable environment slot at the front of history.

        Rewritten only when cwd, shell, or calendar date actually change so
        later turns stay append-only. Missing from a resumed excerpt, it is
        inserted once at index 0.
        """
        if self._workspace is None:
            return
        current = EnvironmentContext.for_workspace(self._workspace)
        for index, message in enumerate(self._history):
            if EnvironmentContext.is_history_message(message):
                if not current.matches_message(message):
                    self._history[index] = current.message()
                return
        self._history.insert(0, current.message())

    async def compact(
        self, *, instructions: str | None = None, intra_turn: bool = False
    ) -> dict[str, Any]:
        """Manually summarize older history (the `/compact` command, per dsh).

        Operates on the RESIDENT model context only — the canonical Session
        log is append-only and stays untouched, exactly like `/clear`'s
        ``load_history([])``. Raises :class:`RuntimeError` with a stable
        message when a Turn is active (the runner owns the history while it
        runs) or when there is nothing worth compacting; on success the
        report carries what changed so the caller can show it.

        ``instructions`` carries ``/compact <focus>``: extra guidance for the
        summarizer (what to preserve), not a new user message.
        """
        task = self._active_turn_task or self._current_task
        if task is not None and not task.done():
            raise RuntimeError("Compaction is unavailable while a Turn is active.")
        spec = AgentRunSpec(
            initial_messages=[],
            tools=self._tools,
            model=self._model,
            max_iterations=1,
            max_tool_result_chars=self._max_tool_result_chars,
            context_window_tokens=self._context_window_tokens,
            token_meter=self._token_meter,
            compaction_summary_sink=self._compaction_summary_sink,
            cost_budget=self._cost_budget,
        )
        before = list(self._history)
        compacted, reason = await self._runner.compact_history(
            spec, before, instructions=instructions, intra_turn=intra_turn
        )
        if compacted is None:
            raise RuntimeError(reason)
        self._history = compacted
        return {
            "replaced_messages": len(before) - len(compacted),
            "messages_before": len(before),
            "messages_after": len(compacted),
            "chars_before": sum(message_chars(m) for m in before),
            "chars_after": sum(message_chars(m) for m in compacted),
        }

    # -- submission handling ----------------------------------------------

    async def submit(self, op: Op) -> None:
        """Process one submission, emitting events onto the queue."""
        if isinstance(op, UserInput):
            try:
                await self._run_user_input(op)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001 - a crashed turn must end
                # The stream consumer blocks until a terminal event; an
                # unexpected crash inside the turn would otherwise hang every
                # client forever with no error.
                from loguru import logger as _lg

                _lg.opt(exception=exc).error("turn crashed before a terminal event")
                self._emit(ErrorEvent(message=f"turn failed: {exc}"))
                self._emit(TaskComplete(final_text=None, stop_reason="error"))
        elif isinstance(op, Interrupt):
            task = self._active_turn_task or self._current_task
            if task is not None and not task.done() and task.cancelling() == 0:
                task.cancel()
        elif isinstance(op, Shutdown):
            # SessionEnd fires exactly once, here — at the real session
            # termination boundary — never per turn. Per-turn notifications
            # are the Stop event's job (see _EVENTS_WITHOUT_MATCHER).
            await self._run_end_hook(reason="other")
            self._emit(ShutdownComplete())
        else:  # pragma: no cover - exhaustive guard
            self._emit(ErrorEvent(message=f"unknown op: {op!r}"))

    async def submit_envelope(self, submission: Submission) -> None:
        token = self._submission_id.set(submission.id)
        try:
            await self.submit(submission.op)
        finally:
            self._submission_id.reset(token)

    async def _run_user_input(self, op: UserInput | str) -> None:
        """Resolve one immutable turn and run it through the shared kernel.

        ``str`` remains accepted for compatibility with older direct tests and
        integrations; protocol callers should send :class:`UserInput`.
        """
        user_input = op if isinstance(op, UserInput) else UserInput(text=op)
        text = user_input.text
        images = tuple(user_input.images)
        if self._busy:
            self._emit(ErrorEvent(message="a turn is already in progress"))
            self._emit(TaskComplete(final_text=None, stop_reason="busy"))
            return
        self._busy = True
        self._last_usage = {}
        self._active_turn_task = asyncio.current_task()
        import os as _os
        import time as _time

        _turn_t0 = _time.perf_counter()
        if _os.environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from loguru import logger as _lg

            _lg.info("perf-turn user_input_start")
        skill_context: SkillTurnContext | None = None
        skill_token = None
        terminal: TaskComplete | None = None
        try:
            if self._mcp_runtime is not None:
                try:
                    await self._mcp_runtime.ensure_started()
                except McpStartupError as exc:
                    self._emit(ErrorEvent(message=str(exc)))
                    terminal = TaskComplete(
                        final_text=None,
                        stop_reason="mcp_startup_failed",
                    )
                    return
            if _os.environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }:
                from loguru import logger as _lg

                _lg.info(
                    "perf-turn mcp_ready elapsed_s={}",
                    round(_time.perf_counter() - _turn_t0, 2),
                )
            if self._skill_runtime is not None:
                try:
                    skill_context, skill_token = self._skill_runtime.begin_turn(
                        text,
                        user_input.skills,
                        available_tools=tuple(self._tools.tool_names),
                        available_mcp_servers=(
                            self._mcp_runtime.skill_capabilities
                            if self._mcp_runtime is not None
                            else None
                        ),
                    )
                except SkillError as exc:
                    self._emit(
                        SkillLoadFailed(
                            message=str(exc),
                            skill_id=(
                                user_input.skills[0].skill_id
                                if user_input.skills
                                else None
                            ),
                        )
                    )
                    self._emit(ErrorEvent(message=str(exc)))
                    terminal = TaskComplete(
                        final_text=None,
                        stop_reason="invalid_skill",
                    )
                    return

            if _os.environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }:
                from loguru import logger as _lg

                _lg.info(
                    "perf-turn skills_ready elapsed_s={}",
                    round(_time.perf_counter() - _turn_t0, 2),
                )
            invocations = (
                skill_context.snapshot.invocations if skill_context is not None else ()
            )
            self._emit(TurnStarted(skill_invocations=invocations))
            for invocation in invocations:
                self._emit(SkillLoaded(invocation=invocation))
            if skill_context is not None:
                for warning in skill_context.warnings:
                    self._emit(ErrorEvent(message=warning, warning=True))
                # Progressive-disclosure loads happen during tool execution and
                # join the same per-turn invocation ledger.
                skill_context.on_invocation = lambda invocation: self._emit(
                    SkillLoaded(invocation=invocation)
                )
                skill_context.on_failure = lambda message, skill_id: self._emit(
                    SkillLoadFailed(message=message, skill_id=skill_id)
                )
                skill_context.on_warning = lambda message: self._emit(
                    ErrorEvent(message=message, warning=True)
                )
            terminal = await self._execute_turn(
                text,
                skill_context,
                images=images,
                context_note=user_input.context_note,
            )
        except asyncio.CancelledError:
            terminal = TaskComplete(final_text=None, stop_reason="interrupted")
        finally:
            if skill_token is not None and self._skill_runtime is not None:
                try:
                    self._skill_runtime.end_turn(skill_token)
                except Exception as exc:  # noqa: BLE001 - best-effort teardown
                    logger.warning(
                        "Skill turn cleanup failed ({})",
                        type(exc).__name__,
                    )
            await self._cancel_turn_subagents()
            self._busy = False
            self._current_task = None
            self._active_turn_task = None
            if terminal is not None:
                self._emit(terminal)
            # SessionEnd is NOT fired here: this finally block runs after
            # every turn, and SessionEnd must fire exactly once at session
            # termination (submit(Shutdown)), not per turn. Per-turn
            # notifications are the Stop event's responsibility.

    async def _execute_turn(
        self,
        text: str,
        skill_context: SkillTurnContext | None,
        *,
        images: tuple[str, ...] = (),
        context_note: str | None = None,
    ) -> TaskComplete:
        # External-command hooks (C3): SessionStart (once) + UserPromptSubmit
        # (every prompt). UserPromptSubmit may block the turn outright or inject
        # context; SessionStart injects session context. Injected context rides
        # as system messages ahead of history so the model reads it this turn.
        _et_t0 = __import__("time").perf_counter()
        hook_contexts: list[str] = []
        if self._hooks_engine is not None:
            try:
                blocked = await self._run_prompt_hooks(text, hook_contexts)
            except asyncio.CancelledError:
                return TaskComplete(
                    final_text=None,
                    stop_reason="interrupted",
                )
            if blocked is not None:
                self._sync_environment_context()
                self._history.append(
                    user_message(text, context_note=context_note, images=images)
                )
                return TaskComplete(
                    final_text=blocked,
                    stop_reason="blocked_by_hook",
                )

        if __import__("os").environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from loguru import logger as _lg

            _lg.info(
                "perf-turn exe_after_hooks elapsed_s={}",
                round(__import__("time").perf_counter() - _et_t0, 2),
            )
        self._sync_environment_context()
        self._history.append(
            user_message(text, context_note=context_note, images=images)
        )
        if __import__("os").environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from loguru import logger as _lg

            _lg.info(
                "perf-turn exe_ctx elapsed_s={}",
                round(__import__("time").perf_counter() - _et_t0, 2),
            )

        initial: list[dict[str, Any]] = []
        if self._system_prompt:
            initial.append({"role": "system", "content": self._system_prompt})
        for ctx in hook_contexts:
            initial.append({"role": "system", "content": ctx})
        initial.extend(self._history)

        turn_context_messages: list[dict[str, Any]] = []
        if self._skill_runtime is not None and skill_context is not None:
            turn_context_messages.extend(
                self._skill_runtime.prompt_bundle(
                    skill_context,
                    context_window_tokens=self._context_window_tokens,
                ).messages()
            )
        if self._mcp_runtime is not None:
            mcp_context = self._mcp_runtime.instruction_context()
            if mcp_context:
                turn_context_messages.append({"role": "system", "content": mcp_context})
        if __import__("os").environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from loguru import logger as _lg

            _lg.info(
                "perf-turn exe_messages elapsed_s={}",
                round(__import__("time").perf_counter() - _et_t0, 2),
            )

        pre_tool_hook = post_tool_hook = permission_request_hook = stop_hook = None
        pre_compact_hook = post_compact_hook = None
        if self._hooks_engine is not None:
            if self._hooks_engine.has_event("PreToolUse"):
                pre_tool_hook = self._hooks_engine.run_pre_tool_use
            if self._hooks_engine.has_event("PostToolUse"):
                post_tool_hook = self._hooks_engine.run_post_tool_use
            if self._hooks_engine.has_event("PermissionRequest"):
                permission_request_hook = self._hooks_engine.run_permission_request
            if self._hooks_engine.has_event("PreCompact"):
                pre_compact_hook = self._hooks_engine.run_pre_compact
            if self._hooks_engine.has_event("PostCompact"):
                post_compact_hook = self._hooks_engine.run_post_compact
            if self._agent_context is not None:
                if self._hooks_engine.has_event("SubagentStop"):
                    agent_id, agent_type = self._agent_context
                    stop_hook = partial(
                        self._hooks_engine.run_subagent_stop, agent_id, agent_type
                    )
            elif self._hooks_engine.has_event("Stop"):
                stop_hook = self._hooks_engine.run_stop

        if (
            self._extra_pre_tool_hook is not None
            or self._extra_post_tool_hook is not None
        ):
            from core.extension_api.integrations import (
                compose_post_tool_hooks,
                compose_pre_tool_hooks,
            )

            # External policy pre-hook first, intercept pipeline second;
            # post order is reversed so the pipeline sees the raw response.
            pre_tool_hook = compose_pre_tool_hooks(
                pre_tool_hook, self._extra_pre_tool_hook
            )
            post_tool_hook = compose_post_tool_hooks(
                self._extra_post_tool_hook, post_tool_hook
            )

        if stop_hook is not None or self._closure_callback is not None:
            external_stop_hook = stop_hook

            async def combined_stop_hook(stop_hook_active: bool) -> str | None:
                reasons: list[str] = []
                if external_stop_hook is not None:
                    try:
                        external_outcome = await external_stop_hook(stop_hook_active)
                    except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
                        logger.exception("external stop hook failed")
                    else:
                        reason = _stop_continuation_reason(external_outcome)
                        if reason is not None:
                            reasons.append(reason)
                if self._closure_callback is not None:
                    try:
                        reason = self._closure_callback(stop_hook_active)
                    except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
                        logger.exception("turn closure callback failed")
                    else:
                        if isinstance(reason, str) and reason.strip():
                            reasons.append(reason.strip())
                return "\n\n".join(reasons) or None

            stop_hook = combined_stop_hook

        event_hook = _EventEmittingHook(
            self._emit,
            streaming=self._streaming_transport,
            emit_deltas=self._streaming,
            usage_sink=self._record_usage,
            reasoning_effort=(
                getattr(self.execution_profile, "reasoning_effort", None)
                if self.execution_profile is not None
                else None
            ),
            tools=self._tools,
        )

        def visible_tool_names() -> tuple[str, ...] | None:
            names = tuple(self._tools.tool_names)
            if self._skill_runtime is not None:
                skill_names = self._skill_runtime.visible_tool_names(names)
                if skill_names is not None:
                    names = tuple(skill_names)
            if self._tool_filter is not None:
                value = self._tool_filter(names)
                if value is not None:
                    names = tuple(str(name) for name in value)
            # Perf P0-3: DEEPCODE_TOOL_NAMES restricts the loop to an explicit
            # comma-separated tool subset — a smaller tool schema sent per call
            # cuts prompt tokens on every iteration (and stays cache-friendly).
            import os as _os

            _subset = _os.environ.get("DEEPCODE_TOOL_NAMES", "").strip()
            if _subset:
                wanted = {s.strip() for s in _subset.split(",") if s.strip()}
                names = tuple(n for n in names if n in wanted)
            return names

        # P1-4: default low temperature for the tool loop (reproducible
        # executions); an explicit execution-profile temperature (creative
        # subtasks) wins. 0.0 is a legitimate explicit choice, so compare
        # against None rather than truthiness.
        _profile_temperature = (
            getattr(self.execution_profile, "temperature", None)
            if self.execution_profile is not None
            else None
        )
        if __import__("os").environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from loguru import logger as _lg

            _lg.info(
                "perf-turn exe_hooks elapsed_s={}",
                round(__import__("time").perf_counter() - _et_t0, 2),
            )
        # Concurrent tool execution (runner batches only concurrency_safe
        # tools — read-only, non-exclusive native tools and MCP servers that
        # declare parallel support). Default ON for speed; set
        # DEEPCODE_CONCURRENT_TOOLS=0/false/no/off to force the serial path.
        _conc_env = (
            __import__("os")
            .environ.get("DEEPCODE_CONCURRENT_TOOLS", "1")
            .strip()
            .lower()
        )
        _concurrent_tools = _conc_env not in {"0", "false", "no", "off"}
        spec = AgentRunSpec(
            initial_messages=initial,
            tools=self._tools,
            model=self._model,
            max_iterations=self._max_iterations,
            max_tool_result_chars=self._max_tool_result_chars,
            tool_result_pruner=self._tool_result_pruner,
            token_meter=self._token_meter,
            concurrent_tools=_concurrent_tools,
            temperature=(
                _profile_temperature
                if _profile_temperature is not None
                else _DEFAULT_TOOL_LOOP_TEMPERATURE
            ),
            transient_context_messages=tuple(turn_context_messages),
            workspace=self._workspace,
            context_window_tokens=self._context_window_tokens,
            microcompact=MicrocompactPolicy() if self._microcompact else None,
            auto_compact_enabled=self._auto_compact_enabled,
            auto_compact_window=self._auto_compact_window,
            subagent_auto_compact_window=self._subagent_auto_compact_window,
            cli_auto_compact_window=self._cli_auto_compact_window,
            server_auto_compact_window=self._server_auto_compact_window,
            completion_requirement=self._completion_requirement,
            idle_compaction_settings=self._idle_compaction_settings,
            resumed=self._resume_compaction_pending,
            away=self._away_compaction_pending,
            hook=event_hook,
            permission_checker=self._permission_checker,
            approval_callback=self._approval_callback,
            injection_callback=self._injection_callback,
            context_note_sink=self._context_note_sink,
            history_sink=self._keep_history,
            pre_tool_hook=pre_tool_hook,
            post_tool_hook=post_tool_hook,
            permission_request_hook=permission_request_hook,
            stop_hook=stop_hook,
            pre_compact_hook=pre_compact_hook,
            post_compact_hook=post_compact_hook,
            tool_filter=(
                visible_tool_names
                if (
                    self._skill_runtime is not None
                    or self._tool_filter is not None
                    or bool(
                        __import__("os").environ.get("DEEPCODE_TOOL_NAMES", "").strip()
                    )
                )
                else None
            ),
            compaction_summary_sink=self._compaction_summary_sink,
            # Memory recall and extraction ride on a side model, so they are
            # wired only when the host has one (see core.loop.side_query).
            # Both are None by default, and the runner treats None as "no
            # extra call" rather than as a missing feature.
            memory_selector=self._memory_selector,
            memory_extractor=self._memory_extractor,
            memory_citer=self._memory_citer,
            refresh_tools=(
                self._mcp_runtime.refresh_tools_if_dirty
                if self._mcp_runtime is not None
                else None
            ),
            continuity_annex=True,
            token_allowance=self._token_allowance,
            cost_budget=self._cost_budget,
            compaction_clock=self._compaction_clock,
            model_fallbacks=_model_fallbacks_from_env(),
        )
        # Both entry signals are one-shot: consumed by this turn's spec.
        self._resume_compaction_pending = False
        self._away_compaction_pending = False

        try:
            self._current_task = asyncio.ensure_future(self._runner.run(spec))
            result = await self._current_task
        except asyncio.CancelledError:
            return TaskComplete(final_text=None, stop_reason="interrupted")
        except Exception as exc:  # noqa: BLE001
            # The runner should return errors as data, but a truly unexpected
            # exception must still terminate the turn — otherwise a consumer
            # blocked on the next event (run_stream) would hang forever. Always
            # close the turn with an error + task_complete.
            self._emit(ErrorEvent(message=f"{type(exc).__name__}: {exc}"))
            return TaskComplete(final_text=None, stop_reason="error")
        finally:
            self._current_task = None

        # Persist the turn's messages (minus the system prompt) as history.
        self._history = [m for m in result.messages if m.get("role") != "system"]
        self._last_usage = dict(result.usage)

        if result.final_content:
            self._emit(
                AgentMessage(
                    text=result.final_content,
                    message_id=event_hook.final_message_id(result.final_content),
                    phase=AgentMessagePhase.FINAL_ANSWER,
                )
            )
        if result.error and result.stop_reason in ("error", "empty_final_response"):
            self._emit(ErrorEvent(message=result.error))
        return TaskComplete(
            final_text=result.final_content,
            stop_reason=result.stop_reason,
        )
