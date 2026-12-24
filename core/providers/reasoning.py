"""Provider-neutral reasoning capabilities and effort resolution.

The rest of DeepCode deals in semantic effort names.  Provider adapters own
the final wire representation; UI and Session code must not grow model-name
conditionals of their own.
"""

from __future__ import annotations

from core.providers.reasoning_types import (
    ModelReasoningCapabilities,
    normalize_reasoning_effort,
)

from dataclasses import dataclass
from typing import Any, Iterable



# Stable internal keys stored in canonical Session metadata.  They are never
# exposed as conversation content; each adapter rehydrates only its own key.
OPENROUTER_REASONING_DETAILS = "openrouterReasoningDetails"
OPENAI_RESPONSE_REASONING_ITEMS = "openaiResponseReasoningItems"
ANTHROPIC_THINKING_BLOCKS = "anthropicThinkingBlocks"






def declared_reasoning_capabilities(
    efforts: list[str] | bool | None,
    fallback: ModelReasoningCapabilities | None,
) -> ModelReasoningCapabilities | None:
    """Resolve the same manual capability declaration for catalog and execution."""
    if efforts is None:
        return fallback
    if efforts is False:
        return ModelReasoningCapabilities()
    levels = tuple(
        dict.fromkeys(level.strip().lower() for level in efforts if level.strip())
    )
    return ModelReasoningCapabilities(
        supported_efforts=tuple(level for level in levels if level != "off"),
        default_enabled=True,
        mandatory="off" not in levels,
    )


def resolve_reasoning_effort(
    *,
    requested: str | None,
    configured: str | None,
    capabilities: ModelReasoningCapabilities | None,
) -> str | None:
    """Resolve a Session choice into the immutable Turn effort.

    ``requested`` is the explicit Session selection.  ``None`` inherits the
    configuration default; ``auto`` deliberately bypasses that default and
    lets the provider/model choose.  Invalid explicit values fail loudly,
    while a stale global default safely falls back to the model default.
    """

    explicit = normalize_reasoning_effort(requested)
    inherited = requested is None
    candidate = normalize_reasoning_effort(configured) if inherited else explicit

    if candidate in {None, "auto"}:
        return None
    if candidate == "none":
        if capabilities is not None and capabilities.mandatory:
            if inherited:
                return capabilities.default_effort
            raise ValueError("reasoning cannot be disabled for this model")
        return "none"

    if capabilities is None or not capabilities.supported_efforts:
        return candidate
    if candidate in capabilities.supported_efforts:
        return candidate
    if inherited:
        return capabilities.default_effort if capabilities.default_enabled else None
    supported = ", ".join(capabilities.supported_efforts)
    raise ValueError(
        f"reasoning effort '{candidate}' is not supported; choose: {supported}"
    )


#: Parameter names a remote catalog uses to advertise a reasoning control.
_REASONING_PARAMETERS = frozenset(
    {"reasoning", "reasoning_effort", "include_reasoning", "thinking"}
)


def infer_reasoning_capabilities(
    model_id: str,
    *,
    provider_name: str | None = None,
    supported_parameters: Iterable[str] = (),
) -> ModelReasoningCapabilities | None:
    """Resolve the reasoning controls a model advertises, offline.

    Two ordered sources, no model-name conditionals:

    1. The model catalog (:mod:`core.providers.catalog`), whose
       normalize → snapshot → seed → family cascade already answers "what is
       this model" for context window and pricing. An unseen ``deepseek-r2``
       inherits the ``deepseek-r`` family row here exactly as it does there.
    2. ``supported_parameters`` published by a remote catalog, which proves a
       reasoning control exists even when the model is absent from the seed.
       No named levels come with it, so the surface is Auto/Off.

    Returns ``None`` when neither source knows of a reasoning mode. Callers
    treat that as "no thinking controls", so guessing here would put dead
    options in the product; a missing model belongs in the seed table, not in
    a branch added to this function.
    """

    # Imported lazily: the catalog imports this module for ``ModelInfo``.
    from core.providers.catalog import resolve_model_info

    known = resolve_model_info(model_id).reasoning
    if known is not None:
        return known

    parameters = {str(item).strip().lower() for item in supported_parameters}
    if parameters & _REASONING_PARAMETERS:
        provider = (provider_name or "").strip().lower()
        return ModelReasoningCapabilities(supports_summary=provider != "anthropic")
    return None






__all__ = [
    "ANTHROPIC_THINKING_BLOCKS",
    "ModelReasoningCapabilities",
    "OPENAI_RESPONSE_REASONING_ITEMS",
    "OPENROUTER_REASONING_DETAILS",
    "infer_reasoning_capabilities",
    "normalize_reasoning_effort",
    "resolve_reasoning_effort",
]
