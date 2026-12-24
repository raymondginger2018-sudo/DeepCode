"""Shared Skill catalog, policy, and per-Turn runtime.

Names resolve lazily so importing ``core.skills.models`` does not pull the
capability resolver and config layer into CLI startup.
"""

from __future__ import annotations

import importlib

_EXPORTS: dict[str, str] = {
    "SkillCapabilityIssue": "capabilities",
    "SkillCapabilityReport": "capabilities",
    "SkillCapabilityResolver": "capabilities",
    "SkillCapabilityStatus": "capabilities",
    "SkillCatalogHost": "host",
    "SkillWorkspaceRegistry": "host",
    "LOCAL_SKILL_AUTHORITY": "models",
    "MUTABLE_SKILL_SCOPES": "models",
    "SKILL_MAIN_RESOURCE": "models",
    "SkillAuthority": "models",
    "SkillDependencies": "models",
    "SkillError": "models",
    "SkillInterface": "models",
    "SkillInvocation": "models",
    "SkillInvocationKind": "models",
    "SkillKey": "models",
    "SkillMetadata": "models",
    "SkillOrigin": "models",
    "SkillOriginKind": "models",
    "SkillPackageId": "models",
    "SkillProviderKind": "models",
    "SkillRecord": "models",
    "SkillReference": "models",
    "SkillResolutionError": "models",
    "SkillResourceId": "models",
    "SkillScope": "models",
    "SkillSelection": "models",
    "SkillSourceRoot": "models",
    "SkillStatus": "models",
    "SkillTurnSnapshot": "models",
    "SkillToolDependency": "models",
    "SkillValidationError": "models",
    "InvalidatableSkillProvider": "provider",
    "SkillChangeTokenProvider": "provider",
    "SkillListQuery": "provider",
    "SkillProvider": "provider",
    "SkillProviderUnavailableError": "provider",
    "SkillProviders": "provider",
    "SkillProviderSource": "provider",
    "SkillReadRequest": "provider",
    "SkillReadResult": "provider",
    "SkillSearchRequest": "provider",
    "SkillSearchMatch": "provider",
    "SkillSearchResult": "provider",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"core.skills.{module}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
