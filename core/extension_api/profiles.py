"""Built-in execution profiles as data (Burp ``BuiltInConfigs`` pattern).

Profiles are plain JSON files shipped in ``data/profiles/*.json`` — speed,
depth, concurrency and noise trade-offs are data the operator can inspect
and override, not branches buried in code.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.extension_api.execution import Retention

PROFILE_ENV = "DEEPCODE_PROFILE"
_PROFILE_DIR = Path(__file__).resolve().parent / "data" / "profiles"
_ALLOWED_APPROVAL = frozenset({"auto", "prompt", "writes", "approve"})
_ALLOWED_RETENTION = frozenset(r.value for r in Retention)
_REQUIRED_KEYS = frozenset(
    {
        "name",
        "description",
        "approval_mode",
        "max_iterations",
        "parallelism",
        "request_timeout_s",
        "retention",
        "analysis",
    }
)


class ProfileError(ValueError):
    """A profile definition is malformed or a requested profile is missing."""


@dataclass(frozen=True, slots=True)
class AnalysisProfile:
    passive: bool = True
    active: bool = False
    deep: bool = False
    max_requests_per_endpoint: int = 10

    def to_dict(self) -> dict[str, Any]:
        return {
            "passive": self.passive,
            "active": self.active,
            "deep": self.deep,
            "max_requests_per_endpoint": self.max_requests_per_endpoint,
        }


@dataclass(frozen=True, slots=True)
class Profile:
    name: str
    description: str
    approval_mode: str
    max_iterations: int
    parallelism: int
    request_timeout_s: float
    retention: str
    analysis: AnalysisProfile
    telemetry: bool = True
    version: str = "1.0.0"
    tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "approval_mode": self.approval_mode,
            "max_iterations": self.max_iterations,
            "parallelism": self.parallelism,
            "request_timeout_s": self.request_timeout_s,
            "retention": self.retention,
            "analysis": self.analysis.to_dict(),
            "telemetry": self.telemetry,
            "version": self.version,
            "tags": list(self.tags),
        }


def _require_int(raw: Mapping[str, Any], key: str, *, minimum: int) -> int:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ProfileError(f"{key} must be an integer >= {minimum}")
    return value


def profile_from_dict(raw: Mapping[str, Any]) -> Profile:
    if not isinstance(raw, Mapping):
        raise ProfileError("profile must be a JSON object")
    missing = sorted(_REQUIRED_KEYS - set(raw))
    if missing:
        raise ProfileError(f"profile is missing required keys: {', '.join(missing)}")
    name = raw["name"]
    if not isinstance(name, str) or not name.strip() or any(c.isspace() for c in name):
        raise ProfileError("name must be a non-empty token without whitespace")
    description = raw["description"]
    if not isinstance(description, str) or not description.strip():
        raise ProfileError("description must be a non-empty string")
    approval_mode = raw["approval_mode"]
    if approval_mode not in _ALLOWED_APPROVAL:
        raise ProfileError(f"approval_mode must be one of {sorted(_ALLOWED_APPROVAL)}")
    retention = raw["retention"]
    if retention not in _ALLOWED_RETENTION:
        raise ProfileError(f"retention must be one of {sorted(_ALLOWED_RETENTION)}")
    timeout = raw["request_timeout_s"]
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or timeout <= 0
    ):
        raise ProfileError("request_timeout_s must be a positive number")
    analysis_raw = raw["analysis"]
    if not isinstance(analysis_raw, Mapping):
        raise ProfileError("analysis must be a JSON object")
    for bool_key in ("passive", "active", "deep"):
        if bool_key in analysis_raw and not isinstance(analysis_raw[bool_key], bool):
            raise ProfileError(f"analysis.{bool_key} must be a boolean")
    max_req = analysis_raw.get("max_requests_per_endpoint", 10)
    if isinstance(max_req, bool) or not isinstance(max_req, int) or max_req < 0:
        raise ProfileError("analysis.max_requests_per_endpoint must be an integer >= 0")
    analysis = AnalysisProfile(
        passive=analysis_raw.get("passive", True),
        active=analysis_raw.get("active", False),
        deep=analysis_raw.get("deep", False),
        max_requests_per_endpoint=max_req,
    )
    tags_raw = raw.get("tags", ())
    if not isinstance(tags_raw, (list, tuple)) or not all(
        isinstance(t, str) for t in tags_raw
    ):
        raise ProfileError("tags must be a list of strings")
    telemetry = raw.get("telemetry", True)
    if not isinstance(telemetry, bool):
        raise ProfileError("telemetry must be a boolean")
    return Profile(
        name=name,
        description=description,
        approval_mode=approval_mode,
        max_iterations=_require_int(raw, "max_iterations", minimum=1),
        parallelism=_require_int(raw, "parallelism", minimum=1),
        request_timeout_s=float(timeout),
        retention=retention,
        analysis=analysis,
        telemetry=telemetry,
        version=str(raw.get("version", "1.0.0")),
        tags=tuple(tags_raw),
    )


def available_profiles() -> tuple[str, ...]:
    if not _PROFILE_DIR.is_dir():
        return ()
    return tuple(
        sorted(path.stem for path in _PROFILE_DIR.glob("*.json") if path.is_file())
    )


def load_profile(name: str) -> Profile:
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise ProfileError(f"invalid profile name: {name!r}")
    path = _PROFILE_DIR / f"{name}.json"
    if not path.is_file():
        known = ", ".join(available_profiles()) or "(none)"
        raise ProfileError(f"unknown profile {name!r}; available: {known}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProfileError(f"cannot read profile {name!r}: {exc}") from exc
    profile = profile_from_dict(raw)
    if profile.name != name:
        raise ProfileError(f"profile file {name}.json declares name {profile.name!r}")
    return profile


def load_profile_file(path: str | Path) -> Profile:
    target = Path(path).expanduser()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProfileError(f"cannot read profile file {target}: {exc}") from exc
    return profile_from_dict(raw)


def resolve_profile(name_or_path: str) -> Profile:
    candidate = Path(name_or_path).expanduser()
    if candidate.suffix.lower() == ".json" or candidate.is_file():
        return load_profile_file(candidate)
    return load_profile(name_or_path)


def profile_from_env(default: str = "balanced") -> Profile:
    return load_profile(os.environ.get(PROFILE_ENV, "").strip() or default)


__all__ = [
    "PROFILE_ENV",
    "AnalysisProfile",
    "Profile",
    "ProfileError",
    "available_profiles",
    "load_profile",
    "load_profile_file",
    "profile_from_dict",
    "profile_from_env",
    "resolve_profile",
]
