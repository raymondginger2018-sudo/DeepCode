"""Runtime constants and small helpers used by the agent runner."""

from __future__ import annotations

import json
from typing import Any

from loguru import logger

from core.agent_runtime.helpers import stringify_text_blocks
from core.network.url_canon import url_fingerprint

_MAX_REPEAT_EXTERNAL_LOOKUPS = 2

EMPTY_FINAL_RESPONSE_MESSAGE = (
    "I completed the tool steps but couldn't produce a final answer. "
    "Please try again or narrow the task."
)

FINALIZATION_RETRY_PROMPT = (
    "Please provide your response to the user based on the conversation above."
)

LENGTH_RECOVERY_PROMPT = (
    "Output limit reached. Continue exactly where you left off "
    "— no recap, no apology. Break remaining work into smaller steps if needed."
)

# A tool call cut off by the output limit is not a partial answer: the call
# never ran. Plainly retrying regenerates the same oversized arguments, so the
# recovery prompt must name the failure and ask for chunked tool calls.
LENGTH_RECOVERY_TRUNCATED_TOOL_CALL_PROMPT = (
    "Output limit reached while a tool call was being generated, so the call was "
    "cut off and did not run. Do not repeat that same call. Split the work into "
    "smaller tool calls: for a large file, write one chunk first and append the "
    "remaining chunks with separate calls (for example `cat >> file <<'EOF'`), "
    "keeping every call well under the output limit. Then continue exactly where "
    "you left off — no recap, no apology."
)


# A tool call whose arguments the provider could not decode is not runnable.
# Claude Code tombstones it and asks once for a valid call; the same prompt
# (and the same give-up text) is used here so the model is not left guessing
# why its call vanished.
MALFORMED_TOOL_CALL_RETRY_PROMPT = (
    "Your tool call was malformed and could not be parsed. Please retry."
)

MALFORMED_TOOL_CALL_FAILURE_MESSAGE = (
    "The model's tool call could not be parsed (retry also failed)."
)


def output_limit_exhausted_message(max_tokens: int | None = None) -> str:
    """Said when every guided retry truncated and nothing usable remained.

    Claude Code surfaces the API's own "exceeded the N output token maximum"
    error here; the actionable half is the knob, so name the configured
    budget and the environment override instead of asking the user to
    "try again" with no idea what to change.
    """
    budget = (
        f"{max_tokens:,} tokens"
        if isinstance(max_tokens, int) and max_tokens > 0
        else "the configured limit"
    )
    return (
        f"The response kept hitting the output limit ({budget}) and was cut "
        "off before it finished. Split the task into smaller steps, or raise "
        "the output budget in agents.defaults.max_tokens or via the "
        "DEEPCODE_MAX_OUTPUT_TOKENS environment variable."
    )


def empty_tool_result_message(tool_name: str) -> str:
    return f"({tool_name} completed with no output)"


# A dict of one of these types is already a message content block.
_CONTENT_BLOCK_TYPES = frozenset(
    {"text", "image", "image_url", "input_text", "input_image", "output_text"}
)


def encode_structured_tool_result(content: Any) -> Any:
    """Send a tool's structured value to the model as JSON text.

    A dict that is not itself a content block (the Goal tools return one) is
    data. Every provider wire takes a tool result as text or as a list of
    content blocks; a bare dict used to reach them wrapped as ``[dict]``,
    which none of them documents.
    """
    if isinstance(content, dict) and content.get("type") not in _CONTENT_BLOCK_TYPES:
        return json.dumps(content, ensure_ascii=False, default=str)
    return content


def ensure_nonempty_tool_result(tool_name: str, content: Any) -> Any:
    if content is None:
        return empty_tool_result_message(tool_name)
    if isinstance(content, str) and not content.strip():
        return empty_tool_result_message(tool_name)
    if isinstance(content, list):
        if not content:
            return empty_tool_result_message(tool_name)
        text_payload = stringify_text_blocks(content)
        if text_payload is not None and not text_payload.strip():
            return empty_tool_result_message(tool_name)
    return content


def is_blank_text(content: str | None) -> bool:
    return content is None or not content.strip()


def build_finalization_retry_message() -> dict[str, str]:
    return {"role": "user", "content": FINALIZATION_RETRY_PROMPT}


def build_length_recovery_message(
    *, tool_call_truncated: bool = False
) -> dict[str, str]:
    content = (
        LENGTH_RECOVERY_TRUNCATED_TOOL_CALL_PROMPT
        if tool_call_truncated
        else LENGTH_RECOVERY_PROMPT
    )
    return {"role": "user", "content": content}


def external_lookup_signature(tool_name: str, arguments: dict[str, Any]) -> str | None:
    if tool_name != "web_fetch":
        return None
    url = str(arguments.get("url") or "").strip()
    if not url:
        return None
    # The signature hashes the canonical form, so reordering a query string
    # (or changing only the fragment) is the same lookup, not a new one.
    return f"web_fetch:{url_fingerprint(url)}"


def repeated_external_lookup_error(
    tool_name: str,
    arguments: dict[str, Any],
    seen_counts: dict[str, int],
) -> str | None:
    signature = external_lookup_signature(tool_name, arguments)
    if signature is None:
        return None
    count = seen_counts.get(signature, 0) + 1
    seen_counts[signature] = count
    if count <= _MAX_REPEAT_EXTERNAL_LOOKUPS:
        return None
    logger.warning(
        "Blocking repeated external lookup {} on attempt {}",
        signature[:160],
        count,
    )
    return (
        "Error: repeated external lookup blocked. "
        "Use the result you already have, or try a meaningfully different URL."
    )
