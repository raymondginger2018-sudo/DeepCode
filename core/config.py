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

from .config_common import ConfigError, DeepCodeConfig, ProviderConfig, ResolvedAgentSettings, _LAYER_VALUE_PREVIEW_CHARS, _SENSITIVE_CONFIG_SEGMENT, _deep_merge, _load_raw, _resolve_env_refs, _validated, home_config_path, project_config_path, AgentPhase, AgentsConfig, DictationConfig, DocumentSegmentationConfig, GoalConfig, LLMLoggerConfig, LoggerConfig, ProvidersConfig, SecurityConfig, SkillsConfig, ToolsConfig, WorkspaceConfig, _Base, _DEFAULT_CONFIG_FILENAME, _ENV_REF_PATTERN, _resolve_workspace_path, credential_variables, deepcode_home, AgentDefaults, ConnectionProfileConfig, DEEPCODE_HOME_ENV, EgressPolicyConfig, LoggerGlobalFile, LoggerLLMSink, LoggerPathSettings, LoggerTaskFile, MCPServerSchema, default_config_path, ManualModelConfig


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

from core.agent_runtime.tools.mcp import MCPServerConfig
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

# Env var that relocates the user-level config base (cf. Codex's CODEX_HOME).


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# agents
# ---------------------------------------------------------------------------










# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------












# ---------------------------------------------------------------------------
# tools / MCP
# ---------------------------------------------------------------------------






# ---------------------------------------------------------------------------
# skills
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# DeepCode-specific
# ---------------------------------------------------------------------------
























# ---------------------------------------------------------------------------
# root
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------




















from core.config_project_layer import (
    _project_runtime_layer,
    collect_unknown_project_keys,
    project_config_warnings,
    split_project_security,
)






def load_config(config_path: str | Path | None = None) -> DeepCodeConfig:
    """Load and parse ``deepcode_config.json``.

    With an explicit ``config_path`` that single file is used. Otherwise the
    config is layered like Codex / Claude Code: the user-level base at
    ``deepcode_home()/deepcode_config.json`` (always readable, so ``deepcode``
    works in any directory) with a project-level file — walked up from the cwd
    — deep-merged on top (project overrides the base, key by key). When neither
    exists, defaults are returned so the process still boots for diagnostics.
    """
    if config_path is not None:
        sources = [Path(config_path).expanduser().resolve()]
        raw = _load_raw(sources[0])
    else:
        sources = [home_config_path(), default_config_path()]
        base = _load_raw(sources[0])  # user-level, cwd-independent
        project = _project_runtime_layer(_load_raw(sources[1]), base=base)  # cwd-scoped
        raw = _deep_merge(base, project)

    from core.config_overlay import apply_env_overlay

    raw = apply_env_overlay(raw)
    return _validated(_resolve_env_refs(raw), sources)


# Any config path segment matching this marks its whole subtree as
# credential-bearing: the value is reported as present, never echoed.
# ``env``/``headers``/``proxy`` are included wholesale because their VALUES
# routinely embed credentials (user:pass@ proxy URLs, Authorization headers)
# even when the key name looks harmless.







# ---------------------------------------------------------------------------
# Provider construction
# ---------------------------------------------------------------------------








__all__ = [
    "DEEPCODE_HOME_ENV",
    "AgentDefaults",
    "AgentPhase",
    "AgentsConfig",
    "ConfigError",
    "ConnectionProfileConfig",
    "DeepCodeConfig",
    "DictationConfig",
    "DocumentSegmentationConfig",
    "EgressPolicyConfig",
    "LLMLoggerConfig",
    "LoggerConfig",
    "LoggerGlobalFile",
    "LoggerLLMSink",
    "LoggerPathSettings",
    "LoggerTaskFile",
    "MCPServerSchema",
    "ManualModelConfig",
    "McpServerDefinition",
    "ProviderConfig",
    "ProvidersConfig",
    "ResolvedAgentSettings",
    "ToolsConfig",
    "WorkspaceConfig",
    "collect_unknown_project_keys",
    "credential_variables",
    "deepcode_home",
    "default_config_path",
    "home_config_path",
    "load_config",
    "make_llm_provider",
    "project_config_warnings",
    "split_project_security",
]


from .config_part import effective_config_layers, load_config_for_workspace, _resolve_spec_for_phase, enforce_provider_egress, make_llm_provider
