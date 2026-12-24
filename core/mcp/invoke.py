"""One-shot MCP prompt/resource invocation shared by every product surface.

The long-lived registry connection in an Agent Session already calls tools;
these helpers open a short-lived connection only to describe what a server
exposes and to render one prompt or read one resource. Results are bounded and
plain-data so they can cross the JSON-RPC boundary unchanged.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from core.mcp.connection import CredentialResolver, McpConnection, OAuthProviderFactory
from core.mcp.models import ResolvedMcpServer

MAX_PROMPT_MESSAGES = 64
MAX_PROMPTS = 64
MAX_RESOURCES = 64
MAX_CONTENTS = 16
MAX_TEXT_CHARS = 100_000


@dataclass(frozen=True, slots=True)
class McpPromptArgumentInfo:
    name: str
    description: str | None
    required: bool


@dataclass(frozen=True, slots=True)
class McpPromptInfo:
    name: str
    description: str | None
    arguments: tuple[McpPromptArgumentInfo, ...] = ()


@dataclass(frozen=True, slots=True)
class McpResourceInfo:
    uri: str
    name: str | None
    description: str | None
    mime_type: str | None


@dataclass(frozen=True, slots=True)
class McpDescribeResult:
    server_id: str
    name: str
    ok: bool
    prompts: tuple[McpPromptInfo, ...] = ()
    resources: tuple[McpResourceInfo, ...] = ()
    truncated: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class McpPromptResult:
    server_id: str
    name: str
    prompt: str
    ok: bool
    description: str | None = None
    messages: tuple[dict[str, Any], ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class McpResourceResult:
    server_id: str
    name: str
    uri: str
    ok: bool
    contents: tuple[dict[str, Any], ...] = ()
    error: str | None = None


async def describe_mcp_server(
    server: ResolvedMcpServer,
    *,
    credential_resolver: CredentialResolver | None = None,
    oauth_provider_factory: OAuthProviderFactory | None = None,
) -> McpDescribeResult:
    connection = McpConnection(
        server,
        credential_resolver=credential_resolver,
        oauth_provider_factory=oauth_provider_factory,
    )
    try:
        await connection.start()
        prompts: list[McpPromptInfo] = []
        resources: list[McpResourceInfo] = []
        truncated = False
        if connection.prompt_count:
            raw_prompts = await connection.list_prompts()
            truncated = truncated or len(raw_prompts) > MAX_PROMPTS
            prompts = [_prompt_info(item) for item in raw_prompts[:MAX_PROMPTS]]
        if connection.resources_supported:
            raw_resources = await connection.list_resources()
            truncated = truncated or len(raw_resources) > MAX_RESOURCES
            resources = [
                _resource_info(item) for item in raw_resources[:MAX_RESOURCES]
            ]
        return McpDescribeResult(
            server.server_id,
            server.name,
            True,
            tuple(prompts),
            tuple(resources),
            truncated,
        )
    except BaseException as exc:  # noqa: BLE001 - typed result boundary
        _raise_if_cancelled()
        return McpDescribeResult(
            server.server_id,
            server.name,
            False,
            error=_safe_error(exc, server),
        )
    finally:
        await connection.close()


async def get_mcp_prompt(
    server: ResolvedMcpServer,
    prompt: str,
    arguments: dict[str, str] | None = None,
    *,
    credential_resolver: CredentialResolver | None = None,
    oauth_provider_factory: OAuthProviderFactory | None = None,
) -> McpPromptResult:
    connection = McpConnection(
        server,
        credential_resolver=credential_resolver,
        oauth_provider_factory=oauth_provider_factory,
    )
    try:
        await connection.start()
        result = await connection.get_prompt(prompt, arguments or None)
        messages = tuple(
            _message_payload(item)
            for item in list(getattr(result, "messages", ()) or ())[
                :MAX_PROMPT_MESSAGES
            ]
        )
        return McpPromptResult(
            server.server_id,
            server.name,
            prompt,
            True,
            _bounded_optional_text(getattr(result, "description", None)),
            messages,
        )
    except BaseException as exc:  # noqa: BLE001 - typed result boundary
        _raise_if_cancelled()
        return McpPromptResult(
            server.server_id,
            server.name,
            prompt,
            False,
            error=_safe_error(exc, server),
        )
    finally:
        await connection.close()


async def read_mcp_resource(
    server: ResolvedMcpServer,
    uri: str,
    *,
    credential_resolver: CredentialResolver | None = None,
    oauth_provider_factory: OAuthProviderFactory | None = None,
) -> McpResourceResult:
    connection = McpConnection(
        server,
        credential_resolver=credential_resolver,
        oauth_provider_factory=oauth_provider_factory,
    )
    try:
        await connection.start()
        result = await connection.read_resource(uri)
        contents = tuple(
            _content_payload(item)
            for item in list(getattr(result, "contents", ()) or ())[:MAX_CONTENTS]
        )
        return McpResourceResult(
            server.server_id,
            server.name,
            uri,
            True,
            contents,
        )
    except BaseException as exc:  # noqa: BLE001 - typed result boundary
        _raise_if_cancelled()
        return McpResourceResult(
            server.server_id,
            server.name,
            uri,
            False,
            error=_safe_error(exc, server),
        )
    finally:
        await connection.close()


def _raise_if_cancelled() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        # The caller cancelled the one-shot invocation (Ctrl-C under
        # ``asyncio.run``); that is not a result of this server.
        raise asyncio.CancelledError


def _prompt_info(item: Any) -> McpPromptInfo:
    arguments = tuple(
        McpPromptArgumentInfo(
            str(getattr(argument, "name", "") or ""),
            _bounded_optional_text(getattr(argument, "description", None)),
            bool(getattr(argument, "required", False)),
        )
        for argument in list(getattr(item, "arguments", ()) or ())
    )
    return McpPromptInfo(
        str(getattr(item, "name", "") or ""),
        _bounded_optional_text(getattr(item, "description", None)),
        arguments,
    )


def _resource_info(item: Any) -> McpResourceInfo:
    return McpResourceInfo(
        str(getattr(item, "uri", "") or ""),
        _bounded_optional_text(getattr(item, "name", None)),
        _bounded_optional_text(getattr(item, "description", None)),
        _bounded_optional_text(getattr(item, "mimeType", None), limit=200),
    )


def _message_payload(item: Any) -> dict[str, Any]:
    return {
        "role": str(getattr(item, "role", "") or ""),
        "content": _content_payload(getattr(item, "content", item)),
    }


def _content_payload(content: Any) -> dict[str, Any]:
    text = getattr(content, "text", None)
    if isinstance(text, str):
        return {
            "type": str(getattr(content, "type", None) or "text"),
            "text": _bounded_text(text),
        }
    blob = getattr(content, "blob", None)
    if isinstance(blob, str):
        return {
            "type": str(getattr(content, "type", None) or "blob"),
            "blob": _bounded_text(blob),
            "uri": str(getattr(content, "uri", "") or ""),
            "mimeType": getattr(content, "mimeType", None),
        }
    dump = getattr(content, "model_dump", None)
    if callable(dump):
        try:
            return {"json": _bounded_text(json.dumps(dump(mode="json"), default=str))}
        except Exception:  # noqa: BLE001 - fall back to repr
            pass
    return {"json": _bounded_text(repr(content))}


def _bounded_text(value: str, limit: int = MAX_TEXT_CHARS) -> str:
    if len(value) <= limit:
        return value
    suffix = f"\n[... truncated {len(value) - limit} characters]"
    return value[:limit] + suffix


def _bounded_optional_text(value: Any, limit: int = 2000) -> str | None:
    if value is None:
        return None
    return _bounded_text(str(value), limit)


def _safe_error(exc: BaseException, server: ResolvedMcpServer) -> str:
    message = f"{type(exc).__name__}: {exc}"
    import os

    names = {
        *server.definition.required_env_vars,
        *server.definition.env_url_params.values(),
    }
    for name in names:
        value = os.environ.get(name)
        if value and value in message:
            message = message.replace(value, "***")
    return message
