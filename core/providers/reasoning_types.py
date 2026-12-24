"""Shared reasoning eligibility types and normalization helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


_OFF_VALUES = frozenset({"none", "off", "disabled"})


_EFFORT_ALIASES = {"minimum": "minimal"}


def normalize_reasoning_effort(value: str | None) -> str | None:
    """Return one canonical semantic effort, or ``None`` when unspecified."""

    if value is None:
        return None
    clean = value.strip().lower()
    if not clean:
        return None
    if clean in _OFF_VALUES:
        return "none"
    return _EFFORT_ALIASES.get(clean, clean)


@dataclass(frozen=True, slots=True)
class ModelReasoningCapabilities:
    """Reasoning controls advertised by one concrete model.

    An empty ``supported_efforts`` means that the model supports reasoning,
    but the provider did not publish named effort levels.  In that case the
    safe product surface is Auto/Off rather than guessed provider values.
    """

    supported_efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    default_enabled: bool = False
    mandatory: bool = False
    supports_summary: bool = False

    def __post_init__(self) -> None:
        efforts = _normalize_efforts(self.supported_efforts)
        default = normalize_reasoning_effort(self.default_effort)
        if default in {"auto", "none"}:
            default = None
        if default is not None and efforts and default not in efforts:
            raise ValueError("default reasoning effort must be supported")
        object.__setattr__(self, "supported_efforts", efforts)
        object.__setattr__(self, "default_effort", default)

    def to_dict(self) -> dict[str, Any]:
        return {
            "supportedEfforts": list(self.supported_efforts),
            "defaultEffort": self.default_effort,
            "defaultEnabled": self.default_enabled,
            "mandatory": self.mandatory,
            "supportsSummary": self.supports_summary,
        }

    @classmethod
    def from_dict(cls, value: Any) -> "ModelReasoningCapabilities | None":
        if not isinstance(value, dict):
            return None
        raw_efforts = value.get("supportedEfforts", value.get("supported_efforts", ()))
        if not isinstance(raw_efforts, (list, tuple)):
            raw_efforts = ()
        try:
            return cls(
                supported_efforts=tuple(
                    item for item in raw_efforts if isinstance(item, str)
                ),
                default_effort=_optional_string(
                    value.get("defaultEffort", value.get("default_effort"))
                ),
                default_enabled=bool(
                    value.get("defaultEnabled", value.get("default_enabled", False))
                ),
                mandatory=bool(value.get("mandatory", False)),
                supports_summary=bool(
                    value.get("supportsSummary", value.get("supports_summary", False))
                ),
            )
        except ValueError:
            return None


def _normalize_efforts(values: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    for value in values:
        normalized = normalize_reasoning_effort(value)
        if normalized in {None, "auto", "none"} or normalized in result:
            continue
        result.append(normalized)
    return tuple(result)


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) else None
