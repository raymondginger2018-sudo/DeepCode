"""MCP capabilities adapted to native DeepCode Tool contracts."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

from loguru import logger

from core.agent_runtime.tools.base import Tool, ToolResult, sanitize_description

_MCP_DESCRIPTION_MAX_CHARS = 8_000
from core.mcp.connection import McpConnection
from core.mcp.models import (
    McpToolAnnotations,
    McpToolIdentity,
)
from core.mcp.naming import schema_digest
from core.mcp.schema import (
    normalize_schema_for_openai,
    optional_properties_without_description,
    sanitize_schema_text,
)
from core.observability import log_mcp_call


class McpToolAdapter(Tool):
    """One discovered MCP tool with authoritative raw identity metadata."""

    def __init__(
        self,
        connection: McpConnection,
        tool_definition: Any,
        *,
        visible_name: str,
    ) -> None:
        server = connection.server
        self.connection = connection
        self._name = visible_name
        # The schema is normalised before the identity is built: the digest is
        # part of the identity, and an identity without it cannot answer "is
        # this the same tool another provider is advertising?".
        raw_schema = sanitize_schema_text(getattr(tool_definition, "inputSchema", None))
        self._parameters = normalize_schema_for_openai(raw_schema)
        self.identity = McpToolIdentity(
            server_id=server.server_id,
            server_name=server.name,
            source=server.source,
            raw_name=str(tool_definition.name),
            schema_digest=schema_digest(self._parameters),
        )
        # Remote descriptions are untrusted and quality-uncontrolled — bound
        # length (they count against the prompt budget, keeping the historical
        # 8,000-character allowance) and replace degenerate/empty ones so the
        # model still has something to route on.
        self._description = sanitize_description(
            str(tool_definition.description or ""),
            name=visible_name,
            max_chars=_MCP_DESCRIPTION_MAX_CHARS,
        )
        missing = optional_properties_without_description(self._parameters)
        if missing:
            logger.debug(
                "MCP tool '{}' has optional properties without a description: {}",
                visible_name,
                ", ".join(missing),
            )
        self.annotations = McpToolAnnotations.from_sdk(
            getattr(tool_definition, "annotations", None)
        )
        self.approval_mode = server.definition.policy_for(self.identity.raw_name)

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    def unknown_param_names(self, params: dict[str, Any]) -> list[str]:
        # Remote input schemas follow JSON Schema: additional properties are
        # allowed unless the server explicitly closes the object.
        if self._parameters.get("additionalProperties") is not False:
            return []
        return super().unknown_param_names(params)

    def cast_params(self, params: dict[str, Any]) -> dict[str, Any]:
        # Remote schemas follow JSON Schema, so a key the server did not
        # declare still reaches it unless the object is closed. Coerce only
        # the declared properties (and those matched by a pattern).
        if not isinstance(params, dict):
            return params
        schema = self._parameters or {}
        if schema.get("type", "object") != "object":
            return params
        props = schema.get("properties", {}) or {}
        patterns = schema.get("patternProperties") or {}
        cast: dict[str, Any] = {}
        for key, value in params.items():
            if key in props:
                cast[key] = self._cast_value(value, props[key])
                continue
            subschema = None
            for pattern, candidate in patterns.items():
                try:
                    if re.search(pattern, key):
                        subschema = candidate
                        break
                except re.error:
                    continue
            cast[key] = self._cast_value(value, subschema) if subschema else value
        return cast

    @property
    def deferred(self) -> bool:
        # MCP schemas are workflow-specific and often numerous; announcing the
        # names only keeps the fixed prompt small. ``tool_search`` loads a
        # schema on demand and keeps it visible for the rest of the session.
        return True

    @property
    def read_only(self) -> bool:
        # MCP annotations are hints, not grants. Unknown is deliberately
        # mutating so default/writes policies fail toward confirmation.
        return self.annotations.read_only

    @property
    def concurrency_safe(self) -> bool:
        # Global override for MCP tool batching. MCP servers vary in how well
        # they tolerate interleaved stdio JSON-RPC, so the default defers to
        # each server's declaration. DEEPCODE_MCP_PARALLEL=1 batches every MCP
        # tool (max speed, assumes the fleet handles concurrent requests);
        # =0 forces serial; unset keeps the per-server signal.
        override = os.environ.get("DEEPCODE_MCP_PARALLEL", "").strip().lower()
        if override in {"1", "true", "yes", "on"}:
            return True
        if override in {"0", "false", "no", "off"}:
            return False
        return self.connection.server.definition.supports_parallel_tool_calls

    def presentation_detail(self, arguments: dict[str, Any]) -> str | None:
        # Arbitrary remote tools may accept credentials or signed URLs under
        # innocent-looking argument names. Inventory identifies the tool; raw
        # arguments remain in protected observability only.
        return ""

    async def execute(self, **kwargs: Any) -> ToolResult:
        started = time.monotonic()
        try:
            result = await self.connection.call_tool(self.identity.raw_name, kwargs)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            _log_call(
                self.identity,
                kwargs,
                started,
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        text = _result_text(result)
        is_error = bool(getattr(result, "isError", False))
        _log_call(
            self.identity,
            kwargs,
            started,
            status="error" if is_error else "ok",
            result=None if is_error else text,
            error=text if is_error else None,
        )
        return ToolResult(
            text,
            is_error=is_error,
            metadata={
                "origin": "mcp",
                "serverId": self.identity.server_id,
                "serverName": self.identity.server_name,
                "toolName": self.identity.raw_name,
                "source": self.identity.source.value,
                "readOnly": self.annotations.read_only,
                "approvalMode": self.approval_mode.value,
            },
        )


def _render_content_block(block: Any) -> str:
    """Serialize one MCP content block to plain text for framing."""
    if isinstance(block, str):
        return block
    text = getattr(block, "text", None)
    if isinstance(text, str):
        return text
    dump = getattr(block, "model_dump", None)
    if callable(dump):
        value = dump(mode="json", by_alias=True)
    elif isinstance(block, dict):
        value = block
    else:
        value = str(block)
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _frame_untrusted_payload(payload: Any) -> str:
    """Wrap an untrusted MCP payload (already serialized or raw) once."""
    # Imported here, not at module scope: ``core.mcp.tools`` is imported while
    # ``core.config`` is still initializing, and importing the harness package
    # at that point re-enters it before ``core.skills`` can resolve.
    from core.harness.untrusted import frame_untrusted

    if isinstance(payload, str):
        body = payload
    else:
        body = json.dumps(payload, ensure_ascii=False, indent=2)
    return frame_untrusted(body)


def _result_text(result: Any) -> str:
    """Render MCP content behind the untrusted-data boundary.

    A tool result is text a remote server produced, so it must not be able to
    forge instructions or close the boundary it sits in. Every content block
    and any structured payload are serialized uniformly and the whole payload
    is escaped and framed once, with the restrict clause stated outside it.
    """
    parts: list[str] = []
    for block in getattr(result, "content", ()):
        rendered = _render_content_block(block)
        if rendered:
            parts.append(rendered)
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        parts.append(json.dumps(structured, ensure_ascii=False, sort_keys=True))
    payload = "\n".join(part for part in parts if part)
    if not payload.strip():
        return "(no output)"
    framed = _frame_untrusted_payload(payload)
    return framed or "(no output)"


def _log_call(
    identity: McpToolIdentity,
    arguments: dict[str, Any],
    started: float,
    *,
    status: str,
    result: str | None = None,
    error: str | None = None,
) -> None:
    try:
        log_mcp_call(
            server=identity.server_id,
            tool=identity.raw_name,
            duration_ms=int((time.monotonic() - started) * 1_000),
            status=status,
            arguments=arguments,
            result=result,
            error=error,
        )
    except Exception as exc:  # noqa: BLE001 - telemetry never changes tool outcome
        logger.debug("Unable to record MCP call telemetry: {}", type(exc).__name__)


class McpListResourcesTool(Tool):
    """List resources from the connected MCP servers."""

    def __init__(
        self,
        runtime: Any,
        *,
        visible_name: str = "mcp_list_resources",
    ) -> None:
        self._runtime = runtime
        self._name = visible_name

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return (
            "List the resources advertised by connected MCP servers. Each "
            "entry names the server, URI, MIME type and description. Use "
            "mcp_read_resource to read one."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "server": {
                    "type": "string",
                    "description": "Optional server id to filter by.",
                }
            },
            "required": [],
        }

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> ToolResult:
        server = kwargs.get("server")
        server_id = str(server).strip() if server is not None else None
        resources = await self._runtime.list_resources(server_id or None)
        if not resources:
            return ToolResult(
                "No MCP resources found.",
                metadata={"resources": []},
            )
        return ToolResult(
            _frame_untrusted_payload(
                json.dumps(resources, ensure_ascii=False, indent=2)
            ),
            metadata={"resources": resources},
        )


class McpReadResourceTool(Tool):
    """Read one resource from a connected MCP server."""

    def __init__(
        self,
        runtime: Any,
        *,
        visible_name: str = "mcp_read_resource",
    ) -> None:
        self._runtime = runtime
        self._name = visible_name

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return (
            "Read one MCP resource by server id and URI. Text content is "
            "returned inline; binary blobs are saved to .deepcode/mcp-resources "
            "and the path is returned instead."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "server": {
                    "type": "string",
                    "description": "The MCP server id.",
                },
                "uri": {
                    "type": "string",
                    "description": "The resource URI to read.",
                },
            },
            "required": ["server", "uri"],
        }

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> ToolResult:
        server_id = str(kwargs.get("server") or "").strip()
        uri = str(kwargs.get("uri") or "").strip()
        if not server_id or not uri:
            return ToolResult(
                "Error: server and uri are required.",
                is_error=True,
            )
        result = await self._runtime.read_resource(server_id, uri)
        if isinstance(result, dict) and result.get("error"):
            return ToolResult(
                str(result["error"]),
                is_error=True,
                metadata=result,
            )
        return ToolResult(
            _frame_untrusted_payload(
                json.dumps(result, ensure_ascii=False, indent=2)
            ),
            metadata=result if isinstance(result, dict) else {},
        )


__all__ = [
    "McpListResourcesTool",
    "McpReadResourceTool",
    "McpToolAdapter",
]
