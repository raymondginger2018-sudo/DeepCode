"""MCP / BurpAI-style protocol hygiene: constants, headers, negotiation.

Extracted from Burp's ``burp.ai.sdk.burpai.spec`` (``Methods``,
``BurpAIHttpHeaders``, ``RequestParams``, ``BurpAISchema``) and rebuilt under
DEEPCODE's own header namespace so the two clients can never impersonate one
another. Adds strict validation at the trust boundary:

* reserved control headers cannot be injected by callers;
* header values with CR/LF/NUL or other control characters are rejected;
* session ids must match a strict pattern (1–128 of ``[A-Za-z0-9_-]``);
* protocol negotiation is explicit and reports whether a legacy fallback
  was selected and why.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

DEEPCODE_PROTOCOL_VERSION = "2025-11-05"
STATELESS_MCP_VERSION = "2026-07-28"
STATELESS_CAPABILITY = "mcp-2026-07-28"
JSONRPC_VERSION = "2.0"
DEFAULT_SUPPORTED_VERSIONS: tuple[str, ...] = (
    STATELESS_MCP_VERSION,
    DEEPCODE_PROTOCOL_VERSION,
)

SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
_UNSAFE_HEADER_RE = re.compile(r"[\x00-\x1f\x7f]")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")


class ProtocolError(ValueError):
    """Protocol-level validation failure with a stable code."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


class Methods(StrEnum):
    INITIALIZE = "initialize"
    PING = "ping"
    MESSAGE = "message"
    NOTIFICATIONS_INITIALIZED = "notifications/initialized"
    SESSION_READY = "session/ready"
    MESSAGE_SUFFIX = "/message"
    SIGNAL_PREFIX = "signal/"
    SIGNAL_CANCEL = "signal/cancel"
    SIGNAL_PAUSE = "signal/pause"
    SIGNAL_RESUME = "signal/resume"


class RequestParams:
    PROTOCOL_VERSION = "protocol_version"
    CLIENT_NAME = "client_name"
    CLIENT_VERSION = "client_version"
    SESSION_ID = "deepcode_session_id"
    MESSAGE = "message"


class ProtocolHeaders:
    """Header names used by the DEEPCODE MCP/BurpAI-compatible transport."""

    LAST_EVENT_ID = "Last-Event-ID"
    PROTOCOL_VERSION = "DeepCode-Protocol-Version"
    MCP_SESSION_ID = "MCP-Session-Id"
    MCP_CONNECTION_ID = "X-MCP-Connection-Id"
    MCP_CAPABILITIES = "X-MCP-Capabilities"
    MCP_CONNECTION_MODE = "X-MCP-Connection-Mode"
    MCP_PROTOCOL_VERSION = "MCP-Protocol-Version"
    AUTHORIZATION = "Authorization"
    ACTIVATION_TOKEN = "DeepCode-AI-Token"
    ACCEPT = "Accept"
    CONTENT_TYPE = "Content-Type"
    CONTENT_LENGTH = "Content-Length"
    CACHE_CONTROL = "Cache-Control"
    SESSION_TOKEN = "DeepCode-Session-Token"
    CLIENT_SESSION_ID = "DeepCode-Client-Session-Id"
    ENGAGEMENT_ID = "DeepCode-Engagement-Id"


RESERVED_HEADERS: frozenset[str] = frozenset(
    name.lower()
    for name in (
        ProtocolHeaders.ACTIVATION_TOKEN,
        ProtocolHeaders.SESSION_TOKEN,
        ProtocolHeaders.CLIENT_SESSION_ID,
        ProtocolHeaders.ENGAGEMENT_ID,
        ProtocolHeaders.MCP_SESSION_ID,
        ProtocolHeaders.MCP_CONNECTION_ID,
        ProtocolHeaders.PROTOCOL_VERSION,
    )
)


def is_reserved_header(name: str) -> bool:
    return name.strip().lower() in RESERVED_HEADERS


def contains_unsafe_char(value: str) -> bool:
    return bool(_UNSAFE_HEADER_RE.search(value))


def sanitize_header_value(value: str) -> str:
    """Strip control characters (CR/LF/NUL/...) so a value cannot split headers."""
    return _UNSAFE_HEADER_RE.sub("", str(value))


def sanitize_for_message(value: str) -> str:
    """Single-line, trimmed form safe to embed in logs/telemetry/chat bodies."""
    return sanitize_header_value(value).strip()


def bearer_token(token: str) -> str:
    cleaned = sanitize_for_message(token)
    if not cleaned or contains_unsafe_char(token):
        raise ProtocolError("invalid_token", "bearer token is empty or has control chars")
    return f"Bearer {cleaned}"


def validate_headers(
    headers: Mapping[str, str], *, allow_reserved: bool = False
) -> dict[str, str]:
    """Validate and copy a header mapping; rejects injection attempts."""
    out: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        name = str(raw_name)
        if not _HEADER_NAME_RE.match(name):
            raise ProtocolError("invalid_header_name", repr(name))
        if not allow_reserved and is_reserved_header(name):
            raise ProtocolError(
                "reserved_header", f"header {name!r} is controlled by the host"
            )
        value = str(raw_value)
        if contains_unsafe_char(value):
            raise ProtocolError(
                "unsafe_header_value", f"header {name!r} contains control characters"
            )
        out[name] = value
    return out


def validate_session_id(value: str) -> str:
    if not isinstance(value, str) or not SESSION_ID_RE.match(value):
        raise ProtocolError(
            "invalid_session_id",
            f"session id must match {SESSION_ID_RE.pattern} (got {value!r})",
        )
    return value


def is_valid_session_id(value: str) -> bool:
    return isinstance(value, str) and bool(SESSION_ID_RE.match(value))


def extract_session_id(payload: Any) -> str | None:
    """Find a session id in a dict (``session_id``/``sessionId``) or JSON text."""
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    if isinstance(payload, Mapping):
        for key in ("session_id", "sessionId", "deepcode_session_id"):
            value = payload.get(key)
            if isinstance(value, str) and is_valid_session_id(value):
                return value
    return None


def extract_method(message: Any) -> str:
    if isinstance(message, (bytes, bytearray)):
        message = message.decode("utf-8", errors="replace")
    if isinstance(message, str):
        try:
            message = json.loads(message)
        except json.JSONDecodeError:
            return ""
    if isinstance(message, Mapping):
        method = message.get("method")
        return method if isinstance(method, str) else ""
    return ""


def is_streaming_method(method: str) -> bool:
    return method.endswith(Methods.MESSAGE_SUFFIX.value) or method in (
        Methods.MESSAGE.value,
        Methods.SESSION_READY.value,
    )


def is_signal_method(method: str) -> bool:
    return method.startswith(Methods.SIGNAL_PREFIX.value)


def is_supported_signal(method: str) -> bool:
    return method in (
        Methods.SIGNAL_CANCEL.value,
        Methods.SIGNAL_PAUSE.value,
        Methods.SIGNAL_RESUME.value,
    )


@dataclass(frozen=True, slots=True)
class ProtocolNegotiation:
    requested: str
    selected: str
    legacy: bool
    reason: str
    supported: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested,
            "selected": self.selected,
            "legacy": self.legacy,
            "reason": self.reason,
            "supported": list(self.supported),
        }


def negotiate_protocol(
    requested: str | None,
    *,
    supported: tuple[str, ...] = DEFAULT_SUPPORTED_VERSIONS,
    allow_legacy: bool = True,
) -> ProtocolNegotiation:
    """Select a protocol version; never silently downgrades without a reason."""
    if not supported:
        raise ProtocolError("no_versions", "supported version list is empty")
    preferred = supported[0]
    if requested is None or requested == "":
        return ProtocolNegotiation("", preferred, False, "default", supported)
    if requested in supported:
        legacy = requested != preferred
        return ProtocolNegotiation(
            requested, requested, legacy, "legacy" if legacy else "negotiated",
            supported,
        )
    if allow_legacy:
        fallback = supported[-1]
        return ProtocolNegotiation(
            requested, fallback, True, "unsupported_fallback", supported
        )
    raise ProtocolError(
        "unsupported_version",
        f"requested {requested!r}; supported: {', '.join(supported)}",
    )


def make_jsonrpc_request(method: str, params: Mapping[str, Any] | None = None, *, request_id: int | str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "method": method}
    if request_id is not None:
        body["id"] = request_id
    if params is not None:
        body["params"] = dict(params)
    return body


__all__ = [
    "DEFAULT_SUPPORTED_VERSIONS",
    "DEEPCODE_PROTOCOL_VERSION",
    "JSONRPC_VERSION",
    "RESERVED_HEADERS",
    "STATELESS_CAPABILITY",
    "STATELESS_MCP_VERSION",
    "Methods",
    "ProtocolError",
    "ProtocolHeaders",
    "ProtocolNegotiation",
    "RequestParams",
    "bearer_token",
    "contains_unsafe_char",
    "extract_method",
    "extract_session_id",
    "is_reserved_header",
    "is_signal_method",
    "is_streaming_method",
    "is_supported_signal",
    "is_valid_session_id",
    "make_jsonrpc_request",
    "negotiate_protocol",
    "sanitize_for_message",
    "sanitize_header_value",
    "validate_headers",
    "validate_session_id",
]
