"""Two-layer compaction prompts (borrowed from xai-org/grok-build).

Grok Build compacts at two scopes with two different prompt contracts:

* **Conversation compaction** replaces the whole earlier conversation with a
  handoff summary. Its prompt fixes a seven-section structure so no class of
  fact is silently dropped (intent, concepts, tool usage, files/artifacts,
  errors/fixes, problem solving, and every user message), and requires any
  previous compaction summary to be folded in rather than summarized away.
* **Intra-turn (tool-call history) compaction** replaces only the accumulated
  tool calls and results of a turn that is still in progress, so the model
  keeps the same effective knowledge at lower context cost.

The conversation prompt keeps DeepCode's own first-person handoff contract
(see ``compaction.SUMMARY_PREFIX``) — the summary is the same conversation's
own compacted history, not a report from someone else.
"""

from __future__ import annotations

CONVERSATION_SECTIONS: tuple[str, ...] = (
    "Primary Request and Intent",
    "Key Technical Concepts",
    "Tool Usage & Verification",
    "Files, Artifacts & Code Changes",
    "Errors and Fixes",
    "Problem Solving",
    "All User Messages",
)

INTRA_SECTIONS: tuple[str, ...] = (
    "Task and Intent",
    "Key Findings",
    "Files and Code",
    "Errors and Fixes",
    "Actions Taken",
    "Current Progress",
)

_PREVIOUS_SUMMARY_RULE = (
    "CRITICAL: If the history contains a previous compaction summary (marked "
    "with 'ConversationCompaction', 'Earlier messages from the user', or a "
    "similar compaction marker), you MUST incorporate ALL information from "
    "that previous summary into your new summary. Previous summaries hold "
    "essential context that would otherwise be lost."
)


def build_conversation_compaction_prompt() -> str:
    """The seven-section handoff-summary prompt (conversation scope)."""
    sections = "\n".join(
        f"{number}. {title}: ..."
        for number, title in enumerate(CONVERSATION_SECTIONS, 1)
    )
    return (
        "You are performing a CONTEXT CHECKPOINT COMPACTION. Create a handoff "
        "summary for another agent that will resume this task.\n\n"
        "The conversation above is about to be replaced by your summary. "
        "Anything you leave out is gone: the next agent cannot look it up.\n\n"
        f"{_PREVIOUS_SUMMARY_RULE}\n\n"
        "Only include information visible in the conversation history (user "
        "messages, your replies, reasoning, tool calls, and tool outputs).\n\n"
        "Your summary MUST contain these sections, in order:\n"
        f"{sections}\n\n"
        "Capture in particular:\n"
        "- Every file read, written, or edited and every command run, BY NAME, "
        "even when the result seemed unremarkable — an omitted artifact reads "
        "to the next agent as work never done, and it will redo it\n"
        "- Specific details: file paths, line numbers, identifiers, commands, "
        "error messages, and the user's own wording about what to change\n"
        "- Current progress and key decisions made\n"
        "- What remains to be done (clear next steps)\n\n"
        "Be concise and structured, but never drop a concrete name to save "
        "room. Respond with the summary text only; do not call tools."
    )


def build_intra_turn_compaction_prompt() -> str:
    """The prompt for replacing a turn's tool-call history (intra-turn scope)."""
    sections = "\n".join(
        f"{number}. {title}: ..." for number, title in enumerate(INTRA_SECTIONS, 1)
    )
    return (
        "You are summarizing the tool-call history of an AI assistant that is "
        "partway through answering a user's question. The assistant has made "
        "several tool calls and accumulated results that no longer fit in the "
        "context window. Your summary will replace those tool calls and their "
        "results, so the assistant can continue with the same effective "
        "knowledge at lower context cost.\n\n"
        f"{_PREVIOUS_SUMMARY_RULE}\n\n"
        "Capture every data point the assistant needs to continue: file paths, "
        "URLs, identifiers, error messages verbatim, key code snippets, "
        "function signatures, and tool outcomes.\n\n"
        "Your summary MUST contain these sections, in order:\n"
        f"{sections}\n\n"
        "Respond with the summary text only; do not call tools."
    )


CONVERSATION_COMPACTION_PROMPT = build_conversation_compaction_prompt()
INTRA_TURN_COMPACTION_PROMPT = build_intra_turn_compaction_prompt()


__all__ = [
    "CONVERSATION_COMPACTION_PROMPT",
    "CONVERSATION_SECTIONS",
    "INTRA_SECTIONS",
    "INTRA_TURN_COMPACTION_PROMPT",
    "build_conversation_compaction_prompt",
    "build_intra_turn_compaction_prompt",
]
