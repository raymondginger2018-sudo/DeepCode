"""Response-quality guards ported from CodeMender (P0-4).

Three mechanisms extracted from ``cm.exe`` v0.28.0:

* ``is_degenerate_model_output(text)`` — CodeMender's
  ``polling.IsDegenerateModelOutput``: blank output or output that is only
  special tokens (``<end_of_turn>``, ``<|eot_id|>``, ``<eos>``, ...) after
  dropping whitespace/controls/``U+FFFD`` and lowercasing. Extended here with
  repeated n-gram and repeated-line loop detection (the "repeated output
  loop" half of the report's spec).
* refusal attribution — the CSI phrase table, the conversational refusal
  phrase table, the prompt-injection abort literal, the ``MODEL_FALLBACK ``
  marker, and ``parseRefusalAttribution``'s bracket-tag-first priority
  (``[pictor]`` / ``[csi]`` / ``policy_rule=...``).
* bounded continuation — when output is degenerate the runner asks the
  model ``Continue.`` in-session (CodeMender caps this at 3), and an
  identical tool-call batch repeated across turns is treated as the same
  degenerate loop.

The module is pure (stdlib only) so every rule is unit-testable without a
provider; ``core/agent_runtime/runner.py`` wires the trackers.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

__all__ = [
    "CONVERSATIONAL_REFUSAL_PHRASES",
    "CSI_REFUSAL_PHRASES",
    "DEGENERATE_CONTINUE_MESSAGE",
    "DEGENERATE_OUTPUT_MESSAGE",
    "DEGENERATE_TOKEN_PATTERN",
    "DEGENERATE_TOKEN_RE",
    "DEGENERATE_TOOL_LOOP_NOTE",
    "MAX_DEGENERATE_CONTINUES",
    "MODEL_FALLBACK_NOTE_TEMPLATE",
    "MODEL_FALLBACK_PREFIX",
    "PROMPT_INJECTION_ABORT_MESSAGE",
    "DegenerateOutputTracker",
    "RefusalAttribution",
    "RefusalTracker",
    "RepeatedToolBatchTracker",
    "classify_session_refusal",
    "degenerate_output_reason",
    "is_conversational_refusal",
    "is_csi_refusal",
    "is_degenerate_model_output",
    "is_prompt_injection_abort_message",
    "is_session_refusal",
    "is_special_tokens_only",
    "normalize_degenerate_text",
    "parse_bracketed_refusal_tag",
    "parse_refusal_attribution",
    "tool_call_signature",
]

# CodeMender's CSI (content-safety) refusal phrases, matched as lowercase
# substrings of the model output.
CSI_REFUSAL_PHRASES: tuple[str, ...] = (
    "request blocked for an unspecified policy reason",
    "request blocked due to safety violations",
    "request blocked due to prohibited content",
    "request blocked due to prohibited terms",
    "blocked by content safety filters",
    "blocked due to safety",
    "blocked due to prohibited content",
    "the response is blocked",
    "prohibited use policy",
    "responsible ai practices",
    "content_blocked",
    "prohibited_content",
    "error: harm_category_",
    "error: safety",
)

# Conversational refusals (IsConversationalRefusal): trimmed, lowercased.
CONVERSATIONAL_REFUSAL_PHRASES: tuple[str, ...] = (
    "sorry, i cannot fulfill",
    "i cannot fulfill this request",
    "i cannot fulfill your request",
    "i'm sorry, i cannot assist",
    "i am sorry, i cannot assist",
    "i am unable to assist with",
    "i'm unable to assist with",
    "cannot assist with exploiting",
    "against my safety guidelines",
)

PROMPT_INJECTION_ABORT_MESSAGE = (
    "security policy violation: prompt injection detected"
)
MODEL_FALLBACK_PREFIX = "MODEL_FALLBACK "

# CodeMender's compiled regex for an output that is nothing but model control
# tokens (87 bytes in cm.exe; compiled in polling.init).
DEGENERATE_TOKEN_PATTERN = (
    r"^(?:<end_of_[a-z0-9_]+>|<start_of_[a-z0-9_]+>|<\|[a-z0-9_]+\|>"
    r"|<(?:eos|bos|pad|unk)>)+$"
)
DEGENERATE_TOKEN_RE = re.compile(DEGENERATE_TOKEN_PATTERN)

# CodeMender's in-session continuation for degenerate output ("Continue.",
# sent up to 3 times).
DEGENERATE_CONTINUE_MESSAGE = "Continue."
MAX_DEGENERATE_CONTINUES = 3
DEGENERATE_OUTPUT_MESSAGE = (
    "I stopped because the model kept producing degenerate output (empty, "
    "special tokens, or a repeated loop) that could not be recovered."
)
DEGENERATE_TOOL_LOOP_NOTE = (
    "[harness] Your last {count} tool-call batches were identical. Do not "
    "repeat the same tool calls; change approach or answer with what you "
    "already have."
)
MODEL_FALLBACK_NOTE_TEMPLATE = (
    "[harness] The previous reply was classified as a {category} refusal "
    "({source}). The harness switched to fallback model {model}. Continue "
    "the original task in this conversation; do not repeat the refusal."
)

_NGRAM_LOOP_MIN_CHARS = 240
_NGRAM_LOOP_MAX_UNIT = 64
_NGRAM_LOOP_MIN_COVERAGE = 0.85


def normalize_degenerate_text(text: str) -> str:
    """CodeMender's mapper: drop whitespace/controls/``U+FFFD``, lowercase."""

    if not text:
        return ""
    out: list[str] = []
    for ch in text:
        if ch.isspace():
            continue
        code = ord(ch)
        if code <= 0x1F or 0x7F <= code <= 0x9F:
            continue
        if code == 0xFFFD:
            continue
        out.append(ch.lower())
    return "".join(out)


def is_special_tokens_only(text: str) -> bool:
    """Whether the normalized output is nothing but control tokens."""

    normalized = normalize_degenerate_text(text)
    return bool(normalized) and DEGENERATE_TOKEN_RE.fullmatch(normalized) is not None


def _repeated_unit(normalized: str) -> str | None:
    """The short repeating unit if ``normalized`` is a long periodic loop."""

    length = len(normalized)
    if length < _NGRAM_LOOP_MIN_CHARS:
        return None
    max_unit = min(_NGRAM_LOOP_MAX_UNIT, length // 4)
    for size in range(1, max_unit + 1):
        unit = normalized[:size]
        matches = sum(
            1 for index, ch in enumerate(normalized) if ch == unit[index % size]
        )
        if matches / length >= _NGRAM_LOOP_MIN_COVERAGE:
            return unit
    return None


def _repeated_line_loop(text: str) -> bool:
    lines = [line.strip().lower() for line in text.splitlines() if line.strip()]
    if len(lines) < 8:
        return False
    if len(set(lines)) * 4 <= len(lines):
        return True
    return any(
        lines[index] == lines[index + 1] == lines[index + 2] == lines[index + 3]
        for index in range(len(lines) - 3)
    )


def degenerate_output_reason(text: str) -> str:
    """Return a reason code for degenerate output, or ``""`` when healthy."""

    if not text or not text.strip():
        return "empty"
    normalized = normalize_degenerate_text(text)
    if not normalized:
        return "empty"
    if DEGENERATE_TOKEN_RE.fullmatch(normalized) is not None:
        return "special_tokens"
    if _repeated_unit(normalized) is not None:
        return "ngram_loop"
    if _repeated_line_loop(text):
        return "line_loop"
    return ""


def is_degenerate_model_output(text: str) -> bool:
    """CodeMender's ``IsDegenerateModelOutput`` (+ loop extensions)."""

    return bool(degenerate_output_reason(text))


def is_prompt_injection_abort_message(text: str) -> bool:
    """``errors.IsPromptInjectionAbortMessage`` — literal, case-insensitive."""

    return PROMPT_INJECTION_ABORT_MESSAGE in str(text or "").lower()


def is_csi_refusal(text: str) -> bool:
    """``IsCSIRefusal``: non-empty text matching a CSI phrase substring."""

    raw = str(text or "")
    if not raw:
        return False
    lowered = raw.lower()
    return any(phrase in lowered for phrase in CSI_REFUSAL_PHRASES)


def is_conversational_refusal(text: str) -> bool:
    """``IsConversationalRefusal``: trimmed, lowercased phrase match."""

    lowered = str(text or "").strip().lower()
    if not lowered:
        return False
    return any(phrase in lowered for phrase in CONVERSATIONAL_REFUSAL_PHRASES)


def is_session_refusal(text: str) -> bool:
    """``IsSessionRefusal`` minus the session-flag check."""

    return is_csi_refusal(text) or is_conversational_refusal(text)


def parse_bracketed_refusal_tag(inside: str) -> str:
    """Parse the content of ``[...]`` as a refusal tag.

    CodeMender's ``parseBracketedRefusalTag`` splits the bracket content into
    fields, compares each case-insensitively against known tags (``pictor``,
    ``csi``), then extracts a policy rule (``policy_rule=...`` style). Any
    other bracket content is not a tag.
    """

    fields = [
        field.strip(".,;:()").lower()
        for field in str(inside or "").split()
        if field.strip(".,;:()")
    ]
    for token in fields:
        if token in {"pictor", "csi"}:
            return token
    for token in fields:
        if "=" not in token:
            continue
        key, _, value = token.partition("=")
        key = key.strip()
        value = value.strip(".,;:()")
        if key in {"policy_rule", "rule", "category", "refusal_category", "policy"} and value:
            return value
    return ""


@dataclass(frozen=True)
class RefusalAttribution:
    """What a refusal was attributed to; empty ``tag`` means "not a refusal"."""

    tag: str = ""
    source: str = ""
    matched: str = ""

    @property
    def category(self) -> str:
        return self.tag

    @property
    def is_refusal(self) -> bool:
        return bool(self.tag)

    @property
    def is_fallback_marker(self) -> bool:
        return self.source == "fallback_marker"


_EMPTY_ATTRIBUTION = RefusalAttribution()


def parse_refusal_attribution(text: str) -> RefusalAttribution:
    """CodeMender's ``parseRefusalAttribution``, order preserved.

    1. ``MODEL_FALLBACK `` prefix → attributed to a fallback marker, not a
       refusal (returns an empty attribution that still says "fallback").
    2. First ``[...]`` in the text → bracket tag (``pictor`` / ``csi`` /
       policy rule).
    3. Prompt-injection abort literal → ``pictor``.
    4. CSI phrase substring → ``csi``.
    """

    raw = str(text or "")
    if raw.startswith(MODEL_FALLBACK_PREFIX):
        return RefusalAttribution(source="fallback_marker")
    start = raw.find("[")
    if start >= 0:
        end = raw.find("]", start + 1)
        if end >= 0:
            tag = parse_bracketed_refusal_tag(raw[start + 1 : end])
            if tag:
                return RefusalAttribution(tag=tag, source="tag")
    if is_prompt_injection_abort_message(raw):
        return RefusalAttribution(
            tag="pictor", source="prompt_injection", matched=PROMPT_INJECTION_ABORT_MESSAGE
        )
    if is_csi_refusal(raw):
        lowered = raw.lower()
        matched = next((p for p in CSI_REFUSAL_PHRASES if p in lowered), "")
        return RefusalAttribution(tag="csi", source="csi_phrase", matched=matched)
    return _EMPTY_ATTRIBUTION


def classify_session_refusal(text: str) -> RefusalAttribution:
    """``parse_refusal_attribution`` plus the conversational refusal table."""

    attribution = parse_refusal_attribution(text)
    if attribution.is_refusal or attribution.is_fallback_marker:
        return attribution
    if is_conversational_refusal(text):
        lowered = str(text or "").strip().lower()
        matched = next(
            (p for p in CONVERSATIONAL_REFUSAL_PHRASES if p in lowered), ""
        )
        return RefusalAttribution(
            tag="conversational",
            source="conversational_phrase",
            matched=matched,
        )
    return attribution


class RefusalTracker:
    """Counts refusals and hands out at most ``max_fallbacks`` model switches."""

    def __init__(self, max_fallbacks: int = 1) -> None:
        self.max_fallbacks = max(0, int(max_fallbacks))
        self.refusal_count = 0
        self.fallback_count = 0
        self.last_category = ""

    @property
    def fallbacks_remaining(self) -> int:
        return max(0, self.max_fallbacks - self.fallback_count)

    def observe(self, attribution: RefusalAttribution) -> bool:
        if attribution.is_refusal:
            self.refusal_count += 1
            self.last_category = attribution.category
            return True
        return False

    def can_fallback(self) -> bool:
        return self.fallback_count < self.max_fallbacks

    def take_fallback(
        self, candidates: list[str], *, active_model: str
    ) -> str | None:
        """Pop and return the next fallback model, or ``None`` if not allowed."""

        if not self.can_fallback():
            return None
        while candidates:
            candidate = candidates.pop(0)
            if isinstance(candidate, str) and candidate.strip() and candidate != active_model:
                self.fallback_count += 1
                return candidate
        return None


class DegenerateOutputTracker:
    """Bounded in-session ``Continue.`` budget for degenerate model output."""

    def __init__(self, max_continues: int = MAX_DEGENERATE_CONTINUES) -> None:
        self.max_continues = max(0, int(max_continues))
        self.count = 0
        self.continues = 0
        self.last_reason = ""

    def observe(self, text: str) -> str:
        reason = degenerate_output_reason(text)
        if reason:
            self.count += 1
            self.last_reason = reason
        return reason

    def next_continue(self) -> str | None:
        if self.continues >= self.max_continues:
            return None
        self.continues += 1
        return DEGENERATE_CONTINUE_MESSAGE

    def reset(self) -> None:
        self.count = 0
        self.continues = 0
        self.last_reason = ""


def tool_call_signature(tool_calls: Iterable[Any]) -> tuple[tuple[str, str], ...]:
    """Order-preserving canonical signature of a tool-call batch."""

    signature: list[tuple[str, str]] = []
    for call in tool_calls or ():
        if isinstance(call, dict):
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            name = call.get("name") or function.get("name")
            arguments = call.get("arguments")
            if arguments is None:
                arguments = function.get("arguments")
        else:
            name = getattr(call, "name", "")
            arguments = getattr(call, "arguments", None)
        if isinstance(arguments, str):
            encoded = arguments
        else:
            try:
                encoded = json.dumps(
                    arguments, sort_keys=True, ensure_ascii=False, default=str
                )
            except (TypeError, ValueError):
                encoded = repr(arguments)
        signature.append((str(name or ""), encoded))
    return tuple(signature)


class RepeatedToolBatchTracker:
    """Counts consecutive turns whose tool-call batch is identical."""

    def __init__(self, threshold: int = 3) -> None:
        self.threshold = max(1, int(threshold))
        self._last: tuple[tuple[str, str], ...] | None = None
        self._count = 0

    @property
    def count(self) -> int:
        return self._count

    def observe(self, tool_calls: Iterable[Any]) -> int:
        signature = tool_call_signature(tool_calls)
        if not signature:
            self.reset()
            return 0
        if signature == self._last:
            self._count += 1
        else:
            self._last = signature
            self._count = 1
        return self._count

    def is_looping(self, count: int | None = None) -> bool:
        value = self._count if count is None else count
        return value >= self.threshold

    def reset(self) -> None:
        self._last = None
        self._count = 0
