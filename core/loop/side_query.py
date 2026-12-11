"""A cheap side model for memory work, over a local Ollama server.

Both halves of the memory loop — selecting notes for a request and extracting
notes after one — need a *small* extra model call. Neither should decide the
provider: the loop layer takes an injected ``side_query``, and this module
supplies one for a host that wants it.

Why Ollama by default: the notes a repository carries are the user's own
text, and asking a cloud model to read them on every Turn is a privacy and a
cost decision that a caller should make explicitly, not inherit. A local
server is the safe default; ``DEEPCODE_MEMORY_SIDE_QUERY`` names another.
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


def side_query_enabled() -> bool:
    """Whether the host should wire the memory side query at all.

    ``DEEPCODE_MEMORY_SIDE_QUERY`` decides: unset means "when a local server
    answers", ``0``/``off`` disables, and a value names an ``ollama:<model>``
    or an ``http(s)://`` endpoint. The environment is read here rather than
    at import so a test can change it.
    """
    raw = os.environ.get("DEEPCODE_MEMORY_SIDE_QUERY", "").strip()
    return raw.casefold() not in {"0", "off", "none", "false"}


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
    from core.harness.memory import memory_dir
    from core.loop.memory_selector import build_memory_context

    if not side_query_enabled():
        return None
    directory = memory_dir(workspace)
    if not directory.is_dir():
        return None
    query = side_query or ollama_side_query()

    async def select(request: str) -> str | None:
        return await build_memory_context(request, directory, query)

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
    from core.harness.memory import memory_dir
    from core.loop.memory_extractor import extract_memories

    if not side_query_enabled():
        return None
    directory = memory_dir(workspace)
    if not directory.is_dir():
        return None
    query = side_query or ollama_side_query()

    async def extract(messages: list[dict[str, Any]]) -> list[Any]:
        return await extract_memories(
            messages,
            query,
            workspace,
            limit=limit,
            session_key=session_key,
        )

    return extract


__all__ = [
    "DEFAULT_OLLAMA_HOST",
    "DEFAULT_SIDE_MODEL",
    "SideQuery",
    "memory_extractor_for",
    "memory_selector_for",
    "ollama_side_query",
    "side_query_enabled",
]
