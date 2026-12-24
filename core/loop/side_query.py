"""A cheap side model for memory work, over a local Ollama server.

Both halves of the memory loop — selecting notes for a request and extracting
notes after one — need a *small* extra model call. Neither should decide the
provider: the loop layer takes an injected ``side_query``, and this module
supplies one for a host that wants it.

Why Ollama by default: the notes a repository carries are the user's own
text, and asking a cloud model to read them on every Turn is a privacy and a
cost decision that a caller should make explicitly, not inherit. A local
server is the safe default; ``DEEPCODE_MEMORY_SIDE_QUERY`` names another.

The model is optional. Recall falls back to lexical ranking
(``core.loop.memory_lexical``) when the side query is off or unreachable, and
capture always keeps explicitly signalled statements
(``core.loop.memory_autocapture``) whether or not a model answers.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
DEFAULT_SIDE_MODEL = "qwen2.5-coder:14b"
# A selector answer is a short JSON list; an extractor answer is a few json
# objects. Anything longer is the model ignoring the instruction.
_MAX_SIDE_TOKENS = 400
_SIDE_TIMEOUT_S = 20.0

SideQuery = Callable[[str, str], Awaitable[Any]]


def _switch_enabled(name: str) -> bool:
    """An on-by-default switch: unset/empty is on, an explicit falsy is off."""
    raw = os.environ.get(name, "").strip()
    return raw.casefold() not in {"0", "off", "none", "false"}


def side_query_enabled() -> bool:
    """Whether the host should call a side model at all.

    ``DEEPCODE_MEMORY_SIDE_QUERY`` decides: unset means "when a local server
    answers", ``0``/``off`` disables, and a value names an ``ollama:<model>``
    or an ``http(s)://`` endpoint. The environment is read here rather than
    at import so a test can change it.
    """
    return _switch_enabled("DEEPCODE_MEMORY_SIDE_QUERY")


def lexical_recall_enabled() -> bool:
    """Whether model-free recall may run (``DEEPCODE_MEMORY_LEXICAL``)."""
    return _switch_enabled("DEEPCODE_MEMORY_LEXICAL")


def autocapture_enabled() -> bool:
    """Whether explicitly signalled statements are captured
    (``DEEPCODE_MEMORY_AUTOCAPTURE``)."""
    return _switch_enabled("DEEPCODE_MEMORY_AUTOCAPTURE")


def _model_and_host() -> tuple[str, str]:
    raw = os.environ.get("DEEPCODE_MEMORY_SIDE_QUERY", "").strip()
    model = (
        os.environ.get("DEEPCODE_MEMORY_SIDE_MODEL", "").strip() or DEFAULT_SIDE_MODEL
    )
    host = (
        os.environ.get("DEEPCODE_MEMORY_SIDE_HOST", "").strip() or DEFAULT_OLLAMA_HOST
    )
    if raw and raw.casefold() not in {"1", "on", "true"}:
        if raw.startswith(("http://", "https://")):
            host = raw.rstrip("/")
        elif raw.startswith("ollama:"):
            model = raw.split(":", 1)[1].strip() or model
    return model, host.rstrip("/")


def ollama_side_query(
    *,
    model: str | None = None,
    host: str | None = None,
    timeout_s: float = _SIDE_TIMEOUT_S,
    transport: httpx.AsyncBaseTransport | None = None,
) -> SideQuery:
    """Build a ``(system, user) -> str`` query against Ollama's chat API.

    The reply is returned as text: both callers parse JSON themselves, and a
    model that wraps it in a fenced block is their problem, not this layer's.
    A transport or status failure is raised, which the callers treat as "no
    answer" — a memory side query must never break a Turn.
    """
    resolved_model = model or _model_and_host()[0]
    resolved_host = (host or _model_and_host()[1]).rstrip("/")

    async def query(system: str, user: str) -> str:
        payload = {
            "model": resolved_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            # Deterministic: a selector that changes its mind between two
            # identical requests is not a selector.
            "options": {"temperature": 0, "num_predict": _MAX_SIDE_TOKENS},
        }
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            response = await client.post(f"{resolved_host}/api/chat", json=payload)
            response.raise_for_status()
            data = response.json()
        message = data.get("message") if isinstance(data, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        return content if isinstance(content, str) else ""

    return query


def memory_selector_for(
    workspace: str | Path | None,
    *,
    side_query: SideQuery | None = None,
) -> Callable[[str], Awaitable[str | None]] | None:
    """A ``run_spec.memory_selector`` bound to ``workspace``, or ``None``.

    Returning ``None`` (no workspace, no notes, no server, a failed query) is
    the contract the runner expects: the index-only preamble still applies.
    """

    if workspace is None:
        return None
    workspace = str(workspace)
    from core.harness.memory import core_memory_enabled, memory_dir
    from core.loop.memory_lexical import lexical_memory_context

    if not core_memory_enabled():
        return None
    from core.loop.memory_selector import (
        query_selection,
        render_memory_headers,
        scan_memory_headers,
    )

    directory = memory_dir(workspace)
    if not directory.is_dir():
        return None
    use_model = side_query_enabled()
    use_lexical = lexical_recall_enabled()
    if not use_model and not use_lexical:
        return None
    model_query = (side_query or ollama_side_query()) if use_model else None

    async def select(request: str) -> str | None:
        if model_query is not None:
            headers = scan_memory_headers(directory)
            selection = await query_selection(request, headers, model_query)
            if selection.answered:
                # The model saw the manifest and chose nothing; respect it.
                return render_memory_headers(selection.headers)
        if use_lexical:
            return lexical_memory_context(request, directory)
        return None

    return select


def memory_extractor_for(
    workspace: str | Path | None,
    *,
    session_key: str | None = None,
    side_query: SideQuery | None = None,
    limit: int = 3,
) -> Callable[[list[dict[str, Any]]], Awaitable[Any]] | None:
    """A ``run_spec.memory_extractor`` bound to ``workspace``, or ``None``."""

    if workspace is None:
        return None
    workspace = str(workspace)
    from core.harness.memory import core_memory_enabled
    from core.loop.memory_autocapture import capture_memories
    from core.loop.memory_extractor import extract_memories

    if not core_memory_enabled():
        return None

    use_capture = autocapture_enabled()
    use_model = side_query_enabled()
    if not use_capture and not use_model:
        return None
    model_query = (side_query or ollama_side_query()) if use_model else None

    async def extract(messages: list[dict[str, Any]]) -> list[Any]:
        written: list[Any] = []
        if use_capture:
            # Explicit statements first: the model's dedupe then sees them.
            written.extend(
                capture_memories(
                    messages,
                    workspace,
                    session_key=session_key,
                    limit=limit,
                )
            )
        if model_query is not None:
            written.extend(
                await extract_memories(
                    messages,
                    model_query,
                    workspace,
                    limit=limit,
                    session_key=session_key,
                )
            )
        return written

    return extract


def memory_citer_for(workspace: str | Path | None) -> Callable[[str], list[str]] | None:
    """A ``run_spec.memory_citer`` bound to ``workspace``, or ``None``.

    The citer parses memory filenames cited in the assistant's final reply and
    bumps per-note usage (``.memory-usage.json``), so usage statistics reflect
    notes the model actually relied on, not just notes the selector surfaced.
    It is local bookkeeping with no model call — the only gate is the core
    memory switch.
    """

    if workspace is None:
        return None
    workspace = str(workspace)
    from core.harness.memory import core_memory_enabled
    from core.loop.memory_citations import record_cited_memories

    if not core_memory_enabled():
        return None

    def cite(text: str) -> list[str]:
        return record_cited_memories(workspace, text)

    return cite


__all__ = [
    "DEFAULT_OLLAMA_HOST",
    "DEFAULT_SIDE_MODEL",
    "SideQuery",
    "autocapture_enabled",
    "lexical_recall_enabled",
    "memory_citer_for",
    "memory_extractor_for",
    "memory_selector_for",
    "ollama_side_query",
    "side_query_enabled",
]
