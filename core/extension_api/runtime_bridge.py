"""Production wiring for the extension API.

The individual modules under :mod:`core.extension_api` are small, testable
building blocks. This module is the single place where DEEPCODE's real runtime
(agent sessions, tool hooks, MCP connections, bounty tools, CLI and doctor)
connects to them, so every capability has a live consumer instead of existing
only in unit tests.

Design constraints kept here:

* imports are local and cheap on the hot path;
* nothing here writes credentials or exports them to telemetry;
* remote error reporting stays opt-in (``DEEPCODE_ERROR_REPORT_ENABLED``) and
  always passes through the redacting funnel;
* persistence is keyed by the current ``DEEPCODE_HOME`` so multi-home tests
  and relocated installs never share state.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.extension_api.ai import AiService, Message, PromptOptions, PromptResponse
from core.extension_api.capabilities import EnhancedCapability, Entitlements
from core.extension_api.facade import ExtensionHost
from core.extension_api.handoff import Artifact, HandoffError, HandoffReceipt, HandoffRegistry
from core.extension_api.intercept import InterceptPipeline
from core.extension_api.integrations import build_post_tool_hook, build_pre_tool_hook
from core.extension_api.persistence import Persistence
from core.extension_api.profiles import (
    PROFILE_ENV,
    Profile,
    ProfileError,
    available_profiles,
    resolve_profile,
)
from core.extension_api.shell import ShellExecutor
from core.extension_api.telemetry import (
    DefaultReportableDecider,
    ErrorFunnel,
    ErrorReport,
    FunnelResult,
    Tracer,
)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})

_LOCK = threading.RLock()
_HOST: ExtensionHost | None = None
_PIPELINE: InterceptPipeline | None = None
_PIPELINE_RULES_LOADED = False
_RULE_REGISTRATION: Any | None = None
_TRACER: Tracer | None = None
_FUNNEL: ErrorFunnel | None = None
_HANDOFF: HandoffRegistry | None = None
_PERSISTENCE_BY_DIR: dict[str, Persistence] = {}
_AI_EXECUTOR_OVERRIDE: Any | None = None
_MAX_TRACE_SPANS = 2_000
_MAX_FUNNEL_DECISIONS = 500

_PROFILE_APPROVAL_MODE = {
    "auto": "full_auto",  # unattended: no prompts (ci/fast)
    "prompt": "default",  # ask on mutation
    "writes": "default",  # ask before writes (balanced)
    "approve": "default",  # ask before risky tools (low_noise)
}


def reset_runtime_bridge() -> None:
    """Test/relocation helper: drop process singletons without touching disk."""
    global _HOST, _PIPELINE, _PIPELINE_RULES_LOADED, _RULE_REGISTRATION
    global _TRACER, _FUNNEL, _HANDOFF, _AI_EXECUTOR_OVERRIDE
    with _LOCK:
        if _HOST is not None:
            try:
                _HOST.shutdown()
            except Exception:  # noqa: BLE001
                pass
        _HOST = None
        _PIPELINE = None
        _PIPELINE_RULES_LOADED = False
        _RULE_REGISTRATION = None
        _TRACER = None
        _FUNNEL = None
        _HANDOFF = None
        _AI_EXECUTOR_OVERRIDE = None


# ---------------------------------------------------------------------------
# persistence

def get_persistence(directory: str | Path | None = None) -> Persistence:
    """Return a Persistence rooted at the current ``DEEPCODE_HOME``."""
    from core.config import deepcode_home

    root = (
        Path(directory).expanduser().resolve()
        if directory is not None
        else (deepcode_home() / "extension_state").resolve()
    )
    key = os.path.normcase(str(root))
    with _LOCK:
        existing = _PERSISTENCE_BY_DIR.get(key)
        if existing is None:
            existing = Persistence(root)
            _PERSISTENCE_BY_DIR[key] = existing
        return existing


def namespace(name: str) -> Any:
    """Typed :class:`PersistedObject` for one extension namespace."""
    return get_persistence().extension_data(name)


def _workspace_key(workspace: str | Path) -> str:
    text = os.path.normcase(str(Path(workspace).expanduser().resolve(strict=False)))
    return "ws_" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def record_skill_policy_state(workspace: str | Path, disabled: Sequence[str]) -> None:
    """Mirror the effective disabled-skill set under the skills namespace."""
    try:
        state = namespace("deepcode.skills")
        key = _workspace_key(workspace)
        state.set_string(
            f"{key}.disabled",
            json.dumps(sorted(str(item) for item in disabled), ensure_ascii=False),
        )
        state.set_string(f"{key}.workspace", str(Path(workspace).expanduser().resolve(strict=False)))
        state.set_string(f"{key}.updated_at", str(int(time.time())))
    except Exception:  # noqa: BLE001 - mirroring never blocks a policy edit
        pass


def read_skill_policy_state(workspace: str | Path) -> dict[str, Any]:
    try:
        state = namespace("deepcode.skills")
        key = _workspace_key(workspace)
        raw = state.get_string(f"{key}.disabled")
        return {
            "workspace": state.get_string(f"{key}.workspace") or "",
            "disabled": json.loads(raw) if raw else [],
            "updated_at": state.get_string(f"{key}.updated_at") or "",
        }
    except Exception:  # noqa: BLE001
        return {"workspace": "", "disabled": [], "updated_at": ""}


def record_plugin_state(registrations: Sequence[Mapping[str, Any] | Any]) -> None:
    """Mirror plugin enablement under the plugins namespace (best effort)."""
    try:
        rows: list[dict[str, Any]] = []
        for item in registrations:
            if isinstance(item, Mapping):
                rows.append(
                    {
                        "id": str(item.get("id") or item.get("installationId") or ""),
                        "name": str(item.get("name") or ""),
                        "enabled": bool(item.get("enabled", False)),
                    }
                )
            else:
                rows.append(
                    {
                        "id": str(
                            getattr(item, "installation_id", "")
                            or getattr(item, "id", "")
                        ),
                        "name": str(getattr(item, "name", "")),
                        "enabled": bool(getattr(item, "enabled", False)),
                    }
                )
        state = namespace("deepcode.plugins")
        state.set_string(
            "registry",
            json.dumps(rows, ensure_ascii=False, sort_keys=True),
        )
        state.set_string("updated_at", str(int(time.time())))
    except Exception:  # noqa: BLE001 - mirroring never blocks plugin operations
        pass


# ---------------------------------------------------------------------------
# profiles

def resolve_active_profile(
    explicit: str | None = None, *, config: Any | None = None
) -> Profile | None:
    """Resolve the active profile: explicit > DEEPCODE_PROFILE > config.profile."""
    raw = (explicit or "").strip()
    if not raw:
        raw = os.environ.get(PROFILE_ENV, "").strip()
    if not raw and config is not None:
        value = getattr(config, "profile", None)
        if isinstance(value, str):
            raw = value.strip()
    if not raw:
        return None
    return resolve_profile(raw)


def profile_permission_mode(profile: Profile) -> str:
    """Map a profile's approval_mode to DEEPCODE's permission ladder."""
    return _PROFILE_APPROVAL_MODE.get(profile.approval_mode, "default")


def profile_runtime_defaults(profile: Profile | None) -> dict[str, Any]:
    if profile is None:
        return {}
    return {
        "name": profile.name,
        "max_iterations": profile.max_iterations,
        "parallelism": profile.parallelism,
        "permission_mode": profile_permission_mode(profile),
        "request_timeout_s": profile.request_timeout_s,
        "retention": profile.retention,
        "analysis": profile.analysis.to_dict(),
        "telemetry": profile.telemetry,
    }


def record_profile_runtime_state(profile: Profile | None) -> None:
    """Persist the active profile snapshot under the runtime namespace."""
    if profile is None:
        return
    try:
        state = namespace("deepcode.runtime")
        state.set_string(
            "active_profile",
            json.dumps(profile.to_dict(), ensure_ascii=False, sort_keys=True),
        )
        state.set_string("active_profile_at", str(int(time.time())))
    except Exception:  # noqa: BLE001
        pass


async def run_request_batch(
    sender: Any,
    items: Sequence[tuple[Any, str]],
    *,
    concurrency: int | None = None,
    timeout: float | None = None,
    retention: str | None = None,
) -> Any:
    """Run real async work through RequestExecutionEngine with profile defaults."""
    from core.extension_api.execution import (
        RequestExecutionEngine,
        ResourcePool,
        Retention,
    )

    profile = None
    try:
        profile = resolve_active_profile()
    except ProfileError:
        profile = None
    capacity = concurrency or (profile.parallelism if profile is not None else 4)
    mode = retention or (profile.retention if profile is not None else "keep_all")
    engine = RequestExecutionEngine(
        sender,
        pool=ResourcePool(max(1, int(capacity))),
        retention=Retention(mode),
        default_timeout=timeout,
    )
    return await engine.send_all(items=list(items))


def current_analysis_profile() -> dict[str, Any]:
    """Analysis knobs of the active profile (or safe defaults)."""
    try:
        profile = resolve_active_profile()
    except ProfileError:
        profile = None
    if profile is None:
        return {"passive": True, "active": True, "deep": False, "max_requests_per_endpoint": 10}
    return profile.analysis.to_dict()


# ---------------------------------------------------------------------------
# intercept pipeline + extension host

def _load_env_js_rules(pipeline: InterceptPipeline) -> None:
    """Register sandboxed JS rules named by DEEPCODE_JS_RULES once."""
    global _PIPELINE_RULES_LOADED, _RULE_REGISTRATION
    if _PIPELINE_RULES_LOADED:
        return
    _PIPELINE_RULES_LOADED = True
    spec = os.environ.get("DEEPCODE_JS_RULES", "").strip()
    if not spec:
        return
    try:
        from core.extension_api.rule_sandbox import (
            SandboxRuleHandler,
            load_rules_from_spec,
        )

        rules = load_rules_from_spec(spec)
        if rules:
            handler = SandboxRuleHandler(rules=rules)
            _RULE_REGISTRATION = pipeline.register_request_handler(handler, name="js-rules")
            pipeline.register_response_handler(handler, name="js-rules")
    except Exception:  # noqa: BLE001 - a bad rule file must not break sessions
        from loguru import logger

        logger.exception("failed to load DEEPCODE_JS_RULES")


def get_intercept_pipeline() -> InterceptPipeline:
    global _PIPELINE
    with _LOCK:
        if _PIPELINE is None:
            pipeline = InterceptPipeline()
            _load_env_js_rules(pipeline)
            _PIPELINE = pipeline
        return _PIPELINE


def session_intercept_hooks() -> tuple[Any | None, Any | None]:
    """Pre/post tool hooks backed by the shared intercept pipeline, if active."""
    host = get_extension_host()
    pipeline = host.pipeline
    pre = build_pre_tool_hook(pipeline) if pipeline.has_request_handlers else None
    post = build_post_tool_hook(pipeline) if pipeline.has_response_handlers else None
    return pre, post


def _ai_prompt_executor(
    messages: tuple[Message, ...], options: PromptOptions | None
) -> PromptResponse:
    if _AI_EXECUTOR_OVERRIDE is not None:
        return _AI_EXECUTOR_OVERRIDE(messages, options)
    from core.extension_api.provider_bridge import get_workflow_provider

    payload = [{"role": m.role.value, "content": m.content} for m in messages]
    provider, profile = get_workflow_provider(phase="default")
    kwargs: dict[str, Any] = {"model": profile.model}
    if options is not None and options.temperature is not None:
        kwargs["temperature"] = options.temperature
    response = _run_coro_sync(provider.chat(payload, **kwargs))
    content = getattr(response, "content", None)
    if content is None:
        error_kind = getattr(response, "error_kind", "") or "empty response"
        raise RuntimeError(f"provider returned no content ({error_kind})")
    return PromptResponse(str(content))


def _run_coro_sync(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    result: dict[str, Any] = {}

    def _target() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001
            result["error"] = exc

    thread = threading.Thread(target=_target, name="deepcode-ai-prompt", daemon=True)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


def get_tracer() -> Tracer:
    global _TRACER
    with _LOCK:
        if _TRACER is None:
            _TRACER = Tracer(max_spans=_MAX_TRACE_SPANS)
        return _TRACER


def get_error_funnel() -> ErrorFunnel:
    global _FUNNEL
    with _LOCK:
        if _FUNNEL is None:
            enabled = (
                os.environ.get("DEEPCODE_ERROR_REPORT_ENABLED", "").strip().lower()
                in _TRUTHY
            )
            decider = DefaultReportableDecider(
                enabled=enabled,
                assertions=(
                    lambda report: report.exception_type
                    not in {"KeyboardInterrupt", "SystemExit", "CancelledError"},
                ),
            )
            _FUNNEL = ErrorFunnel(decider)
        return _FUNNEL


def get_extension_host() -> ExtensionHost:
    global _HOST
    with _LOCK:
        if _HOST is not None:
            return _HOST
        pipeline = get_intercept_pipeline()
        tracer = get_tracer()
        host = ExtensionHost(
            entitlements=Entitlements.from_env(),
            pipeline=pipeline,
            persistence=get_persistence(),
            tracer=tracer,
            handoff=get_handoff_registry(),
            shell=ShellExecutor(),
            ai_service=AiService(_ai_prompt_executor, enabled=True),
        )
        _HOST = host
        # Opt-in entry-point discovery: installed extension modules share the
        # exact pipeline/tracer/persistence the real sessions use.
        if (
            os.environ.get("DEEPCODE_EXTENSION_ENTRYPOINTS", "").strip().lower()
            in _TRUTHY
        ):
            try:
                for name in host.discover_and_register():
                    try:
                        host.load(name)
                    except Exception:  # noqa: BLE001 - one bad extension is isolated
                        from loguru import logger

                        logger.exception("extension module {} failed to load", name)
            except Exception:  # noqa: BLE001 - discovery must not break sessions
                from loguru import logger

                logger.exception("extension entry-point discovery failed")
        return host


# ---------------------------------------------------------------------------
# tracing / error funnel

def trace_enabled() -> bool:
    raw = os.environ.get("DEEPCODE_TRACE", "").strip().lower()
    if raw in _FALSY:
        return False
    if raw in _TRUTHY:
        return True
    try:
        profile = resolve_active_profile()
    except ProfileError:
        profile = None
    if profile is not None and not profile.telemetry:
        return False
    return True


@contextmanager
def trace_span(name: str, **attributes: Any) -> Iterator[Any]:
    """Record one span when tracing is enabled; never raises on hook errors."""
    if not trace_enabled():
        yield None
        return
    tracer = get_tracer()
    try:
        span = tracer.start_span(name, **attributes)
    except Exception:  # noqa: BLE001 - tracing must never break work
        yield None
        return
    try:
        yield span
    except BaseException:
        try:
            tracer.end_span(span, status="error")
        except Exception:  # noqa: BLE001
            pass
        raise
    else:
        try:
            tracer.end_span(span, status=getattr(span, "status", "ok"))
        except Exception:  # noqa: BLE001
            pass


def report_error(
    exception: BaseException | ErrorReport,
    *,
    tags: Mapping[str, str] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> FunnelResult | None:
    """Feed an error through the redacting, opt-in reporting funnel."""
    try:
        funnel = get_error_funnel()
        result = funnel.report(exception, tags=tags, extra=extra)
        decisions = getattr(funnel, "_decisions", None)
        if isinstance(decisions, list) and len(decisions) > _MAX_FUNNEL_DECISIONS:
            del decisions[: len(decisions) - _MAX_FUNNEL_DECISIONS]
        return result
    except Exception:  # noqa: BLE001 - telemetry must never break the caller
        return None


def flush_trace(
    path: str | Path | None = None, *, retention: str | None = None
) -> Path | None:
    """Export retained spans when DEEPCODE_TRACE_FILE (or path) is set."""
    target = path or os.environ.get("DEEPCODE_TRACE_FILE", "").strip()
    if not target:
        return None
    try:
        profile = resolve_active_profile()
    except ProfileError:
        profile = None
    if profile is not None and not profile.telemetry:
        return None
    mode = retention or (profile.retention if profile is not None else "keep_all")
    spans = list(get_tracer().spans)
    if mode == "failures_only":
        spans = [span for span in spans if span.status != "ok"]
    elif mode == "success_only":
        spans = [span for span in spans if span.status == "ok"]
    elif mode == "none":
        spans = []
    return get_tracer().export_jsonl(target, spans=spans)


def flush_trace_if_configured() -> Path | None:
    if not os.environ.get("DEEPCODE_TRACE_FILE", "").strip():
        return None
    return flush_trace()


# ---------------------------------------------------------------------------
# handoff

def _persist_handoff_artifact(target: str):
    def _accept(artifact: Artifact) -> HandoffReceipt:
        try:
            state = namespace("deepcode.handoff")
            record = artifact.to_dict()
            key = f"{artifact.kind}.{artifact.artifact_id}"
            state.set_string(key, json.dumps(record, ensure_ascii=False, default=str))
            state.set_string(
                "last",
                json.dumps(
                    {
                        "target": target,
                        "kind": artifact.kind,
                        "artifact_id": artifact.artifact_id,
                        "source": artifact.source,
                        "at": int(time.time()),
                    },
                    ensure_ascii=False,
                ),
            )
            return HandoffReceipt(target, artifact.artifact_id, True, "recorded")
        except Exception as exc:  # noqa: BLE001
            return HandoffReceipt(
                target, artifact.artifact_id, False, f"{type(exc).__name__}: {exc}"
            )

    return _accept


def get_handoff_registry() -> HandoffRegistry:
    global _HANDOFF
    with _LOCK:
        if _HANDOFF is None:
            registry = HandoffRegistry()
            for target in ("ledger", "report", "session"):
                registry.register_callable(
                    target, _persist_handoff_artifact(target)
                )
            _HANDOFF = registry
        return _HANDOFF


def send_handoff(
    target: str, kind: str, payload: Mapping[str, Any], *, source: str = "deepcode"
) -> HandoffReceipt:
    """Deliver one artifact to a built-in handoff target, never raising."""
    try:
        artifact = Artifact(kind=kind, payload=dict(payload), source=source)
        return get_handoff_registry().send_to(target, artifact)
    except (HandoffError, ValueError, TypeError) as exc:
        return HandoffReceipt(target, "", False, f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# doctor

def extension_doctor_report(
    *, mode: str = "desktop", config: Any | None = None
) -> dict[str, Any]:
    """Compact, credential-free extension platform status for ``deepcode doctor``."""
    errors: list[str] = []
    try:
        entitlements = Entitlements.from_env()
        host = get_extension_host()
        host_report = host.self_check()
    except Exception as exc:  # noqa: BLE001
        entitlements = None
        host_report = {}
        errors.append(f"extension host: {type(exc).__name__}: {exc}")
    bootstrap_report: dict[str, Any] = {}
    try:
        from core.extension_api.bootstrap import bootstrap

        result = bootstrap(
            [f"--mode={mode}"],
            entitlements=entitlements or Entitlements.from_env(),
        )
        bootstrap_report = result.to_dict()
        if not result.ok:
            errors.append("extension bootstrap probes failed")
    except Exception as exc:  # noqa: BLE001
        bootstrap_report = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        errors.append(f"extension bootstrap: {exc}")
    active_profile: dict[str, Any] | None = None
    try:
        profile = resolve_active_profile(config=config)
        active_profile = profile.to_dict() if profile is not None else None
    except ProfileError as exc:
        errors.append(f"profile: {exc}")
    persistence = get_persistence()
    extension_files = 0
    try:
        extension_dir = persistence.directory / "extensions"
        if extension_dir.is_dir():
            extension_files = sum(1 for p in extension_dir.glob("*.json") if p.is_file())
    except OSError:
        extension_files = 0
    funnel = get_error_funnel()
    tracer = get_tracer()
    try:
        run_info = {
            "enabled": trace_enabled(),
            "spans": len(tracer.spans),
            "trace_file": bool(os.environ.get("DEEPCODE_TRACE_FILE", "").strip()),
        }
    except Exception:  # noqa: BLE001
        run_info = {"enabled": False, "spans": 0, "trace_file": False}
    handoff = get_handoff_registry()
    return {
        "ok": not errors,
        "mode": mode,
        "edition": host_report.get("entitlements", {}).get("edition")
        if isinstance(host_report.get("entitlements"), Mapping)
        else "",
        "entitlements": host_report.get("entitlements", {}),
        "tokens": host_report.get("tokens", {}),
        "modules": {
            "registered": host_report.get("modules_registered", []),
            "loaded": host_report.get("modules_loaded", []),
        },
        "bridge": host_report.get("bridge", {}),
        "profiles": list(available_profiles()),
        "active_profile": active_profile,
        "bootstrap": {
            "ok": bool(bootstrap_report.get("ok")),
            "probes": bootstrap_report.get("probes", []),
            "modules": bootstrap_report.get("modules", []),
        },
        "persistence": {
            "directory": str(persistence.directory),
            "exists": persistence.directory.is_dir(),
            "extension_files": extension_files,
        },
        "tracer": run_info,
        "error_funnel": {
            "remote_enabled": bool(
                getattr(funnel.decider, "enabled", False)
            ),
            "decisions": len(funnel.decisions),
        },
        "handoff": {
            "targets": list(handoff.names()),
            "history": len(handoff.history()),
        },
        "rule_sandbox": {
            "enabled": bool(os.environ.get("DEEPCODE_JS_RULES", "").strip()),
        },
        "errors": errors,
    }


__all__ = [
    "current_analysis_profile",
    "extension_doctor_report",
    "flush_trace",
    "flush_trace_if_configured",
    "get_error_funnel",
    "get_extension_host",
    "get_handoff_registry",
    "get_intercept_pipeline",
    "get_persistence",
    "get_tracer",
    "namespace",
    "profile_permission_mode",
    "profile_runtime_defaults",
    "read_skill_policy_state",
    "record_plugin_state",
    "record_profile_runtime_state",
    "record_skill_policy_state",
    "report_error",
    "reset_runtime_bridge",
    "resolve_active_profile",
    "run_request_batch",
    "send_handoff",
    "session_intercept_hooks",
    "trace_enabled",
    "trace_span",
]
