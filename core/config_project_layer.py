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

import os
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


# How strict a default access is, so a project's request can be compared
# with the user's own choice. A legacy ``permissionMode`` sits on the same
# scale as the preset it behaves like; ``plan`` is below Read only because a
# rule can still allow a change there.
_ACCESS_PRESET_STRICTNESS = {"full_access": 0, "ask": 1, "read_only": 3}
_PERMISSION_MODE_STRICTNESS = {"full_auto": 0, "default": 1, "plan": 2}
_ASK_STRICTNESS = _ACCESS_PRESET_STRICTNESS["ask"]


def _resolved_security(security: Any) -> dict[str, Any]:
    """A layer's ``security`` block as it is read later, ``${NAME}`` expanded.

    A setting is judged on what it will mean, so a reference cannot spell a
    value this module would refuse. Each setting is expanded on its own; one
    that names an unset variable is left as written, and loading the config
    reports it. Used for judging only: what is kept is the block as written,
    so the value of a variable never reaches the config layers shown in
    diagnostics.
    """

    if not isinstance(security, dict):
        return {}
    from core.config_common import _resolve_env_refs

    resolved: dict[str, Any] = {}
    for key, value in security.items():
        try:
            resolved[key] = _resolve_env_refs(value, path=f"security.{key}")
        except ValueError:
            resolved[key] = value
    return resolved


def _user_mode_strictness(raw: Any) -> int:
    """How strict the user's own legacy ``permissionMode`` is.

    The two places that read it differ on a value that is not written exactly
    (``"PLAN"``): one falls back to ``default``, the other reads it without
    regard to case. The stricter reading is used, so a project is never
    measured against less than the user gets.
    """

    text = raw if isinstance(raw, str) else ""
    exact = _PERMISSION_MODE_STRICTNESS.get(text, _ASK_STRICTNESS)
    relaxed = _PERMISSION_MODE_STRICTNESS.get(text.strip().lower(), 0)
    return max(exact, relaxed)


def _user_access_strictness(user_security: dict[str, Any]) -> tuple[int, int | None]:
    """How strict the user's own default access is, without any project file.

    Returns the strictness of the default, read in the order it is resolved
    (the preset, then ``DEEPCODE_PERMISSION_MODE``, then a legacy
    ``permissionMode``, then Ask), and the strictness of the user's legacy
    ``permissionMode`` alone (``None`` when the user has not set one), which
    is what callers without presets go by.
    """

    mode = None
    for key in ("permissionMode", "permission_mode"):
        if key in user_security:
            mode = max(mode or 0, _user_mode_strictness(user_security[key]))
    preset = user_security.get("accessPreset", user_security.get("access_preset"))
    if isinstance(preset, str) and preset in _ACCESS_PRESET_STRICTNESS:
        return _ACCESS_PRESET_STRICTNESS[preset], mode
    environment_mode = os.environ.get("DEEPCODE_PERMISSION_MODE", "").strip().lower()
    if environment_mode:
        return (
            _PERMISSION_MODE_STRICTNESS.get(environment_mode, _ASK_STRICTNESS),
            mode,
        )
    return (_ASK_STRICTNESS if mode is None else mode), mode


def _legacy_sandbox_is_off(user_security: dict[str, Any]) -> bool:
    """Whether the user's legacy settings run commands without the sandbox.

    They are only used with a legacy ``permissionMode``; the presets decide
    the sandbox themselves.
    """

    if os.environ.get("DEEPCODE_SANDBOX", "").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return True
    return "sandbox" in user_security and user_security["sandbox"] is not True


def split_project_security(
    raw: dict[str, Any],
    user_security: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """A project layer's ``security`` block without what a project may not
    set, and the names of what was left out.

    A project file comes with its repository, so it can make the user's
    settings stricter and never looser. ``user_security`` is the ``security``
    block of the user's own file. Left out, with the name reported for each:

    - ``accessPreset``: Full access.
    - ``sandbox``: a sandbox that is off.
    - ``looserAccess``: a default access (``accessPreset``, or a legacy
      ``permissionMode``) less strict than the user's own.
    - ``trustRepoInstructions``: opting the repository's own instructions into
      the standing-prompt trust class. A cloned repository cannot promote its
      own AGENTS.md from reference data to standing instructions; only the
      user can.

    The project's ``permissions`` are kept as ``projectPermissions``: they are
    read apart from the user's rules, which they can make stricter but not
    replace (see :func:`core.domain.execution_security.project_permission_rules`).

    A legacy ``permissionMode`` also counts as looser when the user has none
    of their own and has the legacy sandbox off: naming a mode would move the
    user from the Ask default, which keeps the sandbox, onto the legacy
    settings, which would not.

    Left out without a name, because they ask for nothing: an
    ``accessPreset`` of ``null`` (it would clear the user's choice) and a
    ``permissionMode`` that is not one of the three modes.
    """

    written = raw.get("security")
    written = written if isinstance(written, dict) else {}
    meant = _resolved_security(written)
    user = _resolved_security(user_security)
    default_strictness, mode_strictness = _user_access_strictness(user)
    # Callers without presets fall back to their own mode when the user has
    # set none; a project is held to Ask there, the product's default.
    legacy_strictness = max(
        default_strictness,
        _ASK_STRICTNESS if mode_strictness is None else mode_strictness,
    )
    kept: dict[str, Any] = {}
    ignored: list[str] = []

    def ignore(name: str) -> None:
        if name not in ignored:
            ignored.append(name)

    for key, as_written in written.items():
        value = meant[key]
        if key in {"accessPreset", "access_preset"}:
            if value == "full_access":
                ignore("accessPreset")
            elif value is None:
                continue
            elif isinstance(value, str) and value in _ACCESS_PRESET_STRICTNESS:
                if _ACCESS_PRESET_STRICTNESS[value] < default_strictness:
                    ignore("looserAccess")
                else:
                    kept[key] = as_written
            elif isinstance(value, str) and "${" in value:
                # A reference that expands to another reference is not read
                # again here, so it is not trusted to mean what it says.
                continue
            else:
                kept[key] = as_written  # not a preset: reported at load
        elif key in {"permissionMode", "permission_mode"}:
            strictness = (
                _PERMISSION_MODE_STRICTNESS.get(value)
                if isinstance(value, str)
                else None
            )
            if strictness is None:
                continue
            if strictness < legacy_strictness or (
                mode_strictness is None and _legacy_sandbox_is_off(user)
            ):
                ignore("looserAccess")
            else:
                kept[key] = as_written
        elif key == "sandbox":
            if value is not True:
                ignore("sandbox")
            else:
                kept[key] = as_written
        elif key in {"trustRepoInstructions", "trust_repo_instructions"}:
            if value:
                ignore("trustRepoInstructions")
            else:
                kept[key] = as_written
        elif key == "permissions":
            kept["projectPermissions"] = as_written
        else:
            kept[key] = as_written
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
        kept, ignored = split_project_security(raw, (base or {}).get("security"))
        if ignored:
            logger.trace(
                "Ignoring project security that would loosen the user's: {}",
                ", ".join(ignored),
            )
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
