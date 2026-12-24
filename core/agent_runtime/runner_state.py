"""Typed execution state captured between AgentRunner._run phases.

The runner loop keeps its long-lived locals in a ``RunState`` instead of a
``SimpleNamespace`` so the phase boundary has a concrete, inspectable schema.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields as dataclass_fields
from typing import Any


@dataclass(slots=True)
class RunState:
    _: Any = None
    _all_chars: Any = None
    _event: Any = None
    _idle_key: Any = None
    _initial_policy: Any = None
    _json: Any = None
    _now: Any = None
    _overflow_policy: Any = None
    _overflow_state: Any = None
    _req_t0: Any = None
    _result: Any = None
    _run_start: Any = None
    _sys_chars: Any = None
    _tool_chars: Any = None
    _tools: Any = None
    active_model: Any = None
    assistant_message: Any = None
    call_arguments: Any = None
    candidate: Any = None
    candidate_code: Any = None
    check_stop: Any = None
    cited: Any = None
    clean: Any = None
    clean_text: Any = None
    closing_reminder: Any = None
    command_text: Any = None
    completed_tool_results: Any = None
    completion_attempts: Any = None
    context: Any = None
    continuation: Any = None
    current_iteration: Any = None
    degenerate_reason: Any = None
    degenerate_tracker: Any = None
    delay: Any = None
    directive: Any = None
    drained: Any = None
    e: Any = None
    empty_content_retries: Any = None
    error: Any = None
    event: Any = None
    events: Any = None
    evidence_ledger: Any = None
    external_lookup_counts: Any = None
    failed_plan_ids: Any = None
    failure_class: Any = None
    failure_route: Any = None
    fallback_candidates: Any = None
    fallback_model: Any = None
    fatal_error: Any = None
    final_content: Any = None
    flagged: Any = None
    had_injections: Any = None
    hook: Any = None
    idle_seconds: Any = None
    initial_drained: Any = None
    integration_denial_rounds: Any = None
    integration_directive: Any = None
    integration_enforced: Any = None
    integration_trip_streak: Any = None
    iteration: Any = None
    last_model_response_at: Any = None
    length_exhausted: Any = None
    length_recovery_count: Any = None
    m: Any = None
    malformed_calls: Any = None
    malformed_tool_call_count: Any = None
    memory_context: Any = None
    memory_context_loaded: Any = None
    messages: Any = None
    messages_for_model: Any = None
    missing_toolchain: Any = None
    missing_toolchain_reminder: Any = None
    named: Any = None
    nameless_dropped: Any = None
    nameless_retries: Any = None
    new_events: Any = None
    note_source: Any = None
    overflow_recoveries: Any = None
    plan_reminder: Any = None
    plan_tool: Any = None
    plan_tracker: Any = None
    prefetch: Any = None
    prestarted: Any = None
    pruned: Any = None
    pseudo_tool_nudges: Any = None
    query: Any = None
    raw_command: Any = None
    raw_exit_code: Any = None
    raw_metadata: Any = None
    raw_result: Any = None
    raw_usage: Any = None
    record_compaction_response: Any = None
    record_response: Any = None
    refusal: Any = None
    refusal_tracker: Any = None
    reminder: Any = None
    reminders: Any = None
    repeat_boundary: Any = None
    repeat_tracker: Any = None
    repeated_batch: Any = None
    repeated_tool_tracker: Any = None
    requirement: Any = None
    response: Any = None
    response_ordinal: Any = None
    result: Any = None
    result_message: Any = None
    results: Any = None
    resumed: Any = None
    retry_usage: Any = None
    run_steps_reminder: Any = None
    run_steps_tracker: Any = None
    sampling_limit: Any = None
    should_continue: Any = None
    skip_stop_check_once: Any = None
    sleep_poll_reminder: Any = None
    sleep_poll_tracker: Any = None
    spec: Any = None
    stall: Any = None
    step_results: Any = None
    stop_hook_active: Any = None
    stop_hook_blocks: Any = None
    stop_reason: Any = None
    stop_requested: Any = None
    t: Any = None
    take_new_input: Any = None
    tc: Any = None
    template: Any = None
    time_plan: Any = None
    tool: Any = None
    tool_call: Any = None
    tool_events: Any = None
    tool_message: Any = None
    tools_used: Any = None
    truncated_tool_calls: Any = None
    turn_media: Any = None
    usage: Any = None
    useless_streak: Any = None
    warning: Any = None

    @classmethod
    def capture(cls, scope: Mapping[str, Any]) -> "RunState":
        allowed = {f.name for f in dataclass_fields(cls)}
        return cls(**{k: v for k, v in scope.items() if k in allowed})
