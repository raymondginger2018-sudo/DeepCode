"""Edition and capability gating for the DeepCode extension API.

Modelled on Burp Suite's ``EnhancedCapability`` + entitlement split: an
extension declares the enhanced capabilities it needs, the host checks the
user's entitlements before loading it, and a denial is an explicit error
rather than a feature that silently does nothing.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

CAPABILITIES_ENV = "DEEPCODE_CAPABILITIES"
EDITION_ENV = "DEEPCODE_EDITION"


class Edition(StrEnum):
    COMMUNITY = "community"
    PROFESSIONAL = "professional"
    ENTERPRISE = "enterprise"


class EnhancedCapability(StrEnum):
    """Opt-in capabilities an extension may require (Burp: ``AI_FEATURES``)."""

    AI_FEATURES = "ai_features"
    MCP_SESSIONS = "mcp_sessions"
    DANGEROUS_SHELL = "dangerous_shell"
    NATIVE_BRIDGE = "native_bridge"
    CONTROL_CHANNEL = "control_channel"
    DEFERRED_CLEANUP = "deferred_cleanup"
    MCP_HANDOVER = "mcp_handover"
    BROWSER_CDP = "browser_cdp"


ALL_CAPABILITIES = frozenset(EnhancedCapability)

# Community edition is deliberately limited. Professional/Enterprise grant
# everything. An explicit DEEPCODE_CAPABILITIES entry adds capabilities on top.
_EDITION_GRANTS: dict[Edition, frozenset[EnhancedCapability]] = {
    Edition.COMMUNITY: frozenset(),
    Edition.PROFESSIONAL: ALL_CAPABILITIES,
    Edition.ENTERPRISE: ALL_CAPABILITIES,
}


class CapabilityDeniedError(PermissionError):
    """The host is not entitled to a capability an extension requires."""

    def __init__(self, capability: EnhancedCapability, subject: str = "") -> None:
        self.capability = capability
        self.subject = subject
        who = f" for {subject}" if subject else ""
        super().__init__(
            f"capability '{capability.value}' is not entitled{who} "
            f"(set {CAPABILITIES_ENV} or use a higher {EDITION_ENV})"
        )


def _parse_capabilities(raw: str) -> frozenset[EnhancedCapability]:
    out: set[EnhancedCapability] = set()
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        try:
            out.add(EnhancedCapability(item))
        except ValueError as exc:
            known = ", ".join(c.value for c in EnhancedCapability)
            raise ValueError(
                f"unknown capability {item!r} in {CAPABILITIES_ENV}; expected one of: {known}"
            ) from exc
    return frozenset(out)


@dataclass(frozen=True, slots=True)
class Entitlements:
    """What this host installation is allowed to load."""

    edition: Edition = Edition.PROFESSIONAL
    granted: frozenset[EnhancedCapability] = ALL_CAPABILITIES

    def has(self, capability: EnhancedCapability) -> bool:
        return capability in self.granted

    def require(self, capability: EnhancedCapability, subject: str = "") -> None:
        if not self.has(capability):
            raise CapabilityDeniedError(capability, subject)

    def missing(
        self, required: Iterable[EnhancedCapability]
    ) -> frozenset[EnhancedCapability]:
        return frozenset(cap for cap in required if not self.has(cap))

    def allows(self, required: Iterable[EnhancedCapability]) -> bool:
        return not self.missing(required)

    @classmethod
    def for_edition(
        cls,
        edition: Edition,
        *,
        extra: Iterable[EnhancedCapability] = (),
    ) -> Entitlements:
        granted = set(_EDITION_GRANTS[edition]) | set(extra)
        return cls(edition=edition, granted=frozenset(granted))

    @classmethod
    def from_env(cls) -> Entitlements:
        """Read ``DEEPCODE_EDITION`` / ``DEEPCODE_CAPABILITIES``.

        The default is the unrestricted Professional entitlement used by
        local development; community installers can pin the edition.
        """
        raw_edition = os.environ.get(EDITION_ENV, "").strip().lower()
        try:
            edition = Edition(raw_edition) if raw_edition else Edition.PROFESSIONAL
        except ValueError as exc:
            known = ", ".join(e.value for e in Edition)
            raise ValueError(
                f"unknown edition {raw_edition!r} in {EDITION_ENV}; expected one of: {known}"
            ) from exc
        raw_caps = os.environ.get(CAPABILITIES_ENV, "")
        extra = _parse_capabilities(raw_caps) if raw_caps.strip() else frozenset()
        return cls.for_edition(edition, extra=extra)

    def to_dict(self) -> dict[str, object]:
        return {
            "edition": self.edition.value,
            "granted": sorted(cap.value for cap in self.granted),
        }


__all__ = [
    "ALL_CAPABILITIES",
    "CAPABILITIES_ENV",
    "EDITION_ENV",
    "CapabilityDeniedError",
    "Edition",
    "EnhancedCapability",
    "Entitlements",
]
