"""Single construction point for concrete LLM provider clients."""

from __future__ import annotations

from typing import Any

from core.providers.base import LLMProvider


def build_provider(
    *,
    adapter: str,
    api_key: str | None,
    api_base: str | None,
    default_model: str,
    extra_headers: dict[str, str] | None = None,
    spec: Any | None = None,
    protocol: str = "auto",
    compat: Any | None = None,
    auth_mode: str = "api_key",
) -> LLMProvider:
    """Instantiate the provider backend for an already-resolved route."""

    if adapter == "anthropic":
        from core.providers.anthropic import AnthropicProvider

        return AnthropicProvider(
            api_key=api_key,
            api_base=api_base,
            default_model=default_model,
            extra_headers=extra_headers,
            compat=compat,
        )
    if adapter == "openai_compat":
        from core.providers.openai_compat import OpenAICompatProvider

        return OpenAICompatProvider(
            api_key=api_key,
            api_base=api_base,
            default_model=default_model,
            extra_headers=extra_headers,
            spec=spec,
            protocol=protocol,
            compat=compat,
            auth_mode=auth_mode,
        )
    raise ValueError(f"Unsupported provider adapter '{adapter}'")
