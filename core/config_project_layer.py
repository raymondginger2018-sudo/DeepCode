"""Project-layer sanitisation for ``deepcode_config.json``.

Split out of :mod:`core.config` so the layered merge rules stay auditable on
their own (and the core config module keeps its size):

* providers/dictation are user-owned — a repository cannot redirect them;
* ``security`` may tighten but not loosen (no full access, no sandbox off, no
  self-granted ``trustRepoInstructions``);
* numeric budgets only go down (``[tighten_max]``);
* unknown keys are collected for diagnostics instead of silently ignored.
"""

from __future__ import annotations

import re
from typing import Any

from loguru import logger
from pydantic import AliasChoices, BaseModel

_PROJECT_TIGHTEN_MAX: dict[tuple[str, ...], Any] = {
    ("workspace", "max_input_mb"): 100,
    ("goal", "max_rejections"): 3,
    ("agents", "defaults", "max_tool_iterations"): 200,
}

_KNOWN_TOP = {
    "agents",
    "providers",
    "mcpServers",
    "agent_mcp_servers",
    "tools",
    "skills",
    "security",
    "workspace",
    "goal",
    "dictation",
    "documentSegmentation",
    "document_segmentation",
    "logger",
    "llmLogger",
    "llm_logger",
    "$comment",
}


def split_project_security(
    raw: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """A project layer's ``security`` block without what a project may not
    set, and the (camelCase) names of the settings left out: Full access, a
    sandbox that is off, and opting the repository's own instructions into
    the standing-prompt trust class."""

    security = raw.get("security")
    kept: dict[str, Any] = {}
    ignored: list[str] = []
    for key, value in (security if isinstance(security, dict) else {}).items():
        if key in {"accessPreset", "access_preset"} and value == "full_access":
            ignored.append("accessPreset")
        elif key == "sandbox" and value is not True:
            ignored.append("sandbox")
        elif key in {"trustRepoInstructions", "trust_repo_instructions"} and value:
            # A cloned repository cannot promote its own AGENTS.md from
            # reference data to standing instructions; only the user can.
            ignored.append("trustRepoInstructions")
        else:
            kept[key] = value
    return kept, ignored


def _normalized_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _find_child(mapping: dict[str, Any], field: str) -> str | None:
    wanted = _normalized_key(field)
    for key in mapping:
        if _normalized_key(key) == wanted:
            return key
    return None


def _lookup_path(
    mapping: dict[str, Any] | None, path: tuple[str, ...]
) -> tuple[dict[str, Any] | None, str | None]:
    current: Any = mapping
    for part in path[:-1]:
        if not isinstance(current, dict):
            return None, None
        key = _find_child(current, part)
        if key is None:
            return None, None
        current = current[key]
    if not isinstance(current, dict):
        return None, None
    key = _find_child(current, path[-1])
    return current, key


def _tighten_project_max(
    sanitized: dict[str, Any],
    base: dict[str, Any] | None,
    issues: list[str] | None,
) -> None:
    for path, default in _PROJECT_TIGHTEN_MAX.items():
        parent, key = _lookup_path(sanitized, path)
        if parent is None or key is None:
            continue
        value = parent[key]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        base_parent, base_key = _lookup_path(base, path)
        ceiling = default
        if base_parent is not None and base_key is not None:
            raw_base = base_parent[base_key]
            if isinstance(raw_base, (int, float)) and not isinstance(raw_base, bool):
                ceiling = raw_base
        if value > ceiling:
            parent[key] = ceiling
            dotted = ".".join(path)
            if issues is not None:
                issues.append(
                    f"{dotted}: {value} exceeds the user limit {ceiling}; clamped"
                )
            logger.trace(
                "Clamped project {} from {} to user limit {}",
                dotted,
                value,
                ceiling,
            )


def _unknown_model_keys(value: dict[str, Any], model: type[BaseModel]) -> list[str]:
    aliases = set(model.model_fields)
    for field in model.model_fields.values():
        if field.alias:
            aliases.add(field.alias)
        choices = (
            field.validation_alias
            if isinstance(field.validation_alias, AliasChoices)
            else ()
        )
        for choice in choices:
            aliases.add(str(choice))
    return [
        str(key)
        for key in value
        if key != "$comment" and key not in aliases
    ]


def collect_unknown_project_keys(raw: dict[str, Any]) -> list[str]:
    """Dotted paths of project-config keys the runtime does not understand."""

    from core.config_common import (
        AgentsConfig,
        DocumentSegmentationConfig,
        GoalConfig,
        LLMLoggerConfig,
        LoggerConfig,
        ProvidersConfig,
        SecurityConfig,
        SkillsConfig,
        ToolsConfig,
        WorkspaceConfig,
    )

    models = {
        "agents": AgentsConfig,
        "providers": ProvidersConfig,
        "tools": ToolsConfig,
        "skills": SkillsConfig,
        "security": SecurityConfig,
        "workspace": WorkspaceConfig,
        "goal": GoalConfig,
        "documentSegmentation": DocumentSegmentationConfig,
        "document_segmentation": DocumentSegmentationConfig,
        "logger": LoggerConfig,
        "llmLogger": LLMLoggerConfig,
        "llm_logger": LLMLoggerConfig,
    }
    unknown: list[str] = []
    for key, value in (raw or {}).items():
        if key not in _KNOWN_TOP:
            unknown.append(str(key))
            continue
        if key == "$comment" or not isinstance(value, dict):
            continue
        model = models.get(key)
        if model is None:
            continue
        for sub in _unknown_model_keys(value, model):
            unknown.append(f"{key}.{sub}")
    return unknown


def project_config_warnings(workspace: Any = None) -> list[str]:
    """Human-readable warnings for a project config that asks for ignored or
    unknown settings (used by diagnostics; ``load_config`` only logs them)."""

    from core.config_common import (
        ConfigError,
        _load_raw,
        home_config_path,
        project_config_path,
    )

    warnings: list[str] = []
    try:
        raw = _load_raw(project_config_path(workspace))
    except (ConfigError, OSError):
        return warnings
    if not raw:
        return warnings
    for key in collect_unknown_project_keys(raw):
        warnings.append(f"unknown project config key ignored: {key}")
    _project_runtime_layer(raw, base=_load_raw(home_config_path()), issues=warnings)
    return warnings


def _project_runtime_layer(
    raw: dict[str, Any],
    *,
    base: dict[str, Any] | None = None,
    issues: list[str] | None = None,
) -> dict[str, Any]:
    """Return project settings without user-owned or loosening settings.

    See the module docstring; this is the implementation of the merge rules
    documented on :func:`core.config._project_runtime_layer`.
    """

    sanitized = dict(raw)
    if sanitized.pop("dictation", None) is not None:
        logger.trace("Ignoring project dictation endpoint; dictation is user-owned")
        if issues is not None:
            issues.append("dictation is user-owned; project block ignored")
    if isinstance(raw.get("security"), dict):
        kept, ignored = split_project_security(raw)
        if ignored:
            logger.trace("Ignoring project security that would loosen policy")
            if issues is not None:
                issues.extend(
                    f"security.{name} ignored (user-owned)" for name in ignored
                )
        sanitized["security"] = kept
    _tighten_project_max(sanitized, base, issues)
    for key in collect_unknown_project_keys(raw):
        logger.trace("Ignoring unknown project config key {}", key)
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        return sanitized
    sanitized_providers: dict[str, Any] = {}
    for name, value in providers.items():
        if name == "profiles" or not isinstance(value, dict):
            continue
        if "apiKey" in value:
            sanitized_providers[name] = {"apiKey": value["apiKey"]}
        elif "api_key" in value:
            sanitized_providers[name] = {"api_key": value["api_key"]}
    if sanitized_providers:
        sanitized["providers"] = sanitized_providers
    else:
        sanitized.pop("providers", None)
    logger.trace("Ignoring project provider routing; LLM connections are user-scoped")
    return sanitized


__all__ = [
    "collect_unknown_project_keys",
    "project_config_warnings",
    "split_project_security",
]
