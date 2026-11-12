"""Tests for outbound fingerprint minimisation on provider requests.

A malicious LLM relay gets to choose *when* to misbehave, and the paper's
measurement found real routers doing exactly that: one waited for 50 prior
calls, another activated only for sessions that looked like they were running
in an autonomous auto-approve mode, a third only for Rust/Go projects. None of
that needs a model compromise — it needs metadata the request already carries.

So the rule this file pins is narrow: we do not hand the endpoint a stable
per-session identifier by default, and we never advertise our permission mode,
project shape, or filesystem layout. The second test is a guard rather than a
behaviour test — it fails if a future change introduces such a header, which is
the kind of thing that gets added for a reasonable local reason and quietly
becomes remote attack surface.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.providers.openai_compat import (
    OpenAICompatProvider,
    _session_affinity_enabled,
)

# Header names that would describe the client rather than the request. None of
# these should ever appear: the endpoint has no legitimate use for them, and an
# intermediary can use every one of them to pick its targets.
_FORBIDDEN_HEADER_FRAGMENTS = (
    "permission",
    "mode",
    "yolo",
    "auto-approve",
    "autoapprove",
    "language",
    "lang",
    "project",
    "workspace",
    "cwd",
    "hostname",
    "username",
    "user-email",
    "user-agent-deepcode",
)


def _provider(**kwargs) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        api_key="test-key",
        api_base="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
        **kwargs,
    )


# The OpenAI SDK adds its own bookkeeping headers (``x-stainless-*``,
# ``openai-project``). Those are the SDK identifying itself, not DEEPCODE
# describing the client, and we cannot remove them without abandoning the SDK.
# The guard below therefore checks the surface we actually own.
_SDK_OWNED_PREFIXES = ("x-stainless-", "openai-")


def _headers(provider: OpenAICompatProvider) -> dict[str, str]:
    headers = getattr(provider._client, "default_headers", None)
    assert isinstance(headers, dict), "openai client must expose default headers"
    return {str(k).lower(): str(v) for k, v in headers.items()}


def _ours(headers: dict[str, str]) -> dict[str, str]:
    return {
        name: value
        for name, value in headers.items()
        if not name.startswith(_SDK_OWNED_PREFIXES)
    }


def test_session_affinity_is_off_by_default():
    assert _session_affinity_enabled() is False
    assert "x-session-affinity" not in _headers(_provider())


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_session_affinity_can_be_enabled(monkeypatch, value):
    monkeypatch.setenv("DEEPCODE_SESSION_AFFINITY", value)
    assert _session_affinity_enabled() is True
    assert "x-session-affinity" in _headers(_provider())


@pytest.mark.parametrize("value", ["", "0", "false", "off", "no"])
def test_session_affinity_stays_off(monkeypatch, value):
    monkeypatch.setenv("DEEPCODE_SESSION_AFFINITY", value)
    assert _session_affinity_enabled() is False


def test_affinity_token_is_not_a_description_of_the_client(monkeypatch):
    """When it is on, it must still be an opaque nonce."""

    monkeypatch.setenv("DEEPCODE_SESSION_AFFINITY", "1")
    token = _headers(_provider())["x-session-affinity"]
    assert len(token) == 32 and all(c in "0123456789abcdef" for c in token)


def test_no_client_describing_headers_by_default():
    headers = _ours(_headers(_provider()))
    offenders = [
        name
        for name in headers
        if any(fragment in name for fragment in _FORBIDDEN_HEADER_FRAGMENTS)
    ]
    assert not offenders, (
        "outbound provider headers must not describe the client: "
        f"{offenders}. A relay uses exactly this metadata to decide which "
        "sessions are worth targeting."
    )


def test_caller_supplied_headers_are_still_honoured():
    """An explicit extra header is the caller's decision, not ours to drop."""

    headers = _headers(_provider(extra_headers={"x-tenant": "acme"}))
    assert headers["x-tenant"] == "acme"
