"""DeepCode runtime configuration (layered JSON, home base + project override).

This module is the single source of truth for DeepCode's runtime settings:
provider keys, phase-specific models, MCP servers, workspace, document
segmentation, and logger options, all in ``deepcode_config.json``.

Resolution mirrors Codex / Claude Code so ``deepcode`` runs in *any* directory:
a user-level base at ``deepcode_home()`` (``$DEEPCODE_HOME`` or ``~/.deepcode``,
cwd-independent — this is where provider keys live) is deep-merged with an
optional project-level file walked up from the cwd, which overrides the base
key by key. An explicit ``config_path`` bypasses the layering.

The schema mirrors ``nanobot.config.schema`` (camelCase keys, Pydantic
``BaseModel`` per section) and is extended with DeepCode-specific blocks
(``workspace``, ``documentSegmentation``, ``logger``, ``llmLogger``).

Public API:

- :class:`DeepCodeConfig` – parsed configuration object
- :class:`AgentDefaults`, :class:`AgentPhase`, :class:`ProviderConfig`,
  :class:`ToolsConfig`, :class:`WorkspaceConfig`,
  :class:`DocumentSegmentationConfig`, :class:`LoggerConfig`,
  :class:`DictationConfig`, :class:`LLMLoggerConfig` – sub-models
- :func:`load_config` – read JSON and resolve ``${ENV_VAR}`` references
- :func:`make_llm_provider` – build the right
  :class:`core.providers.base.LLMProvider` for a workflow phase
"""

from __future__ import annotations


def _config_attr(name: str):
    """Resolve a config helper through ``core.config`` so monkeypatches apply."""
    import sys

    mod = sys.modules.get("core.config")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return globals()[name]

try:
    from .config_common import (
        ConfigError,
        DeepCodeConfig,
        ProviderConfig,
        ResolvedAgentSettings,
        _LAYER_VALUE_PREVIEW_CHARS,
        _SENSITIVE_CONFIG_SEGMENT,
        _deep_merge,
        _load_raw,
        _resolve_env_refs,
        _validated,
        home_config_path,
        project_config_path,
    )
except ImportError:
    from config import (
        ConfigError,
        DeepCodeConfig,
        ProviderConfig,
        ResolvedAgentSettings,
        _LAYER_VALUE_PREVIEW_CHARS,
        _SENSITIVE_CONFIG_SEGMENT,
        _deep_merge,
        _load_raw,
        _resolve_env_refs,
        _validated,
        home_config_path,
        project_config_path,
    )

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from loguru import logger
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)
from pydantic.alias_generators import to_camel
from pydantic_settings import BaseSettings
from core.mcp_config_types import MCPServerConfig
from core.keyring import keyring_get  # P0-3: env → .env → OS keyring fallback
from core.mcp.models import McpServerDefinition
from core.providers.base import GenerationSettings, LLMProvider
from core.providers.catalog import resolve_generation_max_tokens
from core.providers.egress import (
    WARN,
    describe_denial,
    evaluate_provider_egress,
    resolve_egress_policy,
)
from core.providers.protocol_config import (
    ProviderCompat,
    ProviderProtocol,
    protocol_adapter,
)
from core.providers.registry import (
    PROVIDERS,
    ProviderSpec,
    find_by_name,
)
from core.config_project_layer import (
    _project_runtime_layer,
    collect_unknown_project_keys,
    project_config_warnings,
    split_project_security,
)


def effective_config_layers(
    workspace: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Every configured leaf with the layer that supplied it — the answer to
    "why is my setting not taking effect?".

    The dsh ``--dump-config`` counterpart for DeepCode's two-layer model:
    each row names the dotted path, the winning layer (``project`` overrides
    ``user``, mirroring :func:`load_config_for_workspace` exactly — including
    the project-layer provider sanitization), and a credential-safe preview
    of the effective value. Consumed by the diagnostics snapshot, so the
    Desktop diagnostics page and its exported report carry it.
    """
    base = _load_raw(_config_attr("home_config_path")())
    project: dict[str, Any] = {}
    if workspace is not None:
        project = _project_runtime_layer(
            _load_raw(_config_attr("project_config_path")(workspace)), base=base
        )
    merged = _deep_merge(base, project)

    def leaf_paths(tree: Any, prefix: str = "") -> set[str]:
        if not isinstance(tree, dict) or not tree:
            return {prefix} if prefix else set()
        paths: set[str] = set()
        for key, value in tree.items():
            if key == "$comment":
                continue
            paths |= leaf_paths(value, f"{prefix}.{key}" if prefix else str(key))
        return paths

    project_paths = leaf_paths(project)

    def render(path: str, value: Any) -> str:
        if any(
            _SENSITIVE_CONFIG_SEGMENT.search(segment) for segment in path.split(".")
        ):
            return "••• (set)"
        if isinstance(value, dict):
            return f"({len(value)} entries)"
        if isinstance(value, list):
            return f"({len(value)} items)"
        text = json.dumps(value, ensure_ascii=False, default=str)
        if len(text) > _LAYER_VALUE_PREVIEW_CHARS:
            return text[:_LAYER_VALUE_PREVIEW_CHARS] + "…"
        return text

    rows: list[dict[str, Any]] = []

    def walk(tree: Any, prefix: str = "") -> None:
        if not isinstance(tree, dict) or not tree:
            rows.append(
                {
                    "path": prefix,
                    "source": "project" if prefix in project_paths else "user",
                    "value": render(prefix, tree),
                }
            )
            return
        for key, value in sorted(tree.items()):
            if key == "$comment":
                continue
            walk(value, f"{prefix}.{key}" if prefix else str(key))

    walk(merged)
    return rows


def load_config_for_workspace(workspace: str | Path) -> DeepCodeConfig:
    """Load the user base plus the project layer for an explicit workspace.

    This is the desktop-safe counterpart to :func:`load_config`: it preserves
    the CLI's cwd-based behavior while allowing one App Server process to host
    Sessions from unrelated directories without global ``os.chdir()`` calls.
    """

    sources = [_config_attr("home_config_path")(), _config_attr("project_config_path")(workspace)]
    base = _load_raw(sources[0])
    project = _project_runtime_layer(_load_raw(sources[1]), base=base)
    from core.config_overlay import apply_env_overlay

    merged = apply_env_overlay(_deep_merge(base, project))
    return _validated(_resolve_env_refs(merged), sources)


def _resolve_spec_for_phase(
    config: DeepCodeConfig,
    phase: str,
    *,
    provider_override: str | None,
    model_override: str | None,
) -> tuple[ProviderConfig | None, ProviderSpec | None, str, ResolvedAgentSettings]:
    """Pick the provider config + registry spec + chosen model for a phase."""
    settings = config.resolve_phase(phase)
    chosen_model = (model_override or settings.model or "").strip()
    if not chosen_model:
        raise ConfigError(f"No model configured for phase '{phase}'")

    forced = (provider_override or settings.provider or "auto").lower()
    if forced != "auto":
        spec = find_by_name(forced)
        if spec is None:
            raise ValueError(
                f"Provider '{forced}' (phase '{phase}') is not registered in core.providers.registry"
            )
        p = getattr(config.providers, spec.name, None)
        return p, spec, chosen_model, settings

    matched_cfg, matched_name = config._match_provider(chosen_model)
    spec = find_by_name(matched_name) if matched_name else None
    return matched_cfg, spec, chosen_model, settings


def enforce_provider_egress(
    config: DeepCodeConfig,
    spec: ProviderSpec,
    api_base: str | None,
    *,
    phase: str,
) -> None:
    """Apply the model-egress policy to one resolved provider endpoint (P0-1).

    Called exactly once per provider construction, so it must stay cheap: the
    decision is a string comparison, not a request-time cost. Policy lives in
    ``providers.egress`` and the ``DEEPCODE_EGRESS_*`` env vars; see
    :class:`EgressPolicyConfig`.

    ``enforce`` raises :class:`ConfigError` (the convention of this module for
    user-fixable configuration problems, and still a ``ValueError`` for legacy
    handlers). ``warn`` logs the same message and continues, which is what lets
    an operator measure a live setup before turning the gate on.
    """

    policy = resolve_egress_policy(config)
    endpoint_class = spec.resolve_endpoint_class(api_base)
    decision = evaluate_provider_egress(
        api_base,
        endpoint_class=endpoint_class,
        allowed_domains=policy.allowed_domains,
        blocked_domains=policy.blocked_domains,
    )
    if decision.allowed:
        logger.trace(
            "Model egress ok: provider={} host={} endpoint_class={}",
            spec.name,
            decision.host,
            decision.endpoint_class,
        )
        return

    message = describe_denial(
        provider=spec.name,
        phase=phase,
        decision=decision,
        policy=policy,
        api_base=api_base,
    )
    if policy.mode == WARN:
        logger.warning(message)
        return
    raise ConfigError(message)


def make_llm_provider(
    config: DeepCodeConfig,
    *,
    phase: str = "default",
    model: str | None = None,
    provider_name: str | None = None,
) -> LLMProvider:
    """Instantiate the right :class:`LLMProvider` for the requested phase.

    Provider resolution mirrors nanobot's ``_make_provider``: the matched
    :class:`~core.providers.registry.ProviderSpec` decides which backend
    (``openai_compat``, ``anthropic``, ...) is instantiated. ``GenerationSettings``
    are derived from the resolved phase settings.

    The resolved endpoint passes the model-egress policy once, here — as it
    does in ``ConnectionResolver.build_provider``, the other construction
    point — so gating construction covers every backend without teaching each
    SDK client about policy.
    """
    provider_cfg, spec, chosen_model, settings = _resolve_spec_for_phase(
        config, phase, provider_override=provider_name, model_override=model
    )
    if spec is None:
        raise ConfigError(
            f"Could not match a provider for model '{chosen_model}' (phase '{phase}'). "
            "Set agents.defaults.provider or fill in the matching providers.<name>.apiKey."
        )

    protocol = provider_cfg.protocol if provider_cfg else "auto"
    backend = protocol_adapter(protocol, spec.backend)
    api_key = provider_cfg.api_key if provider_cfg else None
    api_base = provider_cfg.api_base if provider_cfg else None
    extra_headers = provider_cfg.extra_headers if provider_cfg else None

    auth_mode = provider_cfg.auth if provider_cfg else "api_key"
    if auth_mode == "none" and backend == "anthropic":
        raise ConfigError("Anthropic Messages requires an API key")
    needs_key = auth_mode != "none" and not (
        spec.is_oauth or spec.is_local or spec.is_direct
    )
    if needs_key and not api_key:
        raise ConfigError(
            f"Provider '{spec.name}' (phase '{phase}') requires providers.{spec.name}.apiKey "
            "in deepcode_config.json"
        )

    effective_base = api_base or spec.default_api_base or None
    # P0-1: one egress decision per provider construction. Placed after
    # `effective_base` so the spec's own default endpoint is judged too.
    enforce_provider_egress(config, spec, effective_base, phase=phase)

    from core.providers.factory import build_provider

    try:
        provider = build_provider(
            adapter=backend,
            api_key=api_key,
            api_base=effective_base,
            default_model=chosen_model,
            extra_headers=extra_headers,
            spec=spec,
            protocol=protocol,
            compat=provider_cfg.compat if provider_cfg else None,
            auth_mode=auth_mode,
        )
    except ValueError as exc:
        raise ValueError(
            f"Unsupported provider backend '{backend}' for spec '{spec.name}'"
        ) from exc

    provider.generation = GenerationSettings(
        temperature=settings.temperature,
        max_tokens=resolve_generation_max_tokens(settings.max_tokens, chosen_model),
        reasoning_effort=settings.reasoning_effort,
    )
    return provider
