"""Fine-grained entitlement tokens (Burp ``Zjgd``: 30 tokens × 2 flags).

The Burp binary carries 30 entitlement singletons, each holding two boolean
flags. DEEPCODE generalises that into a deterministic matrix of named tokens
with two capability bits:

* ``ENABLED``   — this installation may use the domain at all;
* ``DELEGABLE`` — the domain may be handed to an extension/sub-agent.

Unlike Burp, the matrix is *self-describing*: :meth:`EntitlementMatrix.self_check`
reports every disabled token and the exact capability missing for it, so a
misconfiguration is never discovered as a silent runtime failure.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import IntFlag
from typing import Any

from core.extension_api.capabilities import (
    Edition,
    EnhancedCapability,
    Entitlements,
)

DISABLE_TOKENS_ENV = "DEEPCODE_TOKENS_DISABLE"


class CapabilityFlag(IntFlag):
    NONE = 0
    ENABLED = 1
    DELEGABLE = 2


@dataclass(frozen=True, slots=True)
class TokenDefinition:
    """One named entitlement domain and the enhanced capability it needs."""

    name: str
    description: str = ""
    requires: EnhancedCapability | None = None


# 30 domains — mirrors the size of Burp's entitlement table with DEEPCODE's
# real capability surface. Tokens without ``requires`` are core functions
# available in every edition.
TOKEN_TABLE: tuple[TokenDefinition, ...] = (
    TokenDefinition("core.bootstrap", "thin launcher / environment probing"),
    TokenDefinition("core.tools", "tool registry access"),
    TokenDefinition("core.hooks", "pre/post tool hook pipeline"),
    TokenDefinition("core.persistence", "namespaced extension storage"),
    TokenDefinition("core.telemetry", "tracing + redacting error funnel"),
    TokenDefinition("core.graph", "typed analysis graph"),
    TokenDefinition("core.adapters", "artifact format adapters"),
    TokenDefinition("core.profiles", "built-in execution profiles"),
    TokenDefinition("core.handoff", "artifact handoff + issue consolidation"),
    TokenDefinition("core.ranking", "response variation ranking"),
    TokenDefinition("core.shell", "structured shell executor", EnhancedCapability.DANGEROUS_SHELL),
    TokenDefinition("core.bridge", "versioned capability bridge", EnhancedCapability.NATIVE_BRIDGE),
    TokenDefinition("core.control_channel", "single-instance control channel", EnhancedCapability.CONTROL_CHANNEL),
    TokenDefinition("core.cleanup", "deferred cleanup scripts", EnhancedCapability.DEFERRED_CLEANUP),
    TokenDefinition("ai.prompt", "single-shot AI prompting", EnhancedCapability.AI_FEATURES),
    TokenDefinition("ai.agentic", "agentic AI loops", EnhancedCapability.AI_FEATURES),
    TokenDefinition("mcp.client", "MCP client sessions", EnhancedCapability.MCP_SESSIONS),
    TokenDefinition("mcp.server", "MCP server feature surface", EnhancedCapability.MCP_SESSIONS),
    TokenDefinition("mcp.handover", "connection handover state machine", EnhancedCapability.MCP_HANDOVER),
    TokenDefinition("mcp.protocol", "MCP protocol hygiene helpers"),
    TokenDefinition("scanner.active", "active scanning checks"),
    TokenDefinition("scanner.passive", "passive scanning checks"),
    TokenDefinition("browser.cdp", "typed browser / CDP automation", EnhancedCapability.BROWSER_CDP),
    TokenDefinition("decompiler.pe", "PE decompilation"),
    TokenDefinition("decompiler.elf", "ELF decompilation"),
    TokenDefinition("decompiler.bytes", "raw byte decompilation"),
    TokenDefinition("memory.vault", "knowledge vault retrieval"),
    TokenDefinition("skill.registry", "skill loading and unloading"),
    TokenDefinition("route.provider", "model routing providers"),
    TokenDefinition("telemetry.export", "telemetry export"),
)

TOKEN_BY_NAME: Mapping[str, TokenDefinition] = {t.name: t for t in TOKEN_TABLE}
assert len(TOKEN_TABLE) == 30 and len(TOKEN_BY_NAME) == 30, "token table drift"


@dataclass(frozen=True, slots=True)
class EntitlementToken:
    name: str
    flags: CapabilityFlag = CapabilityFlag.NONE
    requires: str = ""

    def has(self, flag: CapabilityFlag) -> bool:
        return bool(self.flags & flag)

    @property
    def enabled(self) -> bool:
        return self.has(CapabilityFlag.ENABLED)

    @property
    def delegable(self) -> bool:
        return self.has(CapabilityFlag.DELEGABLE)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "enabled": self.enabled,
            "delegable": self.delegable,
            "requires": self.requires,
        }


class EntitlementError(PermissionError):
    """A required entitlement token is disabled or not delegable."""

    def __init__(self, token: str, *, flag: CapabilityFlag, reason: str) -> None:
        self.token = token
        self.flag = flag
        self.reason = reason
        super().__init__(f"entitlement token '{token}' lacks {flag.name}: {reason}")


class EntitlementMatrix:
    """Snapshot of all 30 tokens for one installation."""

    def __init__(
        self,
        tokens: Mapping[str, EntitlementToken],
        *,
        edition: Edition,
        missing_capabilities: frozenset[str] = frozenset(),
    ) -> None:
        self._tokens = dict(tokens)
        self.edition = edition
        self._missing_capabilities = missing_capabilities

    @classmethod
    def from_entitlements(
        cls,
        entitlements: Entitlements,
        *,
        disabled: Iterable[str] = (),
    ) -> EntitlementMatrix:
        disabled_set = frozenset(disabled)
        unknown = sorted(set(disabled_set) - set(TOKEN_BY_NAME))
        if unknown:
            raise ValueError(
                f"unknown entitlement token(s): {', '.join(unknown)}; "
                f"expected names from the 30-token table"
            )
        delegable_edition = entitlements.edition in (
            Edition.PROFESSIONAL,
            Edition.ENTERPRISE,
        )
        tokens: dict[str, EntitlementToken] = {}
        missing_capabilities: set[str] = set()
        for definition in TOKEN_TABLE:
            flags = CapabilityFlag.NONE
            if definition.requires is None or entitlements.has(definition.requires):
                if definition.name not in disabled_set:
                    flags |= CapabilityFlag.ENABLED
            elif definition.requires is not None:
                missing_capabilities.add(definition.requires.value)
            if delegable_edition and flags & CapabilityFlag.ENABLED:
                flags |= CapabilityFlag.DELEGABLE
            tokens[definition.name] = EntitlementToken(
                name=definition.name,
                flags=flags,
                requires=definition.requires.value if definition.requires else "",
            )
        return cls(
            tokens,
            edition=entitlements.edition,
            missing_capabilities=frozenset(missing_capabilities),
        )

    @classmethod
    def from_env(
        cls, entitlements: Entitlements | None = None, env: Mapping[str, str] | None = None
    ) -> EntitlementMatrix:
        source = os.environ if env is None else env
        raw = source.get(DISABLE_TOKENS_ENV, "")
        disabled = [item.strip() for item in raw.split(",") if item.strip()]
        return cls.from_entitlements(entitlements or Entitlements.from_env(), disabled=disabled)

    def get(self, name: str) -> EntitlementToken:
        try:
            return self._tokens[name]
        except KeyError as exc:
            raise KeyError(f"unknown entitlement token: {name}") from exc

    def is_enabled(self, name: str) -> bool:
        return self.get(name).enabled

    def is_delegable(self, name: str) -> bool:
        return self.get(name).delegable

    def require(self, name: str, *, delegable: bool = False) -> None:
        token = self.get(name)
        flag = CapabilityFlag.DELEGABLE if delegable else CapabilityFlag.ENABLED
        if token.has(flag):
            return
        reason = (
            f"requires enhanced capability '{token.requires}'"
            if token.requires and token.requires in self._missing_capabilities
            else f"disabled by {DISABLE_TOKENS_ENV} or edition {self.edition.value}"
        )
        raise EntitlementError(name, flag=flag, reason=reason)

    def enabled_names(self) -> tuple[str, ...]:
        return tuple(n for n, t in self._tokens.items() if t.enabled)

    def disabled_names(self) -> tuple[str, ...]:
        return tuple(n for n, t in self._tokens.items() if not t.enabled)

    def delegable_names(self) -> tuple[str, ...]:
        return tuple(n for n, t in self._tokens.items() if t.delegable)

    def self_check(self) -> dict[str, Any]:
        disabled = self.disabled_names()
        missing_capabilities = sorted(self._missing_capabilities)
        return {
            "edition": self.edition.value,
            "total_tokens": len(self._tokens),
            "enabled": len(self._tokens) - len(disabled),
            "disabled": list(disabled),
            "missing_capabilities": missing_capabilities,
            "delegable": len(self.delegable_names()),
            "ok": not missing_capabilities,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition": self.edition.value,
            "tokens": [t.to_dict() for t in self._tokens.values()],
        }


__all__ = [
    "DISABLE_TOKENS_ENV",
    "TOKEN_BY_NAME",
    "TOKEN_TABLE",
    "CapabilityFlag",
    "EntitlementError",
    "EntitlementMatrix",
    "EntitlementToken",
    "TokenDefinition",
]
