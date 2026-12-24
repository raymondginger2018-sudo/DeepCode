"""A persisted lockfile for linked Agent Plugin installs.

The registry records *what is linked* (installation id, name, directory). It
deliberately does not record what the link resolved to, so a Plugin directory
that changes on disk — a new manifest version, an edited ``plugin.json``, a
deleted package — silently changes what every surface loads.

The lockfile pins the identity of each installation as it was last verified:
name, version, schema, source path and the manifest content hash
(``manifestRevision``). ``deepcode plugin lock --check`` reports plugins whose
pins moved, disappeared, or were added without a pin, which makes an
unreviewed Plugin change visible in CI. Writes are atomic and private, like the
registry beside it.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.config import deepcode_home
from core.plugins.domain import PluginRegistryError
from core.plugins.formats.agent_plugins_v1 import validate_plugin_name
from core.plugins.registry import _file_lock, _fsync_directory
from core.private_storage import ensure_private_directory, open_private_file

PLUGIN_LOCK_SCHEMA_VERSION = 1
MAX_LOCKED_PLUGINS = 256


@dataclass(frozen=True, slots=True)
class PluginLockEntry:
    installation_id: str
    name: str
    version: str | None
    source: str
    schema: str | None
    manifest_revision: str | None

    @classmethod
    def from_plugin(cls, plugin: Any) -> PluginLockEntry:
        """Pin the identity fields of a ``PluginInfo``-shaped object."""
        return cls(
            installation_id=str(plugin.id),
            name=str(plugin.name),
            version=plugin.version,
            source=str(plugin.path),
            schema=plugin.schema,
            manifest_revision=plugin.manifest_revision,
        )

    def as_json(self) -> dict[str, Any]:
        return {
            "installationId": self.installation_id,
            "name": self.name,
            "version": self.version,
            "source": self.source,
            "schema": self.schema,
            "manifestRevision": self.manifest_revision,
        }

    @classmethod
    def from_json(cls, raw: Any) -> PluginLockEntry:
        if not isinstance(raw, dict):
            raise PluginRegistryError("Plugin lockfile entries must be objects")
        installation_id = raw.get("installationId")
        name = raw.get("name")
        source = raw.get("source")
        if not isinstance(installation_id, str) or not installation_id:
            raise PluginRegistryError(
                "Plugin lockfile installationId must be a non-empty string"
            )
        try:
            validate_plugin_name(name)
        except ValueError as exc:
            raise PluginRegistryError(str(exc)) from exc
        if not isinstance(source, str) or not source.strip():
            raise PluginRegistryError(
                "Plugin lockfile source must be a non-empty string"
            )
        fields: dict[str, str | None] = {}
        for key in ("version", "schema", "manifestRevision"):
            value = raw.get(key)
            if value is not None and not isinstance(value, str):
                raise PluginRegistryError(
                    f"Plugin lockfile {key} must be a string or null"
                )
            fields[key] = value
        return cls(
            installation_id=installation_id,
            name=name,
            version=fields["version"],
            source=source,
            schema=fields["schema"],
            manifest_revision=fields["manifestRevision"],
        )


@dataclass(frozen=True, slots=True)
class PluginLockDrift:
    installation_id: str
    name: str
    fields: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PluginLockReport:
    path: str
    entries: tuple[PluginLockEntry, ...]
    # Recorded in the lockfile but no longer registered (removed by hand?).
    missing: tuple[str, ...]
    # Registered but never pinned (a registry older than this lockfile).
    untracked: tuple[str, ...]
    drift: tuple[PluginLockDrift, ...]

    @property
    def in_sync(self) -> bool:
        return not (self.missing or self.untracked or self.drift)


class PluginLockfile:
    """Atomic JSON pin of the resolved identity of every linked Plugin."""

    _thread_lock = threading.RLock()

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = (
            Path(path).expanduser().resolve(strict=False)
            if path is not None
            else deepcode_home() / "plugins" / "lock.json"
        )
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    def read(self) -> tuple[PluginLockEntry, ...]:
        if not self.path.is_file():
            return ()
        try:
            with self.path.open(encoding="utf-8") as stream:
                raw = json.load(stream)
        except (OSError, json.JSONDecodeError) as exc:
            raise PluginRegistryError(
                f"Invalid Plugin lockfile: {exc}"
            ) from exc
        return _parse_lock(raw)

    def write(self, plugins: Iterable[Any]) -> tuple[PluginLockEntry, ...]:
        """Pin every currently registered plugin, replacing stale pins."""
        entries = tuple(
            sorted(
                (PluginLockEntry.from_plugin(plugin) for plugin in plugins),
                key=lambda entry: entry.name,
            )
        )
        if len(entries) > MAX_LOCKED_PLUGINS:
            raise PluginRegistryError(
                f"Plugin lockfile exceeds {MAX_LOCKED_PLUGINS} entries"
            )
        ensure_private_directory(self.path.parent)
        with self._thread_lock, _file_lock(self.lock_path):
            self._replace(entries)
        return entries

    def check(
        self,
        plugins: Iterable[Any],
        *,
        recorded: tuple[PluginLockEntry, ...] | None = None,
    ) -> PluginLockReport:
        """Compare the live registry against the pins without writing."""
        pinned = self.read() if recorded is None else recorded
        pinned_by_id = {entry.installation_id: entry for entry in pinned}
        current = {str(plugin.id): plugin for plugin in plugins}

        missing = tuple(
            sorted(
                pinned_by_id[installation_id].name
                for installation_id in pinned_by_id.keys() - current.keys()
            )
        )
        untracked = tuple(
            sorted(
                str(current[installation_id].name)
                for installation_id in current.keys() - pinned_by_id.keys()
            )
        )
        drift: list[PluginLockDrift] = []
        for installation_id in pinned_by_id.keys() & current.keys():
            entry = pinned_by_id[installation_id]
            plugin = current[installation_id]
            changed = tuple(
                label
                for label, before, after in (
                    ("name", entry.name, str(plugin.name)),
                    ("version", entry.version, plugin.version),
                    ("source", entry.source, str(plugin.path)),
                    ("schema", entry.schema, plugin.schema),
                    (
                        "manifestRevision",
                        entry.manifest_revision,
                        plugin.manifest_revision,
                    ),
                )
                if before != after
            )
            if changed:
                drift.append(
                    PluginLockDrift(
                        installation_id=installation_id,
                        name=str(plugin.name),
                        fields=changed,
                    )
                )
        drift.sort(key=lambda item: item.name)
        return PluginLockReport(
            path=str(self.path),
            entries=pinned,
            missing=missing,
            untracked=untracked,
            drift=tuple(drift),
        )

    def _replace(self, entries: tuple[PluginLockEntry, ...]) -> None:
        value = {
            "schemaVersion": PLUGIN_LOCK_SCHEMA_VERSION,
            "plugins": [entry.as_json() for entry in entries],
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
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            _fsync_directory(self.path.parent)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def _parse_lock(raw: Any) -> tuple[PluginLockEntry, ...]:
    if not isinstance(raw, dict):
        raise PluginRegistryError("Plugin lockfile must contain a JSON object")
    if raw.get("schemaVersion") != PLUGIN_LOCK_SCHEMA_VERSION:
        raise PluginRegistryError(
            f"Unsupported Plugin lockfile schemaVersion: {raw.get('schemaVersion')!r}"
        )
    items = raw.get("plugins")
    if not isinstance(items, list):
        raise PluginRegistryError("Plugin lockfile plugins must be an array")
    if len(items) > MAX_LOCKED_PLUGINS:
        raise PluginRegistryError(
            f"Plugin lockfile exceeds {MAX_LOCKED_PLUGINS} entries"
        )
    entries = [PluginLockEntry.from_json(item) for item in items]
    installation_ids = {entry.installation_id for entry in entries}
    if len(installation_ids) != len(entries):
        raise PluginRegistryError("Duplicate Plugin lockfile installation IDs")
    names = {entry.name for entry in entries}
    if len(names) != len(entries):
        raise PluginRegistryError("Duplicate Plugin lockfile names")
    return tuple(entries)


__all__ = [
    "MAX_LOCKED_PLUGINS",
    "PLUGIN_LOCK_SCHEMA_VERSION",
    "PluginLockDrift",
    "PluginLockEntry",
    "PluginLockReport",
    "PluginLockfile",
]
