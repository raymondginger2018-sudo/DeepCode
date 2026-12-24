"""Claude Code plugin marketplaces (``.claude-plugin/marketplace.json``).

A marketplace is a directory (or a shallow git clone of one) that lists
installable plugins. Adding a marketplace never installs or activates a
plugin; ``install`` links one marketplace entry into the shared local plugin
registry. Remote marketplace repositories are cloned into
``<deepcode-home>/plugins/marketplaces/`` with depth 1.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.agent_runtime.processes import hidden_console_kwargs
from core.config import deepcode_home
from core.plugins.domain import PluginValidationError
from core.plugins.formats.agent_plugins_v1 import validate_plugin_name
from core.plugins.formats.claude_plugin import _contained_resource
from core.plugins.registry import _file_lock
from core.private_storage import ensure_private_directory, open_private_file

MARKETPLACE_SCHEMA_VERSION = 1
MAX_MARKETPLACES = 64
MAX_MARKETPLACE_PLUGINS = 512
MAX_MARKETPLACE_BYTES = 1024 * 1024
CLONE_TIMEOUT_SECONDS = 120

_REMOTE_SOURCE = re.compile(
    r"^(?:https?://|git@|ssh://|git://)"  # URL forms
    r"|^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"  # owner/repo shorthand
)
_MARKETPLACE_FILES = (
    Path(".claude-plugin") / "marketplace.json",
    Path("marketplace.json"),
)


@dataclass(frozen=True, slots=True)
class MarketplacePluginEntry:
    name: str
    source: str
    description: str = ""
    version: str | None = None
    path: Path | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Marketplace:
    name: str
    root: Path
    manifest_path: Path
    owner: str | None
    plugins: tuple[MarketplacePluginEntry, ...]
    revision: str
    diagnostics: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class MarketplaceRegistration:
    name: str
    path: Path


class MarketplaceError(ValueError):
    pass


class MarketplaceRegisteredError(MarketplaceError):
    pass


class MarketplaceNotFoundError(MarketplaceError):
    pass


def load_marketplace(root: str | Path) -> Marketplace:
    """Read and validate a marketplace manifest without installing anything."""

    try:
        base = Path(root).expanduser().resolve(strict=True)
    except OSError as exc:
        raise MarketplaceError(f"Marketplace directory is unavailable: {exc}") from exc
    if not base.is_dir():
        raise MarketplaceError("Marketplace source must be a directory")

    manifest_path: Path | None = None
    for relative in _MARKETPLACE_FILES:
        candidate = base / relative
        if candidate.is_file():
            manifest_path = candidate
            break
    if manifest_path is None:
        raise MarketplaceError(
            "Marketplace manifest is unavailable: expected "
            ".claude-plugin/marketplace.json"
        )
    try:
        manifest_path.resolve(strict=True).relative_to(base)
        payload = manifest_path.read_bytes()
    except (OSError, ValueError) as exc:
        raise MarketplaceError(f"Marketplace manifest is unavailable: {exc}") from exc
    if len(payload) > MAX_MARKETPLACE_BYTES:
        raise MarketplaceError(
            f"Marketplace manifest exceeds {MAX_MARKETPLACE_BYTES} bytes"
        )
    try:
        raw = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    except UnicodeDecodeError as exc:
        raise MarketplaceError("Marketplace manifest must be UTF-8 text") from exc
    except json.JSONDecodeError as exc:
        raise MarketplaceError(f"Invalid marketplace manifest: {exc}") from exc
    if not isinstance(raw, dict):
        raise MarketplaceError("Marketplace manifest must contain a JSON object")

    name = _required_string(raw, "name")
    try:
        validate_plugin_name(name)
    except PluginValidationError as exc:
        raise MarketplaceError(f"Invalid marketplace name: {exc}") from exc
    owner = _owner(raw.get("owner"))
    entries = raw.get("plugins")
    if not isinstance(entries, list):
        raise MarketplaceError("Marketplace plugins must be an array")
    if len(entries) > MAX_MARKETPLACE_PLUGINS:
        raise MarketplaceError(
            f"Marketplace may list at most {MAX_MARKETPLACE_PLUGINS} plugins"
        )

    plugins: list[MarketplacePluginEntry] = []
    diagnostics: list[str] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        try:
            parsed = _parse_entry(base, entry)
        except (MarketplaceError, PluginValidationError) as exc:
            diagnostics.append(f"Skipped marketplace plugin #{index + 1}: {exc}")
            continue
        if parsed.name in seen:
            diagnostics.append(
                f"Skipped duplicate marketplace plugin name: {parsed.name}"
            )
            continue
        seen.add(parsed.name)
        plugins.append(parsed)

    return Marketplace(
        name=name,
        root=base,
        manifest_path=manifest_path,
        owner=owner,
        plugins=tuple(plugins),
        revision=f"sha256:{hashlib.sha256(payload).hexdigest()}",
        diagnostics=tuple(diagnostics),
    )


def _parse_entry(base: Path, entry: Any) -> MarketplacePluginEntry:
    if not isinstance(entry, dict):
        raise MarketplaceError("entry must be an object")
    name = _required_string(entry, "name")
    validate_plugin_name(name)
    source = entry.get("source")
    if not isinstance(source, str) or not source.strip():
        raise MarketplaceError(f"{name}: source must be a non-empty string")
    description = entry.get("description", "")
    if not isinstance(description, str):
        raise MarketplaceError(f"{name}: description must be a string")
    version = entry.get("version")
    if version is not None and not isinstance(version, str):
        raise MarketplaceError(f"{name}: version must be a string")
    source = source.strip()

    path: Path | None = None
    error: str | None = None
    local_hint = source.startswith(("./", "../", "/")) or (base / source).exists()
    if _REMOTE_SOURCE.match(source) and not local_hint:
        error = "remote plugin sources are not supported; add the plugin directory"
    else:
        try:
            if os.path.isabs(source):
                path = Path(source).expanduser().resolve(strict=False)
            else:
                resource = _contained_resource(base, source)
                path = (base / resource).resolve(strict=False)
        except (OSError, ValueError) as exc:
            error = f"invalid source path: {exc}"
    return MarketplacePluginEntry(
        name=name,
        source=source,
        description=description,
        version=version,
        path=path,
        error=error,
    )


class LocalMarketplaceRegistry:
    """Persist the directories whose marketplace manifests were added."""

    _thread_lock = threading.RLock()

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = (
            Path(path).expanduser().resolve(strict=False)
            if path is not None
            else deepcode_home() / "plugins" / "marketplaces.json"
        )
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    def list(self) -> tuple[MarketplaceRegistration, ...]:
        if not self.path.is_file():
            return ()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MarketplaceError(f"Invalid marketplace registry: {exc}") from exc
        if not isinstance(raw, dict):
            raise MarketplaceError("Marketplace registry must contain a JSON object")
        if raw.get("schemaVersion") != MARKETPLACE_SCHEMA_VERSION:
            raise MarketplaceError(
                "Unsupported marketplace registry schemaVersion: "
                f"{raw.get('schemaVersion')!r}"
            )
        entries = raw.get("marketplaces")
        if not isinstance(entries, list):
            raise MarketplaceError("Marketplace registry entries must be an array")
        if len(entries) > MAX_MARKETPLACES:
            raise MarketplaceError(
                f"Marketplace registry exceeds {MAX_MARKETPLACES} entries"
            )
        result: list[MarketplaceRegistration] = []
        names: set[str] = set()
        for item in entries:
            if not isinstance(item, dict):
                raise MarketplaceError("Marketplace registry entries must be objects")
            name = item.get("name")
            path = item.get("path")
            if not isinstance(name, str) or not isinstance(path, str) or not path:
                raise MarketplaceError("Marketplace registry entry is incomplete")
            validate_plugin_name(name)
            if name in names:
                raise MarketplaceError(f"Duplicate marketplace name: {name}")
            names.add(name)
            result.append(
                MarketplaceRegistration(
                    name,
                    Path(path).expanduser().resolve(strict=False),
                )
            )
        return tuple(result)

    def add(self, source: str) -> Marketplace:
        """Add a local marketplace directory or shallow-clone a git repository."""

        source = (source or "").strip()
        if not source:
            raise MarketplaceError("Marketplace source must not be empty")

        local_source = Path(source).expanduser()
        created_clone: Path | None = None
        if not local_source.is_dir() and _REMOTE_SOURCE.match(source):
            clone_url = (
                f"https://github.com/{source}.git"
                if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", source)
                else source
            )
            target = self._clone_target(clone_url)
            if target.exists():
                raise MarketplaceError(
                    f"Marketplace clone already exists: {target}"
                )
            ensure_private_directory(target.parent)
            _git_clone(clone_url, target)
            created_clone = target
            marketplace = load_marketplace(target)
        else:
            marketplace = load_marketplace(source)

        registration = MarketplaceRegistration(marketplace.name, marketplace.root)
        try:
            self._mutate(
                lambda current: _add_registration(current, registration, marketplace)
            )
        except Exception:
            if created_clone is not None:
                shutil.rmtree(created_clone, ignore_errors=True)
            raise
        return marketplace

    def remove(self, selector: str) -> MarketplaceRegistration:
        removed: MarketplaceRegistration | None = None

        def mutate(
            current: list[MarketplaceRegistration],
        ) -> list[MarketplaceRegistration]:
            nonlocal removed
            removed = next(
                (
                    item
                    for item in current
                    if item.name == selector or str(item.path) == selector
                ),
                None,
            )
            if removed is None:
                raise MarketplaceNotFoundError(
                    f"Marketplace is not registered: {selector}"
                )
            return [item for item in current if item.name != removed.name]

        self._mutate(mutate)
        assert removed is not None
        return removed

    def _clone_target(self, url: str) -> Path:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", url.rstrip("/").rsplit("/", 1)[-1])
        slug = slug.removesuffix(".git") or "marketplace"
        return self.path.parent / "marketplaces" / slug[:64]

    def _mutate(
        self,
        operation: Any,
    ) -> None:
        ensure_private_directory(self.path.parent)
        with self._thread_lock, _file_lock(self.lock_path):
            updated = operation(list(self.list()))
            self._replace(tuple(updated))

    def _replace(self, registrations: tuple[MarketplaceRegistration, ...]) -> None:
        value = {
            "schemaVersion": MARKETPLACE_SCHEMA_VERSION,
            "marketplaces": [
                {"name": item.name, "path": str(item.path)}
                for item in registrations
            ],
        }
        payload = (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        descriptor = open_private_file(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def _add_registration(
    current: list[MarketplaceRegistration],
    registration: MarketplaceRegistration,
    marketplace: Marketplace,
) -> list[MarketplaceRegistration]:
    if marketplace.diagnostics and not marketplace.plugins:
        raise MarketplaceError(
            "Marketplace has no installable plugins: "
            + "; ".join(marketplace.diagnostics[:3])
        )
    if any(item.name == registration.name for item in current):
        raise MarketplaceRegisteredError(
            f"Marketplace is already registered: {registration.name}"
        )
    if any(item.path == registration.path for item in current):
        raise MarketplaceRegisteredError(
            f"Marketplace directory is already registered: {registration.path}"
        )
    if len(current) >= MAX_MARKETPLACES:
        raise MarketplaceError(
            f"Marketplace registry is limited to {MAX_MARKETPLACES} entries"
        )
    return [*current, registration]


def _git_clone(url: str, target: Path) -> None:
    environment = dict(os.environ)
    environment["GIT_TERMINAL_PROMPT"] = "0"
    try:
        completed = subprocess.run(
            ["git", "clone", "--depth", "1", "--", url, str(target)],
            capture_output=True,
            text=True,
            timeout=CLONE_TIMEOUT_SECONDS,
            env=environment,
            check=False,
            **hidden_console_kwargs(),
        stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MarketplaceError(f"Unable to clone marketplace: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[:500]
        raise MarketplaceError(f"Unable to clone marketplace: {detail}")


def _required_string(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise MarketplaceError(f"Marketplace {key} must be a non-empty string")
    return value


def _owner(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        name = value.get("name")
        if name is not None and not isinstance(name, str):
            raise MarketplaceError("Marketplace owner name must be a string")
        return name
    raise MarketplaceError("Marketplace owner must be a string or object")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise MarketplaceError(f"Duplicate key in marketplace manifest: {key}")
        value[key] = item
    return value


__all__ = [
    "LocalMarketplaceRegistry",
    "MARKETPLACE_SCHEMA_VERSION",
    "Marketplace",
    "MarketplaceError",
    "MarketplaceNotFoundError",
    "MarketplacePluginEntry",
    "MarketplaceRegisteredError",
    "MarketplaceRegistration",
    "load_marketplace",
]
