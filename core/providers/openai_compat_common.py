"""Shared constants/types for openai_compat and its split modules."""

from __future__ import annotations

from __future__ import annotations
import asyncio
import hashlib
import importlib.util
import json
import os
import secrets
import string
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
import json_repair
from loguru import logger
from openai import Omit
from core.observability import log_llm_call
from core.redaction import redact_messages
from core.providers.base import (
    LLMProvider,
    LLMResponse,
    ProviderCapabilityError,
    ProviderConfigurationError,
    ReasoningDeltaCallback,
    ToolCallRequest,
)
from core.providers.model_compat import resolve_model_compat
from core.providers.openai_responses import (
    consume_sdk_stream,
    convert_messages,
    convert_tools,
    parse_response_output,
)
from core.providers.protocol_config import ProviderCompat, apply_chat_compat
from core.providers.reasoning import (
    OPENROUTER_REASONING_DETAILS,
    infer_reasoning_capabilities,
)
from core.providers.stream_tool_calls import LiveToolCallBuffer
from core.providers.timeouts import (
    StreamIdleTimeoutError,
    iter_with_stream_idle_timeout,
    resolve_stream_idle_timeout_s,
)
from core.reasoning import ReasoningChannel


def _extract_tc_extras(
    tc: Any,
) -> tuple[
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
]:
    """Extract (extra_content, provider_specific_fields, fn_provider_specific_fields).

    Works for both SDK objects and dicts.  Captures Gemini ``extra_content``
    verbatim and any non-standard keys on the tool-call / function.
    """
    extra_content = _coerce_dict(_get(tc, "extra_content"))

    tc_dict = _coerce_dict(tc)
    prov = None
    fn_prov = None
    if tc_dict is not None:
        leftover = {
            k: v
            for k, v in tc_dict.items()
            if k not in _STANDARD_TC_KEYS and k != "extra_content" and v is not None
        }
        if leftover:
            prov = leftover
        fn = _coerce_dict(tc_dict.get("function"))
        if fn is not None:
            fn_leftover = {
                k: v
                for k, v in fn.items()
                if k not in _STANDARD_FN_KEYS and v is not None
            }
            if fn_leftover:
                fn_prov = fn_leftover
    else:
        prov = _coerce_dict(_get(tc, "provider_specific_fields"))
        fn_obj = _get(tc, "function")
        if fn_obj is not None:
            fn_prov = _coerce_dict(_get(fn_obj, "provider_specific_fields"))

    return extra_content, prov, fn_prov


def _get(obj: Any, key: str) -> Any:
    """Get a value from dict or object attribute, returning None if absent."""
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _loads_tool_arguments(
    raw: str, *, tool_name: str = "", truncated: bool = False
) -> tuple[Any, bool]:
    """Decode tool-call arguments fail-closed, like Claude Code.

    Returns ``(arguments, malformed)``. ``malformed`` is ``True`` whenever the
    payload is not a strict JSON object; the caller marks the call with
    ``arguments_error`` so the runner can tombstone it and ask for a retry.
    The call is never executed with guessed arguments.

    ``truncated`` marks a call the output limit cut in half. That case is
    answered by the runner's length-recovery path, so it returns ``{}`` with
    ``malformed=False`` — the length path owns the messaging, and a "repair"
    of a payload missing its tail could make a half-written ``write`` or
    ``bash`` look runnable.

    ``json_repair`` used to paper over slightly-off provider output, but it
    accepts payloads a strict parser rejects — and ``tool_calls[*].arguments``
    is precisely the field an intermediary can rewrite to change what we
    execute. Repairing it removed a free fail-closed point without telling
    anyone; Claude Code treats the same condition as a hard parse error. The
    raw text is deliberately never logged: it is the field most likely to
    contain a credential by accident.
    """

    if truncated:
        logger.info(
            "tool call {!r}: arguments truncated by the output limit "
            "({} chars); not repairing (the call will not run)",
            tool_name or "<unnamed>",
            len(raw),
        )
        return {}, False
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning(
            "tool call {!r}: arguments were not valid JSON ({} chars); "
            "the call will not run and the model will be asked to retry",
            tool_name or "<unnamed>",
            len(raw),
        )
        return {}, True
    if not isinstance(parsed, dict):
        logger.warning(
            "tool call {!r}: arguments were not a JSON object ({} chars); "
            "the call will not run and the model will be asked to retry",
            tool_name or "<unnamed>",
            len(raw),
        )
        return {}, True
    return parsed, False


def _short_tool_id() -> str:
    """9-char alphanumeric ID compatible with all providers (incl. Mistral)."""
    return "".join(secrets.choice(_ALNUM) for _ in range(9))


_ALNUM = string.ascii_letters + string.digits


_STANDARD_FN_KEYS = frozenset({"name", "arguments"})


_STANDARD_TC_KEYS = frozenset({"id", "type", "index", "function"})


def _coerce_dict(value: Any) -> dict[str, Any] | None:
    """Try to coerce *value* to a dict; return None if not possible or empty."""
    if value is None:
        return None
    if isinstance(value, dict):
        return value if value else None
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump()
        if isinstance(dumped, dict) and dumped:
            return dumped
    return None
