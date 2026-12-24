"""Thin launcher → runtime bootstrap (install4j ``JavaVMLauncher`` pattern).

DEEPCODE's launcher layer stays deliberately thin and deterministic:

1. parse ``--mode`` (desktop / server / agent) and explicit overrides;
2. resolve each setting with a traceable precedence — command line > env >
   default (Burp logs ``JVM override location from command line %S``);
3. probe the environment and fail fast with precise diagnostics;
4. run the 30-token entitlement self-check;
5. bind modules according to the execution mode and hand a
   :class:`BootstrapContext` to the runtime factory.

A one-flag bootstrap log (``--bootstrap-log`` or ``DEEPCODE_BOOTSTRAP_LOG=1``)
records every stage, mirroring install4j's ``-create-i4j-log`` switch.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from core.extension_api.capabilities import Entitlements
from core.extension_api.entitlements import EntitlementMatrix
from core.extension_api.profiles import ProfileError, load_profile

BOOTSTRAP_LOG_ENV = "DEEPCODE_BOOTSTRAP_LOG"
_LOG_ENVS = ("1", "true", "yes", "on")
_SOURCE_RANK = {"default": 0, "env": 1, "command_line": 2}
_OVERRIDE_KEYS = ("provider", "model", "profile", "python", "runtime_home")


class ExecutionMode(StrEnum):
    """Burp has DESKTOP / ENTERPRISE_SERVER / ENTERPRISE_AGENT; DEEPCODE maps them."""

    DESKTOP = "desktop"
    SERVER = "server"
    AGENT = "agent"

    @property
    def command_line_switch(self) -> str:
        return f"--mode={self.value}"

    @classmethod
    def from_argv(cls, argv: Sequence[str]) -> ExecutionMode:
        mode: ExecutionMode | None = None
        for item in argv:
            if item.startswith("--mode="):
                raw = item.split("=", 1)[1].strip().lower()
                try:
                    # Reject a conflicting second --mode= rather than last-wins.
                    parsed = cls(raw)
                except ValueError as exc:
                    known = ", ".join(m.value for m in cls)
                    raise BootstrapError(
                        "parse",
                        f"unknown execution mode {raw!r}; expected one of: {known}",
                        hint="use --mode=desktop|server|agent",
                    ) from exc
                if mode is not None and mode is not parsed:
                    raise BootstrapError(
                        "parse",
                        f"conflicting --mode switches: {mode.value} vs {parsed.value}",
                    )
                mode = parsed
        return mode or cls.DESKTOP


class BootstrapError(RuntimeError):
    """A bootstrap stage failed; stage + detail + hint are always populated."""

    def __init__(self, stage: str, detail: str, *, hint: str = "") -> None:
        self.stage = stage
        self.detail = detail
        self.hint = hint
        message = f"bootstrap[{stage}]: {detail}"
        if hint:
            message += f" (hint: {hint})"
        super().__init__(message)

    def to_dict(self) -> dict[str, str]:
        return {"stage": self.stage, "detail": self.detail, "hint": self.hint}


@dataclass(frozen=True, slots=True)
class ResolvedValue:
    """A setting plus where it came from (auditable precedence)."""

    value: str
    source: str  # "default" | "env" | "command_line"

    def to_dict(self) -> dict[str, str]:
        return {"value": self.value, "source": self.source}


@dataclass(frozen=True, slots=True)
class ProbeResult:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass
class BootstrapLog:
    """Stage log, disabled by default; enabled by a single switch."""

    enabled: bool = False
    entries: list[dict[str, Any]] = field(default_factory=list)

    def record(self, stage: str, message: str, **detail: Any) -> None:
        if not self.enabled:
            return
        entry: dict[str, Any] = {"stage": stage, "message": message}
        if detail:
            entry["detail"] = detail
        self.entries.append(entry)

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "entries": list(self.entries)}


def parse_overrides(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    defaults: Mapping[str, str] | None = None,
) -> dict[str, ResolvedValue]:
    """Resolve DEEPCODE overrides with recorded source precedence."""
    source = os.environ if env is None else env
    base = dict(defaults or {})
    resolved: dict[str, ResolvedValue] = {
        key: ResolvedValue(str(value), "default") for key, value in base.items()
    }
    for key in _OVERRIDE_KEYS:
        env_key = f"DEEPCODE_{key.upper()}"
        if env_key in source and source[env_key].strip():
            resolved[key] = ResolvedValue(source[env_key].strip(), "env")
    cli: dict[str, str] = {}

    def _apply_override(pair: str) -> None:
        if "=" not in pair:
            raise BootstrapError(
                "parse", f"--override expects key=value, got {pair!r}",
                hint=f"known keys: {', '.join(_OVERRIDE_KEYS)}",
            )
        sub_key, sub_val = pair.split("=", 1)
        sub_key = sub_key.strip().replace("-", "_")
        if sub_key not in _OVERRIDE_KEYS:
            raise BootstrapError(
                "parse", f"unknown override key {sub_key!r}",
                hint=f"known keys: {', '.join(_OVERRIDE_KEYS)}",
            )
        cli[sub_key] = sub_val.strip()

    items = list(argv)
    idx = 0
    while idx < len(items):
        item = items[idx]
        idx += 1
        if not item.startswith("--"):
            continue
        body = item[2:]
        if body == "override":
            if idx >= len(items):
                raise BootstrapError("parse", "--override requires key=value")
            _apply_override(items[idx])
            idx += 1
            continue
        if "=" not in body:
            continue
        key, value = body.split("=", 1)
        key = key.strip().replace("-", "_")
        value = value.strip()
        if key in _OVERRIDE_KEYS:
            cli[key] = value
        elif key == "override":
            _apply_override(value)
    for key, value in cli.items():
        if not value:
            raise BootstrapError("parse", f"empty value for --{key}")
        resolved[key] = ResolvedValue(value, "command_line")
    return dict(sorted(resolved.items()))


def probe_environment(overrides: Mapping[str, ResolvedValue]) -> list[ProbeResult]:
    """Check python, runtime home, profile and required settings."""
    results: list[ProbeResult] = []
    python = overrides.get("python")
    if python is None:
        python = ResolvedValue(sys.executable, "default")
    looks_like_path = any(sep in python.value for sep in ("/", "\\"))
    found = (
        shutil.which(python.value)
        if not looks_like_path
        else (python.value if Path(python.value).is_file() else None)
    )
    results.append(
        ProbeResult(
            "python", bool(found),
            f"{python.value} ({python.source})" if found else f"not found: {python.value}",
        )
    )
    home = overrides.get("runtime_home")
    if home is not None:
        ok = Path(home.value).expanduser().is_dir()
        results.append(
            ProbeResult(
                "runtime_home", ok,
                f"{home.value} ({home.source})" if ok else f"not a directory: {home.value}",
            )
        )
    profile = overrides.get("profile")
    if profile is not None:
        try:
            loaded = load_profile(profile.value)
            results.append(ProbeResult("profile", True, f"{loaded.name} ({profile.source})"))
        except ProfileError as exc:
            results.append(ProbeResult("profile", False, str(exc)))
    model = overrides.get("model")
    if model is not None:
        results.append(ProbeResult("model", bool(model.value), f"{model.value} ({model.source})"))
    return results


# Mode → enabled token prefixes/names. Unknown tokens are ignored with a log.
_DEFAULT_MODE_MODULES: dict[ExecutionMode, tuple[str, ...]] = {
    ExecutionMode.DESKTOP: ("core.", "ai.", "mcp.", "scanner.", "browser.", "decompiler."),
    ExecutionMode.SERVER: ("core.", "mcp.", "scanner.", "route.", "telemetry."),
    ExecutionMode.AGENT: (
        "core.", "ai.", "mcp.client", "mcp.handover", "mcp.protocol",
        "scanner.passive", "route.", "skill.",
    ),
}


def resolve_mode_modules(
    mode: ExecutionMode,
    enabled_tokens: Sequence[str],
    bindings: Mapping[ExecutionMode, Sequence[str]] | None = None,
) -> tuple[str, ...]:
    """Select tokens matching the execution mode; result is sorted and unique."""
    patterns = (bindings or _DEFAULT_MODE_MODULES).get(mode, ())
    selected: set[str] = set()
    for token in enabled_tokens:
        for pattern in patterns:
            if token == pattern or token.startswith(pattern):
                selected.add(token)
                break
    return tuple(sorted(selected))


@dataclass(frozen=True, slots=True)
class BootstrapContext:
    mode: ExecutionMode
    overrides: dict[str, ResolvedValue]
    entitlements: Entitlements
    tokens: EntitlementMatrix
    modules: tuple[str, ...]
    log: BootstrapLog

    def value(self, key: str, default: str = "") -> str:
        item = self.overrides.get(key)
        return item.value if item else default


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    context: BootstrapContext
    probes: tuple[ProbeResult, ...]
    entitlement_report: dict[str, Any]
    runtime: Any = None

    @property
    def ok(self) -> bool:
        return all(p.ok for p in self.probes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.context.mode.value,
            "overrides": {k: v.to_dict() for k, v in self.context.overrides.items()},
            "probes": [p.to_dict() for p in self.probes],
            "entitlements": self.entitlement_report,
            "modules": list(self.context.modules),
            "ok": self.ok,
            "log": self.context.log.to_dict(),
        }


RuntimeFactory = Callable[[BootstrapContext], Any]


def bootstrap(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    defaults: Mapping[str, str] | None = None,
    entitlements: Entitlements | None = None,
    runtime_factory: RuntimeFactory | None = None,
    mode_bindings: Mapping[ExecutionMode, Sequence[str]] | None = None,
    raise_on_missing_entitlement: bool = False,
) -> BootstrapResult:
    """Run the thin launcher and hand a context to the runtime factory."""
    args = list(sys.argv[1:] if argv is None else argv)
    source = os.environ if env is None else env
    log_enabled = "--bootstrap-log" in args or source.get(
        BOOTSTRAP_LOG_ENV, ""
    ).strip().lower() in _LOG_ENVS
    events = BootstrapLog(enabled=log_enabled)
    events.record("start", "starting work", argv=args)

    mode = ExecutionMode.from_argv(args)
    events.record("mode", "execution mode selected", mode=mode.value,
                  switch=mode.command_line_switch)
    overrides = parse_overrides(args, env=source, defaults=defaults)
    for key, item in overrides.items():
        events.record(
            "override",
            f"{key} override location from {item.source} {item.value}",
            key=key, source=item.source, value=item.value,
        )

    probes = tuple(probe_environment(overrides))
    failures = [p for p in probes if not p.ok]
    events.record(
        "probe", "environment probed",
        ok=len(probes) - len(failures), failed=len(failures),
    )
    if failures:
        first = failures[0]
        raise BootstrapError(
            "probe", f"{first.name}: {first.detail}",
            hint="fix the override source shown in parentheses or pass a valid value",
        )

    resolved_entitlements = entitlements or Entitlements.from_env()
    tokens = EntitlementMatrix.from_entitlements(resolved_entitlements)
    report = tokens.self_check()
    enabled = tokens.enabled_names()
    modules = resolve_mode_modules(mode, enabled, mode_bindings)
    events.record(
        "entitlements", "entitlement self-check complete",
        edition=report["edition"], enabled=report["enabled"],
        disabled=report["disabled"], missing_capabilities=report["missing_capabilities"],
        modules=list(modules),
    )
    if raise_on_missing_entitlement and report["missing_capabilities"]:
        missing = ", ".join(report["missing_capabilities"])
        raise BootstrapError(
            "entitlements", f"missing enhanced capabilities: {missing}",
            hint="raise DEEPCODE_EDITION or add them to DEEPCODE_CAPABILITIES",
        )
    context = BootstrapContext(
        mode=mode,
        overrides=overrides,
        entitlements=resolved_entitlements,
        tokens=tokens,
        modules=modules,
        log=events,
    )
    runtime = runtime_factory(context) if runtime_factory is not None else None
    events.record("runtime", "runtime factory finished", has_runtime=runtime is not None)
    return BootstrapResult(
        context=context,
        probes=probes,
        entitlement_report=report,
        runtime=runtime,
    )


__all__ = [
    "BOOTSTRAP_LOG_ENV",
    "BootstrapContext",
    "BootstrapError",
    "BootstrapLog",
    "BootstrapResult",
    "ExecutionMode",
    "ProbeResult",
    "ResolvedValue",
    "RuntimeFactory",
    "bootstrap",
    "parse_overrides",
    "probe_environment",
    "resolve_mode_modules",
]
