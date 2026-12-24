"""Frontend-neutral Model Context Protocol client runtime.

The package deliberately owns no CLI, Desktop, Plugin, or paper workflow
policy.  Those surfaces contribute validated server definitions; this package
resolves them into one session-scoped runtime and exposes ordinary DeepCode
tools.

Exports resolve lazily (PEP 562): importing ``core.mcp.models`` from the
config layer must not drag the MCP SDK, OAuth stack and HTTP client into the
CLI startup path.
"""

from __future__ import annotations

import importlib

_EXPORTS: dict[str, tuple[str, str]] = {
    "McpApprovalMode": ("core.mcp.models", "McpApprovalMode"),
    "McpConfigurationError": ("core.mcp.models", "McpConfigurationError"),
    "McpCredentialRef": ("core.mcp.models", "McpCredentialRef"),
    "McpRuntimePlan": ("core.mcp.models", "McpRuntimePlan"),
    "McpServerDefinition": ("core.mcp.models", "McpServerDefinition"),
    "McpServerPolicyOverlay": ("core.mcp.models", "McpServerPolicyOverlay"),
    "McpServerSource": ("core.mcp.models", "McpServerSource"),
    "McpStartupError": ("core.mcp.models", "McpStartupError"),
    "McpToolIdentity": ("core.mcp.models", "McpToolIdentity"),
    "McpToolPolicy": ("core.mcp.models", "McpToolPolicy"),
    "ResolvedMcpServer": ("core.mcp.models", "ResolvedMcpServer"),
    "validate_no_literal_secrets": (
        "core.mcp.models",
        "validate_no_literal_secrets",
    ),
    "McpAuthorizationRequiredError": (
        "core.mcp.oauth",
        "McpAuthorizationRequiredError",
    ),
    "McpOAuthCredentialStore": ("core.mcp.oauth", "McpOAuthCredentialStore"),
    "McpOAuthManager": ("core.mcp.oauth", "McpOAuthManager"),
    "create_mcp_oauth_provider": (
        "core.mcp.oauth",
        "create_mcp_oauth_provider",
    ),
    "McpPresetCatalog": ("core.mcp.presets", "McpPresetCatalog"),
    "McpProbeResult": ("core.mcp.probe", "McpProbeResult"),
    "probe_mcp_server": ("core.mcp.probe", "probe_mcp_server"),
    "McpConfigResolver": ("core.mcp.resolver", "McpConfigResolver"),
    "resolve_plugin_servers": ("core.mcp.resolver", "resolve_plugin_servers"),
    "McpSessionRuntime": ("core.mcp.runtime", "McpSessionRuntime"),
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    value = getattr(importlib.import_module(module_name), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
