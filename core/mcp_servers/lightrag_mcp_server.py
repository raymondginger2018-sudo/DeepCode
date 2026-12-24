# -*- coding: utf-8 -*-
"""LightRAG MCP bridge.

Exposes the local LightRAG server (default http://127.0.0.1:9621) as MCP
tools so the agent can insert project notes/documents into a knowledge graph
and query it back. The service itself is started separately with
``tools/lightrag/start-lightrag.ps1`` and runs fully local:
LLM and embeddings are both Ollama bindings, so nothing leaves the machine.

Configuration is read from ``tools/lightrag/.env`` (override with
``LIGHTRAG_ENV_FILE``); ``LIGHTRAG_BASE_URL`` overrides the host/port. The
API key is optional here because the server is bound to loopback.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_ENV_FILE = _REPO_ROOT / "tools" / "lightrag" / ".env"

_QUERY_MODES = {"local", "global", "hybrid", "naive", "mix", "bypass"}
_MAX_RESPONSE_CHARS = 20_000


def _load_env_file() -> dict[str, str]:
    path = Path(os.environ.get("LIGHTRAG_ENV_FILE", _DEFAULT_ENV_FILE))
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


_ENV = _load_env_file()
_BASE_URL = os.environ.get("LIGHTRAG_BASE_URL") or (
    f"http://{_ENV.get('HOST', '127.0.0.1')}:{_ENV.get('PORT', '9621')}"
)
_API_KEY = os.environ.get("LIGHTRAG_API_KEY", _ENV.get("LIGHTRAG_API_KEY", ""))

mcp = FastMCP("lightrag-mcp")


def _client(timeout: float = 120.0) -> httpx.Client:
    headers = {"Accept": "application/json"}
    if _API_KEY:
        headers["X-API-Key"] = _API_KEY
    # trust_env=False: corporate/Clash HTTP(S)_PROXY vars would otherwise
    # tunnel a loopback call through the proxy and surface as a 502.
    return httpx.Client(
        base_url=_BASE_URL, headers=headers, timeout=timeout, trust_env=False
    )


def _request(method: str, path: str, *, timeout: float = 120.0, **kwargs: Any) -> Any:
    try:
        with _client(timeout) as client:
            response = client.request(method, path, **kwargs)
    except httpx.ConnectError as exc:
        raise RuntimeError(
            f"LightRAG is not reachable at {_BASE_URL}. Start it with "
            f"{_REPO_ROOT / 'tools' / 'lightrag' / 'start-lightrag.ps1'}"
        ) from exc
    except httpx.TimeoutException as exc:
        raise RuntimeError(f"LightRAG request timed out after {timeout:g}s ({path})") from exc
    if response.status_code >= 400:
        detail = response.text[:800]
        raise RuntimeError(f"LightRAG HTTP {response.status_code} for {path}: {detail}")
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return response.text


def _clip(payload: Any) -> Any:
    if isinstance(payload, str) and len(payload) > _MAX_RESPONSE_CHARS:
        return payload[:_MAX_RESPONSE_CHARS] + (
            f"\n…[truncated {len(payload) - _MAX_RESPONSE_CHARS} chars]"
        )
    if isinstance(payload, dict) and isinstance(payload.get("response"), str):
        payload = dict(payload)
        payload["response"] = _clip(payload["response"])
    return payload


@mcp.tool()
def kb_health() -> dict[str, Any]:
    """Check the local LightRAG service: version, bindings, queue state.

    Returns a compact health summary. Use before inserting or querying when a
    connection error is possible.
    """
    data = _request("GET", "/health", timeout=15)
    if not isinstance(data, dict):
        return {"status": "unknown", "raw": data}
    config = data.get("configuration", {})
    return {
        "status": data.get("status"),
        "core_version": data.get("core_version"),
        "auth_mode": data.get("auth_mode"),
        "pipeline_busy": data.get("pipeline_busy"),
        "llm": f"{config.get('llm_binding')}:{config.get('llm_model')}",
        "embedding": f"{config.get('embedding_binding')}:{config.get('embedding_model')}",
        "working_directory": data.get("working_directory"),
    }


@mcp.tool()
def kb_insert_text(text: str, file_source: str = "", description: str = "") -> dict[str, Any]:
    """Insert one text document into the knowledge graph (async pipeline).

    Args:
        text: UTF-8 text to ingest. Large files should be split by the caller.
        file_source: Logical source path/name used for dedup and citations.
        description: Short note shown in the document list.

    Returns the track id; ingestion itself runs in the background and can be
    followed with ``kb_track_status``.
    """
    if not text.strip():
        raise ValueError("text must not be empty")
    body: dict[str, Any] = {"text": text, "file_source": file_source or "agent-note"}
    if description:
        body["description"] = description
    return _request("POST", "/documents/text", json=body, timeout=60)


@mcp.tool()
def kb_upload_file(path: str, description: str = "") -> dict[str, Any]:
    """Upload a local file (PDF/DOCX/MD/TXT/…) for parsing and ingestion.

    Args:
        path: Absolute path on this machine.
        description: Short note shown in the document list.

    Returns the track id for ``kb_track_status``.
    """
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"not a file: {path}")
    if source.stat().st_size > 50 * 1024 * 1024:
        raise ValueError("file is larger than 50 MB; split it first")
    data = {"description": description} if description else {}
    with source.open("rb") as handle:
        return _request(
            "POST",
            "/documents/upload",
            data=data,
            files={"files": (source.name, handle, "application/octet-stream")},
            timeout=300,
        )


@mcp.tool()
def kb_query(
    query: str,
    mode: str = "mix",
    top_k: int | None = None,
    response_type: str = "",
    only_need_context: bool = False,
) -> Any:
    """Query the knowledge graph and return a synthesized answer.

    Args:
        query: Natural-language question.
        mode: local | global | hybrid | naive | mix | bypass (default mix).
        top_k: Number of retrieved items (server default when omitted).
        response_type: Free-form style hint, e.g. "要点列表".
        only_need_context: Skip answer synthesis and return retrieved context
            only — cheaper and often better for adding evidence to a prompt.
    """
    if not query.strip():
        raise ValueError("query must not be empty")
    if mode not in _QUERY_MODES:
        raise ValueError(f"mode must be one of {sorted(_QUERY_MODES)}")
    body: dict[str, Any] = {"query": query, "mode": mode}
    if top_k:
        body["top_k"] = max(1, min(int(top_k), 1000))
    if response_type:
        body["response_type"] = response_type
    if only_need_context:
        body["only_need_context"] = True
    return _clip(_request("POST", "/query", json=body, timeout=900))


@mcp.tool()
def kb_documents(
    status_filter: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """List ingested documents with status counts.

    Args:
        status_filter: pending | processing | processed | failed (empty = all).
        page: 1-based page number.
        page_size: 1-100.
    """
    body = {
        # The API takes a single enum (or null), not a list; page_size >= 10.
        "status_filter": status_filter or None,
        "page": max(1, int(page)),
        "page_size": max(10, min(int(page_size), 100)),
    }
    return _request("POST", "/documents/paginated", json=body, timeout=60)


@mcp.tool()
def kb_track_status(track_id: str) -> dict[str, Any]:
    """Return ingestion progress for a track id from insert/upload."""
    if not track_id.strip():
        raise ValueError("track_id must not be empty")
    return _request("GET", f"/documents/track_status/{track_id}", timeout=60)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
