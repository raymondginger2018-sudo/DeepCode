"""Configuration object for one AgentRunner execution."""

from __future__ import annotations

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


from core.agent_runtime.compaction import (
    DEFAULT_COMPACTION_STRATEGY,
    CompactionStrategy,
)
from core.agent_runtime.compaction import (
    SUMMARIZATION_PROMPT as _SUMMARIZATION_PROMPT,  # noqa: F401 - re-exported for callers
)
from core.agent_runtime.compaction_policy import (
    CompactionClock,
)
from core.agent_runtime.evidence_ledger import (
    DEFAULT_NO_PROGRESS_THRESHOLD,
)
from core.agent_runtime.hook import AgentHook
from core.agent_runtime.microcompact import (
    MicrocompactPolicy,
)
from core.agent_runtime.pruner import ToolResultPruner
from core.agent_runtime.repeat_guard import (
    DEFAULT_THRESHOLDS as DEFAULT_REPEAT_THRESHOLDS,
)
from core.agent_runtime.response_quality import (
    MAX_DEGENERATE_CONTINUES,
)
from core.agent_runtime.runner_support import (
    _BatchApprovalGate,  # noqa: F401 - re-exported for callers
    _Refusal,  # noqa: F401 - re-exported for callers
)
from core.agent_runtime.runner_types import (
    _PRECOMPACT_CHECKPOINT_PREFIX,  # noqa: F401 - re-exported for callers
    _PRECOMPACT_CONTEXT_LIMIT,  # noqa: F401 - re-exported for callers
    _PRECOMPACT_TOTAL_LIMIT,  # noqa: F401 - re-exported for callers
    _build_precompact_checkpoint,  # noqa: F401 - re-exported for callers
)
from core.agent_runtime.token_meter import (
    DEFAULT_TOKEN_METER_FACTORY,
    TokenMeter,
)
from core.agent_runtime.tools.registry import ToolRegistry

_DEFAULT_ERROR_MESSAGE = "Sorry, I encountered an error calling the AI model."


@dataclass(slots=True)
class AgentRunSpec:
    """Configuration for a single agent execution."""

    initial_messages: list[dict[str, Any]]
    tools: ToolRegistry
    model: str
    max_iterations: int | None
    max_tool_result_chars: int
    # Ephemeral user-priority context included in every provider request for
    # this run, but never added to persisted history or compaction summaries.
    transient_context_messages: tuple[dict[str, Any], ...] = ()
    temperature: float | None = None
    max_tokens: int | None = None
    reasoning_effort: str | None = None
    hook: AgentHook | None = None
    error_message: str | None = _DEFAULT_ERROR_MESSAGE
    max_iterations_message: str | None = None
    concurrent_tools: bool = False
    # Defer MCP/deferred tool schemas until ``tool_search`` loads them. Names
    # are announced in the request; a discovered tool's full schema joins the
    # tool block on the next turn. Registry-scoped, so one disclosure covers
    # the rest of the conversation.
    defer_tool_schemas: bool = True
    # Optional per-run memory selection (Claude Code's side-query pattern).
    # ``async (query: str) -> str | None`` returns a rendered block of
    # relevant notes, or ``None``. A host that has no cheap selector leaves
    # this unset: the index-only memory preamble still applies, with no
    # extra model call. Failures are logged and degrade to no injection.
    memory_selector: Any | None = None
    # Claude Code's streaming-tool-execution idea, conservatively scoped to
    # read-only tools: a concurrency-safe call whose arguments are complete
    # may start while the model is still streaming. Write tools always wait
    # for the full response, so a speculative dispatch can never create a
    # file, run a shell command, or mutate state the model has second
    # thoughts about. Results are keyed by (name, arguments) and reused by
    # the normal dispatch; unreused prefetches are read-only and harmless.
    streaming_tool_prefetch: bool = True
    # Optional end-of-run memory extraction: an async callable
    # ``(messages) -> Any``. A host wires it to a cheap side query so durable
    # facts from the run land in memory without the model having to remember
    # to call a tool. Unset means no extra call and no behaviour change; an
    # extractor that raises is logged and ignored, because the run's result is
    # already decided by the time it runs.
    memory_extractor: Any | None = None
    # Optional citation recorder: a sync or async callable
    # ``(final_text: str) -> Any``. When memory notes were injected this run,
    # the runner passes the assistant's final reply so the host can bump
    # per-note usage for the notes the model actually cited. Local
    # bookkeeping only; unset means no work and no behaviour change.
    memory_citer: Any | None = None
    # Optional tool-catalog refresh applied once at the start of a Turn, before
    # the first model request. MCP servers can announce ``tools/list_changed``
    # at any time; applying it here keeps a running Turn's tool face stable.
    # A failing refresh is logged and the previous catalog stays in place.
    refresh_tools: Callable[[], Awaitable[Any]] | None = None
    # Render a bounded continuity annex into a compacted history: the goal,
    # files the Turn touched, and plan steps still in progress. Off by default
    # so existing compaction tests keep their exact message shape.
    continuity_annex: bool = False
    fail_on_tool_error: bool = False
    # Advisory repeat-call reminders (see core.agent_runtime.repeat_guard):
    # run lengths of identical consecutive tool calls that earn an escalating
    # reminder instead of a hard stop. ``None`` disables the guard.
    repeat_call_thresholds: tuple[int, ...] | None = DEFAULT_REPEAT_THRESHOLDS
    # Advisory no-progress reminders (see core.agent_runtime.evidence_ledger):
    # how often one call may hand back the SAME result — consecutive or
    # interleaved — before a reminder is injected. Complements
    # ``repeat_call_thresholds``, which only sees consecutive identical calls
    # and is therefore structurally blind to an A, B, A, B, ... stall. A call
    # the tracker already flagged is left to the tracker, so one iteration
    # injects at most one reminder per call. ``None`` disables the ledger.
    evidence_ledger_threshold: int | None = DEFAULT_NO_PROGRESS_THRESHOLD
    # Hard stop on top of the ledger's reminders: after a warning, end the run
    # (stop reason ``no_progress``) when its calls keep bringing nothing new.
    # Needs the ledger; False keeps the reminders only.
    no_progress_stop: bool = True
    # Tokens this run may still spend, asked before every model request:
    # ``() -> int | None``. Goal Turns use it so a budget holds inside a Turn,
    # not only between Turns. None means no limit; a failing callback is
    # logged and treated as no limit.
    token_allowance: Any | None = None
    # Hard USD spend fuse (core.agent_runtime.cost_budget.CostBudget), shared
    # across the session's runs. Checked after every provider response; once
    # ``exceeded`` the run ends with stop_reason="budget_usd" and no further
    # model request is made.
    cost_budget: Any | None = None
    # R4 (core.context_guidance.plan_budget): optional wall-clock budget for
    # this run. The final slice (up to TRIAGE_RESERVE_SECONDS, or half the
    # remaining time) is kept for the wrap-up answer; once the exploration
    # deadline passes the run stops with stop_reason="time_budget".
    time_budget_s: float | None = None
    # The ENFORCED companion to the advisory layers above (arXiv:2610.06191:
    # prompts change WHEN a model stops, enforcement changes WHAT it does).
    # One run-wide streak of results that added no new evidence — errors,
    # empty output, or repeats of results already seen from the same tool —
    # across ALL tools trips an integration step: one directive tells the
    # model to answer now, and a model that keeps requesting tools anyway
    # gets those calls denied and the run ended. This is a harness-side
    # proxy for the paper's agent-stated "useless" judgments, not those
    # judgments themselves (see UselessStreakTracker for the predicate and
    # its known false-positive modes).
    #
    # Opt-in (default ``None``): ``no_progress_stop`` above already ends a run
    # whose calls keep bringing nothing new, and that is the upstream contract
    # (stop reason ``no_progress``). Shipping both layers armed by default
    # would make this one preempt it, so a caller that wants the stricter
    # integration-step behaviour asks for it explicitly.
    useless_streak_threshold: int | None = None
    # Model-visible means logged (the dsh session-log rule): mid-turn messages
    # the runner itself adds to the PERSISTED model history — injected
    # sub-agent results, Goal updates, repeat-call reminders, length-recovery
    # prompts, stop-hook continuations — reach the model but are invisible to
    # the host's canonical persistence, so a resumed Session would silently
    # rebuild a DIFFERENT history than the model actually saw. Per-request
    # transients (context messages, the finalization-retry prompt, the
    # compaction instruction) are exempt: they never enter persisted history,
    # so resident and canonical state already agree without a note.
    # This optional callable ``(content: str, source: str) -> None`` lets the
    # host record each one as it happens; a user Steer is reported too, with
    # source "steer" and its ``message_id`` keyword. A sink failure is logged
    # and swallowed: persistence trouble must not abort the run it documents.
    context_note_sink: Any | None = None
    # The model history itself, as it grows: ``(messages) -> None`` is called
    # with the run's current history before every model request, before a
    # tool runs and after its result, before each noted message joins, and
    # when the run ends however it ends. A host can keep the history (or its
    # record) in step with what the model saw, partial work included. Failures
    # are logged and swallowed, like the note sink's.
    history_sink: Any | None = None
    workspace: Path | None = None
    session_key: str | None = None
    context_window_tokens: int | None = None
    context_block_limit: int | None = None
    provider_retry_mode: str = "standard"
    progress_callback: Any | None = None
    retry_wait_callback: Any | None = None
    checkpoint_callback: Any | None = None
    injection_callback: Any | None = None
    llm_timeout_s: float | None = None
    should_stop_callback: Any | None = None
    # Optional dynamic restriction applied after the registry and before model
    # exposure/execution. It may narrow the existing registry but can never add
    # a tool or bypass the normal permission checker.
    tool_filter: Any | None = None
    # Permission seam (P1 security base). A callable
    # ``(tool_name, arguments) -> (decision, reason)`` where ``decision`` is
    # one of "allow"/"ask"/"deny" (str or enum with a ``.value``). Called
    # before each tool executes. "deny" and unresolved "ask" turn into an
    # errors-as-data tool result fed back to the model — never a crash.
    # ``ask`` is resolved by ``approval_callback`` if provided, else denied.
    permission_checker: Any | None = None
    approval_callback: Any | None = None
    # External-command hook seams (C3). Optional async callables invoked around
    # each tool call, mirroring ``permission_checker``:
    #   ``pre_tool_hook(tool_name, arguments)`` -> outcome with ``.block`` /
    #     ``.block_reason`` / ``.additional_contexts`` / ``.updated_input``.
    #   ``post_tool_hook(tool_name, arguments, result)`` -> outcome with
    #     ``.block`` / ``.block_reason`` / ``.additional_contexts``.
    # A blocking PreToolUse becomes an errors-as-data result (the tool never
    # runs); ``updated_input`` rewrites the call; contexts are appended to the
    # result the model reads. Absent (None) means no hooks — zero cost.
    pre_tool_hook: Any | None = None
    post_tool_hook: Any | None = None
    # PermissionRequest hook (C3.1): fires in the approval path when a tool
    # needs confirmation ("ask"), before the human approver. A hook verdict
    # (``.decision`` "allow"/"deny" + ``.message``) short-circuits the prompt;
    # no verdict falls through to ``approval_callback``.
    permission_request_hook: Any | None = None
    # Compaction hooks (C4a). ``pre_compact_hook(trigger)`` fires before a
    # summarization pass — a ``.block`` outcome skips compaction this turn;
    # ``post_compact_hook(trigger)`` fires after. Both optional; ``trigger`` is
    # "auto" (only automatic compaction exists so far).
    pre_compact_hook: Any | None = None
    post_compact_hook: Any | None = None
    # Model-free pruning pass (dsh's tool-result pruner). Under context
    # pressure, oversized tool results are middle-pruned in the PERSISTED
    # history before any summarization round-trip is considered; when the
    # free pass alone clears pressure, no model call happens. ``None``
    # disables pruning.
    tool_result_pruner: ToolResultPruner | None = field(
        default_factory=ToolResultPruner
    )
    compaction_strategy: CompactionStrategy = DEFAULT_COMPACTION_STRATEGY
    # Stop retrying compaction after this many consecutive summarization
    # failures in one session. Claude Code measured 1,279 sessions with 50+
    # such failures (up to 3,272) and ~250K wasted API calls/day; three is
    # enough to distinguish a transient provider error from an irrecoverable
    # context. ``0`` disables the breaker.
    compaction_failure_limit: int = 3
    # Optional model-free microcompact pass (ZCode's applyMicrocompactPolicy).
    # When armed, old tool results (all but the most recent N) are replaced by
    # a placeholder on token pressure OR an idle timeout, before the summarizer
    # is ever considered — the cheap first rung the ladder was missing. The
    # policy carries the recency window, both triggers, and the min-savings
    # floor. ``None`` — the default — disables it (existing runs unchanged).
    microcompact: MicrocompactPolicy | None = None
    # 2.1.353-calibrated auto-compaction knobs. ``auto_compact_window`` is an
    # explicit integer (>= 100000) or "auto"; ``None`` resolves the model
    # default (1M models compact at 400K) for windows >= 100K tokens, while
    # smaller test/embedded windows stay on the legacy 0.85 trigger.
    # ``idle_compaction_settings`` (IdleCompactionSettings) arms the idle
    # compaction state machine; None keeps it dormant.
    auto_compact_enabled: bool = True
    auto_compact_window: int | str | None = None
    # Higher-priority window sources (2.1.353): CLI --autocompact, a subagent
    # definition's autoCompactWindow frontmatter, and a server-managed window.
    cli_auto_compact_window: int | str | None = None
    subagent_auto_compact_window: int | str | None = None
    server_auto_compact_window: int | str | None = None
    idle_compaction_settings: Any | None = None
    # 2.1.353 idle-compaction entry signals: ``resumed`` marks the first turn
    # after session history was loaded, ``away`` marks a host-signalled return
    # from absence. Both are one-shot hints consumed by the idle controller.
    resumed: bool = False
    away: bool = False
    # Optional boundary clock (SoL-Pi Online Context Compact). ``None`` — the
    # default — keeps the pressure gauge as the only trigger, exactly as
    # before. When set, a closed subtask boundary may permit a compaction
    # *below* the pressure trigger, but only if the reclaim repays the
    # summarization round trip and the prefix-cache invalidation it causes.
    # See ``core.agent_runtime.compaction_policy`` for the rules.
    compaction_clock: CompactionClock | None = None
    # Turns the current subtask is expected to run for; feeds the clock's
    # repayment arithmetic only. Ignored when ``compaction_clock`` is unset.
    compaction_horizon_turns: int = 3
    # Per-run: the anchored meter carries this conversation's last
    # reported prompt size, which must not leak into another Session.
    token_meter: TokenMeter = field(default_factory=DEFAULT_TOKEN_METER_FACTORY)
    # Stop hook (C3.1): fires when the turn would end cleanly. If it asks to
    # continue (``.block`` with ``.block_reason``), the reason is injected as a
    # follow-up prompt and the loop keeps going. ``stop_hook_active`` is passed
    # so a well-behaved hook stops blocking after its first continuation.
    # Stop hook (C3.1): may block ending the turn and ask for continuation.
    stop_hook: Any | None = None
    # Grok Build ``completionRequirement``: a CompletionRequirement whose tool
    # must be called before the turn may end. The runner injects its reminder
    # and loops again, bounded by ``recovery.max_retries`` with backoff.
    completion_requirement: Any | None = None
    # A Stop hook that keeps blocking would extend the Turn forever: each
    # block injects a follow-up and the loop runs another model call. The
    # ``stop_hook_active`` flag is advisory — a hook that ignores it traps
    # the Turn — so after this many consecutive blocks the Turn ends anyway.
    # ``0`` disables the cap; the shipped CLI's value is 8.
    stop_hook_block_cap: int = 8
    # P1-5 (GenAI lesson 15): compaction-as-memory. Called with the handoff
    # summary + anchor metadata (session key, phase, timestamp, replaced
    # message count) after a compaction successfully shrinks the history, so
    # the host can deposit the summary into the memory vault — compressed
    # sessions stay retrievable instead of vanishing. Must never raise; a
    # failing sink is logged and swallowed.
    compaction_summary_sink: Any | None = None
    # Opt-in fog observation (M15 companion): when set, each successful
    # compaction appends one count snapshot of the history it replaced to
    # this JSONL path. None (the default) records nothing: zero I/O.
    fog_ledger_path: str | Path | None = None
    # CodeMender P0-4: refusal attribution + degenerate-output guards.
    # Refusal fallback chain: when the model replies with a policy refusal
    # ([pictor]/[csi]/CSI phrases/conversational refusal), the runner records
    # the refusal and retries on the next fallback model, keeping the session
    # history intact. Empty tuple keeps the existing behaviour.
    model_fallbacks: tuple[str, ...] = ()
    # How many refusal-triggered model switches a single run may perform.
    # 0 disables the switch (the refusal is returned as the final answer).
    max_refusal_fallbacks: int = 1
    # CodeMender's bounded in-session "Continue." for degenerate model output
    # (special tokens only / repeated n-gram or line loop / identical
    # tool-call batch loop). 0 disables the retries.
    max_degenerate_continues: int = MAX_DEGENERATE_CONTINUES
    # Consecutive identical tool-call batches treated as a degenerate loop.
    # 0 disables the check; repeat_guard owns advisory repeats by default.
    repeated_tool_batch_threshold: int = 0
    # Derived state, not configuration: the last ``(registry schema list,
    # allowed names)`` pair and the filtered list built from it. A request
    # pipeline asks for the tool block several times per model call; reusing
    # the same object keeps the serialized definitions byte-identical between
    # those calls (KV-prefix stability) and skips a rebuild per ask. The memo
    # holds the registry's list strongly, so identity comparison stays valid
    # even after the registry invalidates and rebuilds its cache.
    _tool_definitions_memo: tuple[Any, ...] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def allowed_tool_names(self) -> frozenset[str] | None:
        if self.tool_filter is None:
            return None
        value = self.tool_filter()
        if value is None:
            return None
        allowed = frozenset(str(name) for name in value)
        # A narrowed allowlist (Skill, preset, sub-agent, --tools) that names a
        # deferred tool must still be able to disclose its schema: tool_search
        # is the only path to that schema, and the runner refuses to execute a
        # deferred tool before it is disclosed.
        if "tool_search" in self.tools.tool_names and "tool_search" not in allowed:
            if allowed & self.tools.deferred_tool_names():
                allowed |= {"tool_search"}
        return allowed

    def deferred_tool_notice(self) -> str | None:
        """Name-only announcement for schemas the request is not carrying."""
        if not self.defer_tool_schemas:
            return None
        names = self.tools.undiscovered_deferred_names()
        if not names:
            return None
        allowed = self.allowed_tool_names()
        if allowed is not None:
            names = [name for name in names if name in allowed]
            if not names:
                return None
        shown = ", ".join(names[:60])
        more = "" if len(names) <= 60 else f" (+{len(names) - 60} more)"
        return (
            "Deferred tools (name only — their parameter schemas are not in "
            "this request): "
            f"{shown}{more}. Call the `tool_search` tool with "
            "`select:<name>` to load a schema before calling it."
        )

    def tool_definitions(self) -> list[dict[str, Any]]:
        definitions = (
            self.tools.visible_definitions()
            if self.defer_tool_schemas
            else self.tools.get_definitions()
        )
        allowed = self.allowed_tool_names()
        discovery_version = (
            self.tools.discovery_version if self.defer_tool_schemas else 0
        )
        memo = self._tool_definitions_memo
        if (
            memo is not None
            and memo[0] is definitions
            and memo[1] == allowed
            and memo[2] == discovery_version
        ):
            return memo[3]
        filtered = (
            definitions
            if allowed is None
            else [
                schema
                for schema in definitions
                if ToolRegistry._schema_name(schema) in allowed
            ]
        )
        self._tool_definitions_memo = (
            definitions,
            allowed,
            discovery_version,
            filtered,
        )
        return filtered
