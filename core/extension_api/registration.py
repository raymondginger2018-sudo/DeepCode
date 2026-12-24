"""Revocable registration handles (Burp's ``Registration`` model).

Every ``register_*`` call in the extension API returns a :class:`Registration`.
The caller can ``deregister()`` it at any time (hot reload, skill unload), and
an :class:`ExtensionUnloadingHandler` runs when its owning extension unloads.
Deregistration is idempotent: a stale handle can safely be dropped twice.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Protocol, Self, runtime_checkable


@runtime_checkable
class ExtensionUnloadingHandler(Protocol):
    """Called once when the owning extension is about to be unloaded."""

    def extension_unloading(self) -> None: ...


@dataclass(eq=False)
class Registration:
    """A handle to one registered callback/object; ``deregister`` undoes it."""

    _revoke: Callable[[], None] | None = None
    name: str = ""
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _revoked: bool = field(default=False, repr=False)

    @property
    def is_registered(self) -> bool:
        with self._lock:
            return not self._revoked and self._revoke is not None

    def deregister(self) -> None:
        with self._lock:
            if self._revoked:
                return
            self._revoked = True
            revoke, self._revoke = self._revoke, None
        if revoke is not None:
            revoke()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.deregister()

    @classmethod
    def noop(cls, name: str = "") -> Registration:
        return cls(_revoke=lambda: None, name=name)


class RegistrationScope:
    """Owns every registration created on behalf of one extension."""

    def __init__(self, owner: str = "") -> None:
        self.owner = owner
        self._lock = threading.RLock()
        self._handles: list[Registration] = []
        self._unload_handlers: list[ExtensionUnloadingHandler] = []

    def track(self, registration: Registration) -> Registration:
        """Attach an existing handle to this scope (returns it unchanged)."""
        with self._lock:
            if registration.is_registered:
                self._handles.append(registration)
        return registration

    def add_callback(self, name: str, revoke: Callable[[], None]) -> Registration:
        registration = Registration(_revoke=revoke, name=name)
        return self.track(registration)

    def add_unloading_handler(self, handler: ExtensionUnloadingHandler) -> Registration:
        if not callable(getattr(handler, "extension_unloading", None)):
            raise TypeError("unloading handler must implement extension_unloading()")
        with self._lock:
            self._unload_handlers.append(handler)

        def _remove() -> None:
            with self._lock:
                if handler in self._unload_handlers:
                    self._unload_handlers.remove(handler)

        registration = Registration(_revoke=_remove, name="unloading-handler")
        return self.track(registration)

    def deregister_all(self) -> None:
        """Run unload handlers (reverse order), then revoke every handle."""
        with self._lock:
            handlers = list(reversed(self._unload_handlers))
            self._unload_handlers.clear()
            handles = list(reversed(self._handles))
            self._handles.clear()
        for handler in handlers:
            handler.extension_unloading()
        for registration in handles:
            registration.deregister()

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for h in self._handles if h.is_registered)

    def handles(self) -> Iterable[Registration]:
        with self._lock:
            return tuple(self._handles)


__all__ = [
    "ExtensionUnloadingHandler",
    "Registration",
    "RegistrationScope",
]
