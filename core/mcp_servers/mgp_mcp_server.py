# -*- coding: utf-8 -*-
"""MGP (Memory Governance Protocol) MCP bridge.

Wraps the local MGP reference gateway (default http://127.0.0.1:8080) so the
agent can write and search memories through the governance gate. The gateway
is started separately with ``tools/mgp/start-mgp.ps1``.

NOT registered in ``mcp_servers_canonical.json`` yet: the gateway install was
blocked pending explicit user authorization for executing code from the
externally cloned HKUDS/MGP repository. See ``tools/mgp/README.md``.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

_BASE_URL = os.environ.get("MGP_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
_MAX_RESPONSE_CHARS = 20_000

mcp = FastMCP("mgp-mcp")


def _client(timeout: float = 30.0) -> httpx.Client:
    # trust_env=False: proxy env vars must not tunnel a loopback call.
    return httpx.Client(base_url=_BASE_URL, timeout=timeout, trust_env=False)


def _request(method: str, path: str, *, timeout: float = 30.0, **kwargs: Any) -> Any:
    try:
        with _client(timeout) as client:
            response = client.request(method, path, **kwargs)
    except httpx.ConnectError as exc:
        raise RuntimeError(
            f"MGP is not reachable at {_BASE_URL}. Start it with "
            "tools/mgp/start-mgp.ps1 (installation requires "
            "explicit authorization; see tools/mgp/README.md)"
        ) from exc
    except httpx.TimeoutException as exc:
        raise RuntimeError(f"MGP request timed out after {timeout:g}s ({path})") from exc
    if response.status_code >= 400:
        detail = response.text[:1200]
        raise RuntimeError(f"MGP {method} {path} -> {response.status_code}: {detail}")
    payload = response.json()
    text = json.dumps(payload, ensure_ascii=False)
    return text if len(text) <= _MAX_RESPONSE_CHARS else text[:_MAX_RESPONSE_CHARS] + "...[truncated]"


def _policy(actor_agent: str, subject_id: str, tenant_id: str, action: str) -> dict[str, Any]:
    return {
        "actor_agent": actor_agent,
        "acting_for_subject": {"kind": "user", "id": subject_id},
        "requested_action": action,
        "tenant_id": tenant_id,
    }


@mcp.tool()
def mgp_health() -> str:
    """Gateway capabilities and adapter status."""
    return _request("GET", "/mgp/capabilities")


@mcp.tool()
def mgp_write(
    statement: str,
    subject_id: str = "deepcode_user",
    tenant_id: str = "deepcode",
    actor_agent: str = "deepcode/ink",
    memory_type: str = "fact",
    scope: str = "user",
    sensitivity: str = "internal",
    memory_id: str = "",
) -> str:
    """Write one governed memory. ``statement`` is the memory content."""
    memory = {
        "memory_id": memory_id or f"mem_{uuid.uuid4().hex[:16]}",
        "subject": {"kind": "user", "id": subject_id},
        "scope": scope,
        "type": memory_type,
        "content": {"statement": statement},
        "source": {"kind": "tool", "ref": actor_agent},
        "sensitivity": sensitivity,
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "backend_ref": {"tenant_id": tenant_id},
        "extensions": {},
    }
    body = {
        "request_id": f"req_{uuid.uuid4().hex[:16]}",
        "policy_context": _policy(actor_agent, subject_id, tenant_id, "write"),
        "payload": {"memory": memory},
    }
    return _request("POST", "/mgp/write", json=body)


@mcp.tool()
def mgp_search(
    query: str,
    limit: int = 10,
    subject_id: str = "deepcode_user",
    tenant_id: str = "deepcode",
    actor_agent: str = "deepcode/ink",
) -> str:
    """Search governed memories by natural-language query."""
    body = {
        "request_id": f"req_{uuid.uuid4().hex[:16]}",
        "policy_context": _policy(actor_agent, subject_id, tenant_id, "search"),
        "payload": {"query": query, "limit": max(1, min(int(limit), 100))},
    }
    return _request("POST", "/mgp/search", json=body)


if __name__ == "__main__":
    mcp.run()
