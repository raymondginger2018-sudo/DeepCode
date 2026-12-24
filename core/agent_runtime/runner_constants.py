"""Shared runner budget/reminder constants."""

from __future__ import annotations


_DEGENERATE_TOOL_LOOP_RESULT = (
    "[skipped] identical tool-call batch not re-executed (degenerate loop guard)."
)


_DEFAULT_INTEGRATION_STEP_MESSAGE = (
    "I stopped at the harness integration step: {count} consecutive tool "
    "results added no new evidence and tool calls were disabled, but I kept "
    "requesting tools instead of answering, so the run ended here. Those "
    "{tool_calls} earlier tool calls already ran and their effects are still "
    "in place — so check the current state before assuming the work is "
    "unfinished. To continue, ask me to carry on from here."
)


_MAX_EMPTY_RETRIES = 2


_MAX_PSEUDO_TOOL_NUDGES = 1


_NAMELESS_CALL_NOTE = (
    "Your previous reply contained a tool call with no function name, so it "
    "was not run. If you meant to call a tool, call it again by its name."
)


_PSEUDO_TOOL_CALL_NOTE = (
    "Your previous reply ended the run without doing the work: the text looks "
    "like a tool call written as prose (for example 'call:api:read_file{...}' "
    "or a <tool_call> block), which does nothing. Tool calls must go through "
    "the function-calling interface. Continue the task with real tool calls."
)


_MAX_LENGTH_RECOVERIES = 3

