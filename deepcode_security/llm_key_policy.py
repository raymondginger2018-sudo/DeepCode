"""Per-run LLM key policy: budget + MCP allowlist + env layering.

Borrowed from oss-crs ``litellm-key-gen/main.py`` (per-key ``max_budget`` and
``object_permission.mcp_servers``) and ``env_policy.py`` (merge order
base < user < system, reserved prefixes, secrets by file path not env var).
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RESERVED_ENV_PREFIXES: tuple[str, ...] = ("OSS_CRS_", "DEEPCODE_")
RESERVED_ENV_KEYS: frozenset[str] = frozenset({"VERSION"})


def validate_llm_budget(budget: float | None) -> float | None:
    if budget is None:
        return None
    if budget <= 0:
        raise ValueError("llm budget must be > 0")
    return budget


@dataclass
class LLMKeyPolicy:
    max_budget: float | None = None
    mcp_servers: tuple[str, ...] = ()
    spend: float = 0.0
    tokens: int = 0

    def to_key_spec(self) -> dict[str, Any]:
        validate_llm_budget(self.max_budget)
        return {
            "max_budget": self.max_budget,
            "object_permission": {"mcp_servers": list(self.mcp_servers)},
        }

    def allows_server(self, name: str) -> bool:
        return name in self.mcp_servers

    def record_spend(self, amount: float, tokens: int = 0) -> None:
        self.spend += float(amount)
        self.tokens += int(tokens)

    def budget_exceeded(self) -> bool:
        if self.max_budget is None:
            return False
        return self.spend >= float(self.max_budget)

    def summary(self) -> dict[str, Any]:
        return {
            "max_budget": self.max_budget,
            "spend": round(self.spend, 6),
            "tokens": self.tokens,
            "remaining": None
            if self.max_budget is None
            else max(0.0, float(self.max_budget) - self.spend),
            "mcp_servers": list(self.mcp_servers),
        }


def is_reserved_env(name: str) -> bool:
    if name in RESERVED_ENV_KEYS:
        return True
    return any(name.startswith(prefix) for prefix in RESERVED_ENV_PREFIXES)


def merge_env_layers(
    base: Mapping[str, str],
    user: Mapping[str, str] | None = None,
    system: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Merge env layers base < user < system; reserved keys may not be overridden."""

    out = dict(base)
    for layer in (user or {}, system or {}):
        for key, value in layer.items():
            if is_reserved_env(key) and key in out:
                continue
            out[key] = value
    return out


def env_policy_warnings(layer: Mapping[str, str]) -> list[dict[str, str]]:
    warnings: list[dict[str, str]] = []
    for key in layer:
        if is_reserved_env(key):
            warnings.append(
                {"code": "ENV001", "key": key, "message": "reserved env key"}
            )
    return warnings


def read_secret_file(path: str | os.PathLike[str]) -> str:
    """Secrets are injected by file path, never by env variable value."""

    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"secret file not found: {p}")
    return p.read_text(encoding="utf-8").strip()


@dataclass
class SecretRef:
    name: str
    path: str

    def to_env_entry(self) -> dict[str, str]:
        return {f"{self.name}_FILE": self.path}


def collect_secret_refs(
    names: Iterable[str], directory: str | os.PathLike[str]
) -> list[SecretRef]:
    base = Path(directory)
    return [SecretRef(name=name, path=str(base / name)) for name in names]
