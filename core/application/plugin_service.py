"""Frontend-neutral management of the local Agent Plugin registry."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from loguru import logger

from core.application.errors import (
    ConflictError,
    InvalidArgumentError,
    PluginNotFoundError,
)
from core.plugins.domain import (
    PluginAlreadyRegisteredError,
    PluginComponent,
    PluginDiagnostic,
    PluginLoadResult,
    PluginRegistrationNotFoundError,
    PluginRegistryError,
    PluginSnapshot,
)
from core.plugins.host import LocalPluginHost
from core.plugins.lockfile import PluginLockfile, PluginLockReport
from core.plugins.marketplace import (
    LocalMarketplaceRegistry,
    Marketplace,
    MarketplaceError,
    MarketplaceNotFoundError,
    MarketplacePluginEntry,
    MarketplaceRegisteredError,
    load_marketplace,
)
from core.plugins.resolver import resolve_plugin


@dataclass(frozen=True, slots=True)
class PluginDiagnosticInfo:
    code: str
    severity: str
    message: str
    component: str | None
    resource: str | None


@dataclass(frozen=True, slots=True)
class PluginComponentInfo:
    kind: str
    status: str
    resource: str | None
    item_count: int | None
    diagnostics: tuple[PluginDiagnosticInfo, ...]


@dataclass(frozen=True, slots=True)
class PluginInfo:
    id: str
    name: str
    version: str | None
    description: str
    status: str
    enabled: bool
    source: str
    path: str
    schema: str | None
    manifest_path: str
    manifest_revision: str | None
    components: tuple[PluginComponentInfo, ...]
    diagnostics: tuple[PluginDiagnosticInfo, ...]
    error: str | None


@dataclass(frozen=True, slots=True)
class PluginDiscovery:
    plugins: tuple[PluginInfo, ...]
    diagnostics: tuple[PluginDiagnosticInfo, ...]
    revision: str


@dataclass(frozen=True, slots=True)
class MarketplacePluginInfo:
    name: str
    description: str
    version: str | None
    source: str
    path: str | None
    error: str | None


@dataclass(frozen=True, slots=True)
class MarketplaceInfo:
    name: str
    path: str
    owner: str | None
    plugins: tuple[MarketplacePluginInfo, ...]
    diagnostics: tuple[str, ...]
    error: str | None = None


@dataclass(frozen=True, slots=True)
class MarketplaceDiscovery:
    marketplaces: tuple[MarketplaceInfo, ...]


class PluginService:
    def __init__(
        self,
        host: LocalPluginHost,
        *,
        marketplaces: LocalMarketplaceRegistry | None = None,
        lockfile: PluginLockfile | None = None,
    ) -> None:
        self.host = host
        self.marketplaces_registry = marketplaces or LocalMarketplaceRegistry(
            host.registry.path.parent / "marketplaces.json"
        )
        self.lockfile = lockfile or PluginLockfile(
            host.registry.path.parent / "lock.json"
        )

    def list(self) -> PluginDiscovery:
        return _discovery(self.host.snapshot())

    def lock_status(self) -> PluginLockReport:
        """Compare the live registry with the persisted pins (read-only)."""
        return self.lockfile.check(self.list().plugins)

    def write_lock(self) -> PluginLockReport:
        """Pin the current resolved identity of every registered Plugin."""
        discovery = self.list()
        self.lockfile.write(discovery.plugins)
        return self.lockfile.check(discovery.plugins)

    def _sync_lock(self, discovery: PluginDiscovery) -> None:
        """Keep pins fresh on install/remove; a failed pin must not undo them."""
        try:
            self.lockfile.write(discovery.plugins)
        except (OSError, PluginRegistryError) as exc:
            logger.warning("Plugin lockfile could not be updated: {}", exc)
        self._mirror_state(discovery)

    @staticmethod
    def _mirror_state(discovery: PluginDiscovery) -> None:
        try:
            from core.extension_api.runtime_bridge import record_plugin_state

            record_plugin_state(discovery.plugins)
        except Exception:  # noqa: BLE001 - state mirroring is best effort
            pass

    def add(self, path: str) -> PluginDiscovery:
        try:
            plugin = resolve_plugin(path)
            self.host.registry.add(plugin)
            discovery = _discovery(self.host.refresh())
            self._sync_lock(discovery)
            return discovery
        except PluginAlreadyRegisteredError as exc:
            raise ConflictError(str(exc)) from exc
        except ValueError as exc:
            raise InvalidArgumentError(str(exc)) from exc

    def set_enabled(self, plugin_id: str, *, enabled: bool) -> PluginDiscovery:
        try:
            self.host.registry.set_enabled(plugin_id, enabled)
            discovery = _discovery(self.host.refresh())
            self._mirror_state(discovery)
            return discovery
        except PluginRegistrationNotFoundError as exc:
            raise PluginNotFoundError(str(exc)) from exc
        except ValueError as exc:
            raise InvalidArgumentError(str(exc)) from exc

    def remove(self, plugin_id: str) -> PluginInfo:
        current = next(
            (
                plugin
                for plugin in self.list().plugins
                if plugin.id == plugin_id or plugin.name == plugin_id
            ),
            None,
        )
        if current is None:
            raise PluginNotFoundError(f"Plugin is not registered: {plugin_id}")
        try:
            self.host.registry.remove(current.id)
            self._sync_lock(_discovery(self.host.refresh()))
        except PluginRegistrationNotFoundError as exc:
            raise PluginNotFoundError(str(exc)) from exc
        except ValueError as exc:
            raise InvalidArgumentError(str(exc)) from exc
        return current

    def marketplaces(self) -> MarketplaceDiscovery:
        return _marketplace_discovery(self.marketplaces_registry.list())

    def add_marketplace(self, source: str) -> MarketplaceDiscovery:
        try:
            self.marketplaces_registry.add(source)
        except MarketplaceRegisteredError as exc:
            raise ConflictError(str(exc)) from exc
        except (MarketplaceError, OSError, ValueError) as exc:
            raise InvalidArgumentError(str(exc)) from exc
        return self.marketplaces()

    def remove_marketplace(self, selector: str) -> MarketplaceDiscovery:
        try:
            self.marketplaces_registry.remove(selector)
        except MarketplaceNotFoundError as exc:
            raise PluginNotFoundError(str(exc)) from exc
        except (MarketplaceError, OSError, ValueError) as exc:
            raise InvalidArgumentError(str(exc)) from exc
        return self.marketplaces()

    def install(
        self,
        plugin: str,
        marketplace: str | None = None,
    ) -> PluginDiscovery:
        """Install one marketplace plugin entry into the shared registry."""

        name = (plugin or "").strip()
        marketplace_name = (marketplace or "").strip() or None
        if not name:
            raise InvalidArgumentError("Plugin name must not be empty")
        if marketplace_name is None and "@" in name:
            name, _, marketplace_name = name.rpartition("@")
            name = name.strip()
            marketplace_name = marketplace_name.strip() or None

        registrations = self.marketplaces_registry.list()
        if marketplace_name is not None and not any(
            item.name == marketplace_name for item in registrations
        ):
            raise InvalidArgumentError(
                f"Marketplace is not registered: {marketplace_name}"
            )
        candidates: list[tuple[Marketplace, MarketplacePluginEntry]] = []
        for registration in registrations:
            if marketplace_name is not None and registration.name != marketplace_name:
                continue
            try:
                loaded = load_marketplace(registration.path)
            except MarketplaceError:
                continue
            entry = next(
                (item for item in loaded.plugins if item.name == name),
                None,
            )
            if entry is not None:
                candidates.append((loaded, entry))
        if not candidates:
            where = (
                f" in marketplace {marketplace_name!r}"
                if marketplace_name is not None
                else ""
            )
            raise PluginNotFoundError(f"Plugin is not listed{where}: {name}")
        if len(candidates) > 1:
            names = ", ".join(loaded.name for loaded, _ in candidates)
            raise InvalidArgumentError(
                f"Plugin {name!r} is listed by multiple marketplaces ({names}); "
                "use /plugin install <name>@<marketplace>"
            )
        loaded, entry = candidates[0]
        if entry.path is None:
            raise InvalidArgumentError(
                entry.error or f"Marketplace plugin {name!r} has no local source"
            )
        if not entry.path.is_dir():
            raise InvalidArgumentError(
                f"Marketplace plugin directory is unavailable: {entry.path}"
            )
        try:
            resolved = resolve_plugin(entry.path)
            self.host.registry.add(resolved)
            discovery = _discovery(self.host.refresh())
            self._sync_lock(discovery)
            return discovery
        except PluginAlreadyRegisteredError as exc:
            raise ConflictError(str(exc)) from exc
        except ValueError as exc:
            raise InvalidArgumentError(str(exc)) from exc

    def subscribe_changes(self, listener: Callable[[PluginDiscovery], None]) -> int:
        return self.host.subscribe(lambda snapshot: listener(_discovery(snapshot)))

    def unsubscribe_changes(self, token: int) -> None:
        self.host.unsubscribe(token)

    def close(self) -> None:
        self.host.close()


def _marketplace_discovery(
    registrations,
) -> MarketplaceDiscovery:
    marketplaces: list[MarketplaceInfo] = []
    for registration in registrations:
        try:
            loaded = load_marketplace(registration.path)
        except (MarketplaceError, OSError, ValueError) as exc:
            marketplaces.append(
                MarketplaceInfo(
                    name=registration.name,
                    path=str(registration.path),
                    owner=None,
                    plugins=(),
                    diagnostics=(),
                    error=str(exc)[:2_000],
                )
            )
            continue
        marketplaces.append(_marketplace_info(loaded))
    return MarketplaceDiscovery(tuple(marketplaces))


def _marketplace_info(marketplace: Marketplace) -> MarketplaceInfo:
    return MarketplaceInfo(
        name=marketplace.name,
        path=str(marketplace.root),
        owner=marketplace.owner,
        plugins=tuple(_marketplace_plugin_info(item) for item in marketplace.plugins),
        diagnostics=marketplace.diagnostics,
    )


def _marketplace_plugin_info(entry: MarketplacePluginEntry) -> MarketplacePluginInfo:
    return MarketplacePluginInfo(
        name=entry.name,
        description=entry.description,
        version=entry.version,
        source=entry.source,
        path=str(entry.path) if entry.path is not None else None,
        error=entry.error,
    )


def _discovery(snapshot: PluginSnapshot) -> PluginDiscovery:
    return PluginDiscovery(
        plugins=tuple(_plugin_info(result) for result in snapshot.plugins),
        diagnostics=tuple(_diagnostic_info(item) for item in snapshot.diagnostics),
        revision=snapshot.revision,
    )


def _plugin_info(result: PluginLoadResult) -> PluginInfo:
    registration = result.registration
    plugin = result.plugin
    metadata = plugin.package.metadata if plugin is not None else None
    return PluginInfo(
        id=registration.installation_id,
        name=metadata.name if metadata is not None else registration.name,
        version=metadata.version if metadata is not None else None,
        description=metadata.description if metadata is not None else "",
        status=result.status.value,
        enabled=registration.enabled,
        source=registration.source.kind.value,
        path=str(registration.source.path),
        schema=plugin.package.schema if plugin is not None else None,
        manifest_path=str(
            plugin.manifest_path
            if plugin is not None
            else registration.source.path / "plugin.json"
        ),
        manifest_revision=(
            plugin.package.manifest_revision if plugin is not None else None
        ),
        components=(
            tuple(_component_info(component) for component in plugin.package.components)
            if plugin is not None
            else ()
        ),
        diagnostics=tuple(_diagnostic_info(item) for item in result.diagnostics),
        error=result.error,
    )


def _component_info(component: PluginComponent) -> PluginComponentInfo:
    return PluginComponentInfo(
        kind=component.kind.value,
        status=component.status.value,
        resource=component.resource.value if component.resource is not None else None,
        item_count=component.item_count,
        diagnostics=tuple(_diagnostic_info(item) for item in component.diagnostics),
    )


def _diagnostic_info(diagnostic: PluginDiagnostic) -> PluginDiagnosticInfo:
    return PluginDiagnosticInfo(
        code=diagnostic.code,
        severity=diagnostic.severity.value,
        message=diagnostic.message,
        component=(
            diagnostic.component.value if diagnostic.component is not None else None
        ),
        resource=diagnostic.resource,
    )


__all__ = [
    "MarketplaceDiscovery",
    "MarketplaceInfo",
    "MarketplacePluginInfo",
    "PluginComponentInfo",
    "PluginDiagnosticInfo",
    "PluginDiscovery",
    "PluginInfo",
    "PluginService",
]
