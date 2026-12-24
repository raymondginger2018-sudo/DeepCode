"""Namespaced, strongly-typed extension persistence (Burp ``Persistence``).

Every extension gets its own tree under ``extensions/<name>.json`` so two
extensions can never collide on a shared key. Values are stored in typed
buckets instead of one untyped bag, and project-level vs user-level options
can be exported to and imported from a single JSON envelope.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.config import deepcode_home

_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SCHEMA_VERSION = 1
_TYPED_BUCKETS = ("strings", "booleans", "integers", "floats", "bytes")


class PersistenceError(ValueError):
    """Invalid persistence namespace or payload."""


def _validate_namespace(name: str) -> str:
    if not isinstance(name, str) or not _NAMESPACE_RE.match(name):
        raise PersistenceError(
            "extension namespace must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}: "
            f"{name!r}"
        )
    return name


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_json(path: Path) -> Any:
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, json.JSONDecodeError) as exc:
        raise PersistenceError(f"cannot read {path.name}: {exc}") from exc


class _TypedStore:
    """Strongly typed key store with one bucket per value type."""

    _kind = "store"

    def __init__(self, on_change: Callable[[], None] | None = None) -> None:
        self._lock = threading.RLock()
        self._on_change = on_change
        self._data: dict[str, dict[str, Any]] = {
            "strings": {},
            "booleans": {},
            "integers": {},
            "floats": {},
            "bytes": {},
        }

    def _changed(self) -> None:
        cb = self._on_change
        if cb is not None:
            cb()

    def _clear_other_buckets(self, key: str, keep: str) -> None:
        for bucket, values in self._data.items():
            if bucket != keep:
                values.pop(key, None)

    # -- strings ---------------------------------------------------------
    def get_string(self, key: str) -> str | None:
        with self._lock:
            return self._data["strings"].get(key)

    def set_string(self, key: str, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("set_string expects str")
        with self._lock:
            self._clear_other_buckets(key, "strings")
            self._data["strings"][key] = value
        self._changed()

    def delete_string(self, key: str) -> None:
        self._delete("strings", key)

    def string_keys(self) -> set[str]:
        return self._keys("strings")

    # -- booleans --------------------------------------------------------
    def get_boolean(self, key: str) -> bool | None:
        with self._lock:
            return self._data["booleans"].get(key)

    def set_boolean(self, key: str, value: bool) -> None:
        if not isinstance(value, bool):
            raise TypeError("set_boolean expects bool")
        with self._lock:
            self._clear_other_buckets(key, "booleans")
            self._data["booleans"][key] = value
        self._changed()

    def delete_boolean(self, key: str) -> None:
        self._delete("booleans", key)

    def boolean_keys(self) -> set[str]:
        return self._keys("booleans")

    # -- integers --------------------------------------------------------
    def get_integer(self, key: str) -> int | None:
        with self._lock:
            return self._data["integers"].get(key)

    def set_integer(self, key: str, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("set_integer expects int")
        with self._lock:
            self._clear_other_buckets(key, "integers")
            self._data["integers"][key] = value
        self._changed()

    def delete_integer(self, key: str) -> None:
        self._delete("integers", key)

    def integer_keys(self) -> set[str]:
        return self._keys("integers")

    # -- floats ----------------------------------------------------------
    def get_float(self, key: str) -> float | None:
        with self._lock:
            return self._data["floats"].get(key)

    def set_float(self, key: str, value: float) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("set_float expects a number")
        with self._lock:
            self._clear_other_buckets(key, "floats")
            self._data["floats"][key] = float(value)
        self._changed()

    def delete_float(self, key: str) -> None:
        self._delete("floats", key)

    def float_keys(self) -> set[str]:
        return self._keys("floats")

    # -- bytes -----------------------------------------------------------
    def get_bytes(self, key: str) -> bytes | None:
        with self._lock:
            value = self._data["bytes"].get(key)
        return None if value is None else base64.b64decode(value.encode("ascii"))

    def set_bytes(self, key: str, value: bytes) -> None:
        if not isinstance(value, (bytes, bytearray)):
            raise TypeError("set_bytes expects bytes")
        encoded = base64.b64encode(bytes(value)).decode("ascii")
        with self._lock:
            self._clear_other_buckets(key, "bytes")
            self._data["bytes"][key] = encoded
        self._changed()

    def delete_bytes(self, key: str) -> None:
        self._delete("bytes", key)

    def bytes_keys(self) -> set[str]:
        return self._keys("bytes")

    def _delete(self, bucket: str, key: str) -> None:
        with self._lock:
            existed = key in self._data[bucket]
            self._data[bucket].pop(key, None)
        if existed:
            self._changed()

    def _keys(self, bucket: str) -> set[str]:
        with self._lock:
            return set(self._data[bucket])

    def delete_all(self) -> None:
        with self._lock:
            for values in self._data.values():
                values.clear()
        self._changed()

    def _typed_to_dict(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {bucket: dict(self._data[bucket]) for bucket in _TYPED_BUCKETS}

    def _typed_from_dict(self, raw: Mapping[str, Any]) -> None:
        with self._lock:
            for bucket in _TYPED_BUCKETS:
                values = raw.get(bucket, {})
                if not isinstance(values, Mapping):
                    raise PersistenceError(f"bucket {bucket!r} must be an object")
                self._data[bucket] = dict(values)


class PersistedObject(_TypedStore):
    """Hierarchical typed storage returned by ``extension_data``."""

    def __init__(self, on_change: Callable[[], None] | None = None) -> None:
        super().__init__(on_change)
        self._children: dict[str, PersistedObject] = {}

    def get_child_object(self, key: str) -> PersistedObject | None:
        with self._lock:
            return self._children.get(key)

    def set_child_object(self, key: str, child: PersistedObject) -> None:
        if not isinstance(key, str) or not key:
            raise PersistenceError("child key must be a non-empty string")
        if not isinstance(child, PersistedObject):
            raise TypeError("set_child_object expects a PersistedObject")
        with self._lock:
            child._on_change = self._on_change
            self._children[key] = child
        self._changed()

    def delete_child_object(self, key: str) -> None:
        with self._lock:
            existed = self._children.pop(key, None) is not None
        if existed:
            self._changed()

    def child_object_keys(self) -> set[str]:
        with self._lock:
            return set(self._children)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = self._typed_to_dict()
        with self._lock:
            children = {
                key: child.to_dict() for key, child in sorted(self._children.items())
            }
        if children:
            out["children"] = children
        return out

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any] | None,
        on_change: Callable[[], None] | None = None,
    ) -> PersistedObject:
        obj = cls(on_change=on_change)
        if not raw:
            return obj
        if not isinstance(raw, Mapping):
            raise PersistenceError("persisted object payload must be an object")
        obj._typed_from_dict(raw)
        children = raw.get("children", {})
        if not isinstance(children, Mapping):
            raise PersistenceError("children must be an object")
        for key, value in children.items():
            child = cls.from_dict(value, on_change=on_change)
            obj._children[str(key)] = child
        return obj

    def copy(self) -> PersistedObject:
        return PersistedObject.from_dict(self.to_dict())


class Preferences(_TypedStore):
    """Flat user-level preferences (same typed accessors, no nesting)."""

    def to_dict(self) -> dict[str, Any]:
        return self._typed_to_dict()

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any] | None,
        on_change: Callable[[], None] | None = None,
    ) -> Preferences:
        prefs = cls(on_change=on_change)
        if raw:
            prefs._typed_from_dict(raw)
        return prefs


@dataclass(frozen=True, slots=True)
class ProjectInfo:
    name: str
    id: str


class Persistence:
    """Per-installation persistence root with extension namespaces."""

    def __init__(
        self,
        directory: str | Path | None = None,
        *,
        auto_save: bool = True,
    ) -> None:
        self.directory = (
            Path(directory).expanduser().resolve()
            if directory is not None
            else deepcode_home() / "extension_state"
        )
        self.auto_save = auto_save
        self._lock = threading.RLock()
        self._extension_cache: dict[str, PersistedObject] = {}
        self._preferences: Preferences | None = None
        self._project: ProjectInfo | None = None

    def _extension_path(self, name: str) -> Path:
        return self.directory / "extensions" / f"{_validate_namespace(name)}.json"

    def extension_data(self, extension: str) -> PersistedObject:
        _validate_namespace(extension)
        with self._lock:
            cached = self._extension_cache.get(extension)
            if cached is not None:
                return cached
            path = self._extension_path(extension)
            raw = _read_json(path) if path.is_file() else None
            obj = PersistedObject.from_dict(
                raw, on_change=lambda n=extension: self._auto_save_extension(n)
            )
            self._extension_cache[extension] = obj
            return obj

    def save_extension(self, extension: str) -> None:
        with self._lock:
            obj = self._extension_cache.get(extension)
        if obj is None:
            return
        _write_json_atomic(self._extension_path(extension), obj.to_dict())

    def _auto_save_extension(self, extension: str) -> None:
        if self.auto_save:
            self.save_extension(extension)

    def preferences(self) -> Preferences:
        with self._lock:
            if self._preferences is None:
                path = self.directory / "preferences.json"
                raw = _read_json(path) if path.is_file() else None
                self._preferences = Preferences.from_dict(
                    raw, on_change=self.save_preferences
                )
            return self._preferences

    def save_preferences(self) -> None:
        with self._lock:
            prefs = self._preferences
        if prefs is not None:
            _write_json_atomic(self.directory / "preferences.json", prefs.to_dict())

    @property
    def project(self) -> ProjectInfo:
        with self._lock:
            if self._project is not None:
                return self._project
            path = self.directory / "project.json"
            if path.is_file():
                raw = _read_json(path)
                if not isinstance(raw, Mapping) or not raw.get("id"):
                    raise PersistenceError("project.json is missing an id")
                self._project = ProjectInfo(
                    name=str(raw.get("name", "")), id=str(raw["id"])
                )
            else:
                self._project = ProjectInfo(
                    name=self.directory.name, id=f"prj_{uuid.uuid4().hex[:24]}"
                )
                if self.auto_save:
                    _write_json_atomic(
                        path,
                        {"name": self._project.name, "id": self._project.id},
                    )
            return self._project

    def flush(self) -> None:
        with self._lock:
            names = list(self._extension_cache)
        for name in names:
            self.save_extension(name)
        self.save_preferences()

    def remove_extension_data(self, extension: str) -> None:
        """Drop one extension's data (in memory and on disk)."""
        _validate_namespace(extension)
        with self._lock:
            self._extension_cache.pop(extension, None)
        path = self._extension_path(extension)
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Project / user options export-import envelope
# ---------------------------------------------------------------------------


class OptionsError(ValueError):
    """Invalid options envelope."""


@dataclass(frozen=True, slots=True)
class OptionsSnapshot:
    project: dict[str, Any] = field(default_factory=dict)
    user: dict[str, Any] = field(default_factory=dict)
    schema_version: int = _SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "project": self.project,
            "user": self.user,
        }


def _select_paths(data: Mapping[str, Any], paths: Iterable[str]) -> dict[str, Any]:
    selected: dict[str, Any] = {}
    for raw_path in paths:
        parts = [part for part in raw_path.split(".") if part]
        if not parts:
            continue
        cursor: Any = data
        for part in parts:
            if not isinstance(cursor, Mapping) or part not in cursor:
                cursor = None
                break
            cursor = cursor[part]
        if cursor is None:
            continue
        target = selected
        for part in parts[:-1]:
            nxt = target.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                target[part] = nxt
            target = nxt
        target[parts[-1]] = copy.deepcopy(cursor)
    return selected


def export_options(
    project: Mapping[str, Any],
    user: Mapping[str, Any],
    *,
    paths: Iterable[str] | None = None,
) -> str:
    """Serialize project + user options to JSON (optionally path-filtered)."""
    if paths:
        path_list = list(paths)
        project_out = _select_paths(project, path_list)
        user_out = _select_paths(user, path_list)
    else:
        project_out = dict(project)
        user_out = dict(user)
    return json.dumps(
        OptionsSnapshot(project=project_out, user=user_out).to_dict(),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )


def import_options(payload: str | Mapping[str, Any]) -> OptionsSnapshot:
    """Parse an options envelope, enforcing shape and schema version."""
    raw = json.loads(payload) if isinstance(payload, str) else payload
    if not isinstance(raw, Mapping):
        raise OptionsError("options envelope must be a JSON object")
    version = raw.get("schema_version")
    if version != _SCHEMA_VERSION:
        raise OptionsError(
            f"unsupported options schema_version {version!r}; expected {_SCHEMA_VERSION}"
        )
    project = raw.get("project", {})
    user = raw.get("user", {})
    if not isinstance(project, Mapping) or not isinstance(user, Mapping):
        raise OptionsError("project and user must be JSON objects")
    return OptionsSnapshot(project=dict(project), user=dict(user))


def merge_options(
    base: Mapping[str, Any], incoming: Mapping[str, Any]
) -> dict[str, Any]:
    """Recursively merge ``incoming`` over ``base`` without mutating inputs."""
    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in incoming.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = merge_options(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


__all__ = [
    "OptionsError",
    "OptionsSnapshot",
    "PersistedObject",
    "Persistence",
    "PersistenceError",
    "Preferences",
    "ProjectInfo",
    "export_options",
    "import_options",
    "merge_options",
]
