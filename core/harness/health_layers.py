"""Layered health checks with stable exit codes for CI and cron.

Modelled on CodeMender's ``cm health``:

    Layer  Check                       Exit code
    0      all checks passed           0
    1      credentials / config usable  10
    2      workspace + policy           20
    3      endpoint reachability        30
    4      authorization / scope        40
    -      timeout                      50

Checks are pure/side-effect-free unless a probe is injected, so the module is
safe to call from tests and from a preflight script. A failing layer stops
the run (first failing layer wins) and returns its code.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_CREDENTIALS = 10
EXIT_CONFIG = 20
EXIT_REACHABILITY = 30
EXIT_AUTHORIZATION = 40
EXIT_TIMEOUT = 50


@dataclass
class LayerResult:
    layer: int
    name: str
    ok: bool
    detail: str = ""
    exit_code: int = EXIT_OK
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "exit_code": self.exit_code,
            "data": self.data,
        }


@dataclass
class HealthReport:
    layers: list[LayerResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(layer.ok for layer in self.layers)

    @property
    def exit_code(self) -> int:
        failing = next((layer for layer in self.layers if not layer.ok), None)
        return failing.exit_code if failing else EXIT_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "layers": [layer.to_dict() for layer in self.layers],
        }


def _check_config(workspace: Path | None) -> LayerResult:
    from core.config import (
        ConfigError,
        load_config_for_workspace,
        project_config_warnings,
    )

    if workspace is None:
        return LayerResult(2, "config", True, "no workspace supplied")
    try:
        config = load_config_for_workspace(workspace)
    except ConfigError as exc:
        return LayerResult(
            2, "config", False, f"invalid config: {exc}", EXIT_CONFIG
        )
    warnings = project_config_warnings(workspace)
    return LayerResult(
        2,
        "config",
        True,
        "config loaded" if not warnings else f"config loaded with {len(warnings)} warning(s)",
        EXIT_OK,
        {"warnings": warnings, "model": config.agents.defaults.model},
    )


def _check_credentials() -> LayerResult:
    from core.config import credential_variables

    present = [
        name
        for name in sorted(credential_variables())
        if os.environ.get(name, "").strip()
    ]
    if present:
        return LayerResult(
            1,
            "credentials",
            True,
            f"{len(present)} credential env var(s) present",
            EXIT_OK,
            {"names": present},
        )
    # Local providers need no key; report usable but unconfigured.
    return LayerResult(
        1,
        "credentials",
        True,
        "no model credential env var set (local providers may still work)",
        EXIT_OK,
        {"names": []},
    )


def _check_workspace(workspace: Path | None) -> LayerResult:
    from core.harness.command_policy import load_policy

    if workspace is None:
        return LayerResult(2, "workspace", True, "no workspace supplied")
    if not workspace.exists() or not workspace.is_dir():
        return LayerResult(
            2, "workspace", False, f"workspace is not a directory: {workspace}", EXIT_CONFIG
        )
    if not os.access(workspace, os.W_OK):
        return LayerResult(
            2, "workspace", False, f"workspace is not writable: {workspace}", EXIT_CONFIG
        )
    policy = load_policy(workspace)
    detail = "workspace writable"
    if policy.warnings:
        detail += f"; {len(policy.warnings)} policy warning(s)"
    return LayerResult(
        2,
        "workspace",
        True,
        detail,
        EXIT_OK,
        {
            "policy_sources": list(policy.source),
            "policy_warnings": list(policy.warnings),
            "blocked_binaries": sorted(policy.block),
        },
    )


def _check_reachability(probe: Callable[[], bool] | None) -> LayerResult:
    if probe is None:
        return LayerResult(
            3, "reachability", True, "skipped (no probe configured)", EXIT_OK, {"skipped": True}
        )
    try:
        ok = bool(probe())
    except Exception as exc:  # noqa: BLE001 - probe errors are a failed layer
        return LayerResult(3, "reachability", False, f"probe error: {exc}", EXIT_REACHABILITY)
    return LayerResult(
        3,
        "reachability",
        ok,
        "endpoint reachable" if ok else "endpoint unreachable",
        EXIT_OK if ok else EXIT_REACHABILITY,
    )


def _check_authorization(
    authorization: Callable[[], tuple[bool, str]] | Mapping[str, Any] | None,
) -> LayerResult:
    if authorization is None:
        return LayerResult(
            4, "authorization", True, "skipped (no check configured)", EXIT_OK, {"skipped": True}
        )
    if isinstance(authorization, Mapping):
        ok = bool(authorization.get("authorized", True))
        detail = str(authorization.get("detail", "authorization supplied"))
        return LayerResult(
            4,
            "authorization",
            ok,
            detail,
            EXIT_OK if ok else EXIT_AUTHORIZATION,
            dict(authorization),
        )
    try:
        ok, detail = authorization()
    except Exception as exc:  # noqa: BLE001
        return LayerResult(4, "authorization", False, f"check error: {exc}", EXIT_AUTHORIZATION)
    return LayerResult(
        4, "authorization", bool(ok), str(detail), EXIT_OK if ok else EXIT_AUTHORIZATION
    )


def run_health(
    workspace: str | os.PathLike[str] | None = None,
    *,
    reachability_probe: Callable[[], bool] | None = None,
    authorization: Callable[[], tuple[bool, str]] | Mapping[str, Any] | None = None,
    timeout_seconds: float | None = None,
) -> HealthReport:
    """Run the layers in order and stop at the first failing one."""

    started = time.monotonic()
    root = Path(workspace).resolve() if workspace is not None else None
    checks: list[Callable[[], LayerResult]] = [
        _check_credentials,
        lambda: _check_config(root),
        lambda: _check_workspace(root),
        lambda: _check_reachability(reachability_probe),
        lambda: _check_authorization(authorization),
    ]
    report = HealthReport()
    for check in checks:
        if timeout_seconds is not None and time.monotonic() - started > timeout_seconds:
            report.layers.append(
                LayerResult(-1, "timeout", False, "health probe exceeded timeout", EXIT_TIMEOUT)
            )
            break
        result = check()
        report.layers.append(result)
        if not result.ok:
            break
    return report


__all__ = [
    "EXIT_AUTHORIZATION",
    "EXIT_CONFIG",
    "EXIT_CREDENTIALS",
    "EXIT_OK",
    "EXIT_REACHABILITY",
    "EXIT_TIMEOUT",
    "HealthReport",
    "LayerResult",
    "run_health",
]
