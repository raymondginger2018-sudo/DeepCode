"""Stable extension facade + module host (Burp ``MontoyaApi`` model).

One narrow :class:`DeepCodeApi` facade exposes domain services to extensions;
each extension receives a scope so every registration it makes is revoked on
unload. Modules are discovered (entry points or explicit registration),
resolved through a tiny service container, capability-checked against the
host's :class:`Entitlements`, initialized, and can be hot-unloaded.
"""

from __future__ import annotations

import importlib.metadata
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, Self, runtime_checkable

from loguru import logger

from core.extension_api.ai import AiService
from core.extension_api.bootstrap import ExecutionMode
from core.extension_api.bridge import CapabilityBridge
from core.extension_api.capabilities import (
    CapabilityDeniedError,
    EnhancedCapability,
    Entitlements,
)
from core.extension_api.entitlements import EntitlementMatrix
from core.extension_api.execution import (
    RequestExecutionEngine,
    Retention,
    TaskExecutionEngine,
)
from core.extension_api.handoff import HandoffRegistry
from core.extension_api.intercept import InterceptPipeline
from core.extension_api.persistence import PersistedObject, Persistence, Preferences
from core.extension_api.profiles import (
    Profile,
    available_profiles,
    load_profile,
    load_profile_file,
)
from core.extension_api.registration import (
    ExtensionUnloadingHandler,
    Registration,
    RegistrationScope,
)
from core.extension_api.shell import ShellExecutor
from core.extension_api.telemetry import Tracer

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ENTRY_POINT_GROUP = "deepcode.extensions"
_UNSET = object()


class ExtensionError(RuntimeError):
    """Base error for extension loading and registration."""


class ExtensionNotFoundError(ExtensionError):
    pass


class ServiceNotFoundError(ExtensionError):
    pass


class ServiceContainer:
    """Minimal name → factory/instance container (explicit, no magic)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._factories: dict[str, tuple[Callable[[], Any], bool]] = {}
        self._instances: dict[str, Any] = {}

    def register(
        self, name: str, factory: Callable[[], Any], *, singleton: bool = True
    ) -> Registration:
        if not name or not callable(factory):
            raise ValueError("service needs a non-empty name and callable factory")
        with self._lock:
            self._factories[name] = (factory, singleton)
            self._instances.pop(name, None)

        def _revoke() -> None:
            with self._lock:
                self._factories.pop(name, None)
                self._instances.pop(name, None)

        return Registration(_revoke=_revoke, name=f"service:{name}")

    def register_instance(self, name: str, instance: Any) -> Registration:
        if not name:
            raise ValueError("service name must be non-empty")
        with self._lock:
            self._instances[name] = instance
            self._factories.pop(name, None)

        def _revoke() -> None:
            with self._lock:
                self._instances.pop(name, None)

        return Registration(_revoke=_revoke, name=f"service:{name}")

    def resolve(self, name: str) -> Any:
        with self._lock:
            if name in self._instances:
                return self._instances[name]
            entry = self._factories.get(name)
            if entry is None:
                raise ServiceNotFoundError(f"service not registered: {name}")
            factory, singleton = entry
        value = factory()
        if singleton:
            with self._lock:
                if name in self._factories and self._factories[name][0] is factory:
                    self._instances[name] = value
        return value

    def has(self, name: str) -> bool:
        with self._lock:
            return name in self._instances or name in self._factories

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(set(self._instances) | set(self._factories)))


@runtime_checkable
class Extension(Protocol):
    def initialize(self, api: DeepCodeApi) -> None: ...


class ExtensionBase:
    """Optional convenience base; subclasses just implement ``initialize``."""

    def enhanced_capabilities(self) -> frozenset[EnhancedCapability]:
        return frozenset()

    def initialize(self, api: DeepCodeApi) -> None:  # pragma: no cover - abstract
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class ExtensionModule:
    name: str
    factory: Callable[[], Any] | Any
    version: str = "0.1.0"
    description: str = ""
    capabilities: frozenset[EnhancedCapability] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME_RE.match(self.name):
            raise ExtensionError(
                "module name must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}"
            )
        if not callable(self.factory) and not hasattr(self.factory, "initialize"):
            raise ExtensionError("module factory must be callable or an Extension")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "capabilities": sorted(c.value for c in self.capabilities),
        }


@dataclass
class _LoadedExtension:
    module: ExtensionModule
    extension: Any
    api: DeepCodeApi
    scope: RegistrationScope


class _UnloadCallback:
    def __init__(self, callback: Callable[[], None]) -> None:
        self._callback = callback

    def extension_unloading(self) -> None:
        self._callback()


class ProfileCatalog:
    """Read-only view over built-in and external JSON profiles."""

    def available(self) -> tuple[str, ...]:
        return available_profiles()

    def load(self, name: str) -> Profile:
        return load_profile(name)

    def load_file(self, path: str | Any) -> Profile:
        return load_profile_file(path)


class _ShellAccess:
    """Shell facade that enforces the DANGEROUS_SHELL capability on the string API."""

    def __init__(self, executor: ShellExecutor, api: DeepCodeApi) -> None:
        self._executor = executor
        self._api = api

    def execute(self, *args: str, **kwargs: Any) -> Any:
        return self._executor.execute(*args, **kwargs)

    def dangerously_execute(self, command: str, **kwargs: Any) -> Any:
        self._api.require(EnhancedCapability.DANGEROUS_SHELL)
        return self._executor.dangerously_execute(command, **kwargs)


class DeepCodeApi:
    """The single stable façade handed to every extension's ``initialize``."""

    def __init__(
        self,
        host: ExtensionHost,
        scope: RegistrationScope,
        capabilities: frozenset[EnhancedCapability],
    ) -> None:
        self._host = host
        self._scope = scope
        self.capabilities = capabilities

    @property
    def extension_name(self) -> str:
        return self._scope.owner

    @property
    def host(self) -> ExtensionHost:
        return self._host

    @property
    def intercept(self) -> InterceptPipeline:
        return self._host.pipeline

    @property
    def persistence(self) -> Persistence:
        return self._host.persistence

    def extension_data(self) -> PersistedObject:
        return self._host.persistence.extension_data(self.extension_name)

    def preferences(self) -> Preferences:
        return self._host.persistence.preferences()

    def new_graph(self, meta: Mapping[str, Any] | None = None) -> Any:
        from core.extension_api.graph import AnalysisGraph

        return AnalysisGraph(meta=meta)

    @property
    def profiles(self) -> ProfileCatalog:
        return self._host.profile_catalog

    @property
    def tracer(self) -> Tracer:
        return self._host.tracer

    @property
    def handoff(self) -> HandoffRegistry:
        return self._host.handoff

    @property
    def shell(self) -> _ShellAccess:
        return _ShellAccess(self._host.shell, self)

    @property
    def cdp(self) -> Any:
        """A typed loopback CDP client (requires the BROWSER_CDP capability)."""
        self.require(EnhancedCapability.BROWSER_CDP)
        from core.extension_api.cdp import CdpClient

        return CdpClient()

    @property
    def ai(self) -> AiService:
        self.require(EnhancedCapability.AI_FEATURES)
        return self._host.ai_service

    @property
    def services(self) -> ServiceContainer:
        return self._host.services

    @property
    def bridge(self) -> CapabilityBridge:
        return self._host.bridge

    @property
    def execution_mode(self) -> ExecutionMode:
        return self._host.execution_mode

    def create_request_engine(self, sender: Callable[[Any], Any], *,
                              retention: Retention = Retention.KEEP_ALL,
                              timeout: float | None = None,
                              pool: Any = None) -> RequestExecutionEngine:
        return RequestExecutionEngine(sender, pool=pool, task_engine=self._host.task_engine,
                                      retention=retention, default_timeout=timeout)

    def log(self, message: str) -> None:
        self._host.log(self.extension_name, message)

    def register(self, registration: Registration) -> Registration:
        return self._scope.track(registration)

    def on_unload(self, handler: ExtensionUnloadingHandler | Callable[[], None]) -> Registration:
        if not callable(getattr(handler, "extension_unloading", None)):
            if not callable(handler):
                raise TypeError("on_unload expects a callable or unloading handler")
            handler = _UnloadCallback(handler)
        return self._scope.add_unloading_handler(handler)

    def require(self, capability: EnhancedCapability) -> None:
        if capability not in self.capabilities:
            raise CapabilityDeniedError(capability, self.extension_name)
        self._host.entitlements.require(capability, self.extension_name)


class ExtensionHost:
    """Module registry + dependency container + lifecycle owner."""

    def __init__(
        self,
        *,
        entitlements: Entitlements | None = None,
        services: ServiceContainer | None = None,
        pipeline: InterceptPipeline | None = None,
        persistence: Persistence | None = None,
        tracer: Tracer | None = None,
        handoff: HandoffRegistry | None = None,
        shell: ShellExecutor | None = None,
        ai_service: AiService | None = None,
        log_sink: Callable[[str, str], None] | None = None,
        execution_mode: ExecutionMode = ExecutionMode.DESKTOP) -> None:
        self.entitlements = entitlements or Entitlements.from_env()
        self.execution_mode = execution_mode
        self.bridge = CapabilityBridge()
        self.services = services or ServiceContainer()
        self.pipeline = pipeline or InterceptPipeline()
        self._persistence = persistence
        self.tracer = tracer or Tracer()
        self.handoff = handoff or HandoffRegistry()
        self.shell = shell or ShellExecutor()
        self.ai_service = ai_service or AiService()
        self.task_engine = TaskExecutionEngine()
        self.profile_catalog = ProfileCatalog()
        self._log_sink = log_sink
        self._lock = threading.RLock()
        self._modules: dict[str, ExtensionModule] = {}
        self._order: list[str] = []
        self._loaded: dict[str, _LoadedExtension] = {}

    @property
    def persistence(self) -> Persistence:
        if self._persistence is None:
            self._persistence = Persistence()
        return self._persistence

    def log(self, extension: str, message: str) -> None:
        if self._log_sink is not None:
            self._log_sink(extension, message)
        else:
            logger.info("[extension:{}] {}", extension, message)

    def register_module(self, module: ExtensionModule) -> Registration:
        if not isinstance(module, ExtensionModule):
            raise TypeError("register_module expects an ExtensionModule")
        with self._lock:
            if module.name in self._modules:
                raise ExtensionError(f"module already registered: {module.name}")
            missing = self.entitlements.missing(module.capabilities)
            if missing:
                cap = min(missing, key=lambda c: c.value)
                raise CapabilityDeniedError(cap, module.name)
            self._modules[module.name] = module
            self._order.append(module.name)

        def _revoke() -> None:
            self.unload(module.name)
            with self._lock:
                self._modules.pop(module.name, None)
                if module.name in self._order:
                    self._order.remove(module.name)

        return Registration(_revoke=_revoke, name=f"module:{module.name}")

    def load(self, name: str) -> DeepCodeApi:
        with self._lock:
            if name in self._loaded:
                return self._loaded[name].api
            module = self._modules.get(name)
            if module is None:
                raise ExtensionNotFoundError(f"module not registered: {name}")
        factory = module.factory
        extension = factory() if callable(factory) else factory
        if not callable(getattr(extension, "initialize", None)):
            raise ExtensionError(f"module {name!r} did not produce an Extension")
        declared_fn = getattr(extension, "enhanced_capabilities", None)
        declared = frozenset(declared_fn()) if callable(declared_fn) else frozenset()
        required = frozenset(module.capabilities) | declared
        missing = self.entitlements.missing(required)
        if missing:
            cap = min(missing, key=lambda c: c.value)
            raise CapabilityDeniedError(cap, name)
        scope = RegistrationScope(name)
        api = DeepCodeApi(self, scope, required)
        try:
            extension.initialize(api)
        except BaseException:
            scope.deregister_all()
            raise
        with self._lock:
            self._loaded[name] = _LoadedExtension(module, extension, api, scope)
        return api

    def unload(self, name: str) -> bool:
        with self._lock:
            loaded = self._loaded.pop(name, None)
        if loaded is None:
            return False
        loaded.scope.deregister_all()
        return True

    def is_loaded(self, name: str) -> bool:
        with self._lock:
            return name in self._loaded

    def loaded_names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(n for n in self._order if n in self._loaded)

    def module_names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._order)

    def api(self, name: str) -> DeepCodeApi | None:
        with self._lock:
            loaded = self._loaded.get(name)
        return loaded.api if loaded else None

    def shutdown(self) -> None:
        with self._lock:
            names = list(reversed(self._order))
        for name in names:
            self.unload(name)

    def self_check(self) -> dict[str, Any]:
        """Actionable runtime report: mode, entitlements, tokens, bridge, modules."""
        matrix = EntitlementMatrix.from_entitlements(self.entitlements)
        return {"execution_mode": self.execution_mode.value,
                "entitlements": self.entitlements.to_dict(), "tokens": matrix.self_check(),
                "bridge": self.bridge.diagnostics(),
                "modules_registered": list(self.module_names()),
                "modules_loaded": list(self.loaded_names())}

    def discover_entry_points(
        self, group: str = _ENTRY_POINT_GROUP
    ) -> list[ExtensionModule]:
        found: list[ExtensionModule] = []
        try:
            entry_points = importlib.metadata.entry_points(group=group)
        except Exception:  # noqa: BLE001 - metadata unavailable in source checkouts
            return found
        for entry_point in entry_points:
            try:
                loaded = entry_point.load()
            except Exception:  # noqa: BLE001 - one bad plugin must not hide others
                logger.exception(
                    "failed to load extension entry point {}", entry_point.name
                )
                continue
            if callable(loaded) and not isinstance(loaded, ExtensionModule):
                try:
                    loaded = loaded()
                except Exception:  # noqa: BLE001
                    logger.exception("failed to build extension {}", entry_point.name)
                    continue
            if isinstance(loaded, ExtensionModule):
                found.append(loaded)
            elif isinstance(loaded, Iterable):
                found.extend(
                    item for item in loaded if isinstance(item, ExtensionModule)
                )
        return found

    def discover_and_register(self, group: str = _ENTRY_POINT_GROUP) -> tuple[str, ...]:
        names: list[str] = []
        for module in self.discover_entry_points(group):
            if module.name in self._modules:
                continue
            self.register_module(module)
            names.append(module.name)
        return tuple(names)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.shutdown()


__all__ = [
    "DeepCodeApi", "Extension", "ExtensionBase", "ExtensionError", "ExtensionHost",
    "ExtensionModule", "ExtensionNotFoundError", "ProfileCatalog",
    "ServiceContainer", "ServiceNotFoundError",
]
