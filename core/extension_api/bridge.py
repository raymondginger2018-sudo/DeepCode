"""Versioned capability bridge with explicit signatures and diagnostics.

Borrowed from install4j's native bridge (111 JNI natives grouped by domain
class, registered through explicit ``RegisterNatives`` signature tables) and
from its ``registerExtensionFunctions0`` runtime extension hook — then made
stricter for DEEPCODE:

* every bridged method has an explicit, validated signature and version;
* missing namespace / missing method / signature mismatch / duplicate /
  version mismatch all raise :class:`BridgeError` with the fully-qualified
  method name, a stable error code and a remediation hint (never a silent
  no-op);
* registrations are revocable handles, so hot-unloading a skill cannot leave
  stale handlers behind;
* extension points can be resolved lazily at runtime, and every call is
  recorded in a bounded audit trail for post-mortem diagnostics.
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from core.extension_api.registration import Registration

_NS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,7}$")
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SIG_RE = re.compile(r"^\([A-Za-z0-9_/;\[\]$]*\)[A-Za-z0-9_/;\[\]$]+$")
_PRIMITIVES = frozenset("ZBCSIJFDV")
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class BridgeErrorCode(StrEnum):
    INVALID_NAMESPACE = "invalid_namespace"
    INVALID_NAME = "invalid_name"
    INVALID_SIGNATURE = "invalid_signature"
    DUPLICATE_METHOD = "duplicate_method"
    NAMESPACE_NOT_FOUND = "namespace_not_found"
    METHOD_NOT_FOUND = "method_not_found"
    VERSION_MISMATCH = "version_mismatch"
    EXTENSION_NOT_FOUND = "extension_not_found"
    EXTENSION_FAILED = "extension_failed"
    INVALID_ARGUMENT = "invalid_argument"
    EXECUTION_FAILED = "execution_failed"


class BridgeError(RuntimeError):
    """A bridge operation failed; the message always names the exact target."""

    def __init__(
        self,
        code: BridgeErrorCode,
        *,
        namespace: str = "",
        method: str = "",
        detail: str = "",
        hint: str = "",
    ) -> None:
        self.code = code
        self.namespace = namespace
        self.method = method
        self.detail = detail
        self.hint = hint
        target = f"{namespace}.{method}" if method else (namespace or "<bridge>")
        message = f"{code.value}: {target}"
        if detail:
            message += f": {detail}"
        if hint:
            message += f" (hint: {hint})"
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "namespace": self.namespace,
            "method": self.method,
            "detail": self.detail,
            "hint": self.hint,
        }


def count_signature_params(signature: str) -> int:
    """Count parameters in a JNI-style descriptor, e.g. ``(I[BLjava/lang/String;)Z``."""
    if not _SIG_RE.match(signature):
        raise BridgeError(
            BridgeErrorCode.INVALID_SIGNATURE,
            detail=f"malformed signature {signature!r}",
            hint="use JNI descriptor form, e.g. (Ljava/lang/String;I)Z",
        )
    inner = signature[1 : signature.index(")")]
    count = 0
    i = 0
    while i < len(inner):
        while i < len(inner) and inner[i] == "[":
            i += 1
        if i >= len(inner):
            break
        ch = inner[i]
        if ch == "L":
            end = inner.find(";", i)
            if end < 0:
                raise BridgeError(
                    BridgeErrorCode.INVALID_SIGNATURE,
                    detail=f"unterminated object type in {signature!r}",
                )
            i = end + 1
        elif ch in _PRIMITIVES and ch != "V":
            i += 1
        else:
            raise BridgeError(
                BridgeErrorCode.INVALID_SIGNATURE,
                detail=f"unknown type token {ch!r} in {signature!r}",
            )
        count += 1
    return count


def _parse_version(version: str) -> tuple[int, int, int]:
    match = _VERSION_RE.match(version)
    if not match:
        raise BridgeError(
            BridgeErrorCode.INVALID_ARGUMENT,
            detail=f"bad version {version!r}",
            hint="use MAJOR.MINOR.PATCH (e.g. 1.2.0)",
        )
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


@dataclass(frozen=True, slots=True)
class BridgeMethodSpec:
    """One bridged method: namespace, name, descriptor, handler, version."""

    namespace: str
    name: str
    signature: str
    handler: Callable[..., Any] = field(repr=False, compare=False)
    version: str = "1.0.0"
    doc: str = ""
    extension: bool = False

    def __post_init__(self) -> None:
        if not _NS_RE.match(self.namespace):
            raise BridgeError(
                BridgeErrorCode.INVALID_NAMESPACE,
                namespace=str(self.namespace),
                detail="must be dot-separated identifiers (max 8 segments)",
            )
        if not _NAME_RE.match(self.name):
            raise BridgeError(
                BridgeErrorCode.INVALID_NAME,
                namespace=self.namespace,
                method=str(self.name),
                detail="must match [A-Za-z_][A-Za-z0-9_]{0,63}",
            )
        if not callable(self.handler):
            raise BridgeError(
                BridgeErrorCode.INVALID_ARGUMENT,
                namespace=self.namespace,
                method=self.name,
                detail="handler is not callable",
            )
        count_signature_params(self.signature)
        _parse_version(self.version)

    @property
    def arity(self) -> int:
        return count_signature_params(self.signature)

    @property
    def qualified_name(self) -> str:
        return f"{self.namespace}.{self.name}"

    def to_dict(self) -> dict[str, Any]:
        return {"namespace": self.namespace, "name": self.name, "signature": self.signature,
                "version": self.version, "doc": self.doc, "extension": self.extension,
                "arity": self.arity}


@dataclass(frozen=True, slots=True)
class BridgeCallRecord:
    namespace: str
    method: str
    ok: bool
    duration_ms: float
    error_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"namespace": self.namespace, "method": self.method, "ok": self.ok,
                "duration_ms": round(self.duration_ms, 4), "error_code": self.error_code}


@dataclass(frozen=True, slots=True)
class _ExtensionSlot:
    namespace: str
    name: str
    loader: Callable[[], Callable[..., Any] | None]
    version: str
    signature: str


class CapabilityBridge:
    """Registry and dispatcher for explicitly-typed bridged methods.

    Example::

        bridge = CapabilityBridge()
        bridge.register_method(BridgeMethodSpec(
            namespace="decompiler.pe", name="analyze",
            signature="(Ljava/lang/String;I)Ljava/lang/String;",
            handler=lambda path, limit: ...,
        ))
        bridge.call("decompiler.pe", "analyze", "a.exe", 1024)
    """

    def __init__(self, *, audit_limit: int = 512) -> None:
        if audit_limit < 1:
            raise ValueError("audit_limit must be >= 1")
        self._lock = threading.RLock()
        self._methods: dict[tuple[str, str], BridgeMethodSpec] = {}
        self._versions: dict[str, str] = {}
        self._extensions: dict[tuple[str, str], _ExtensionSlot] = {}
        self._audit: deque[BridgeCallRecord] = deque(maxlen=audit_limit)

    # ------------------------------------------------------------------ registry
    def declare_namespace(self, namespace: str, *, version: str = "1.0.0") -> Registration:
        if not _NS_RE.match(namespace):
            raise BridgeError(
                BridgeErrorCode.INVALID_NAMESPACE,
                namespace=str(namespace),
                detail="must be dot-separated identifiers (max 8 segments)",
            )
        _parse_version(version)
        with self._lock:
            previous = self._versions.get(namespace)
            if previous is not None and previous != version:
                raise BridgeError(
                    BridgeErrorCode.VERSION_MISMATCH,
                    namespace=namespace,
                    detail=f"already declared as {previous}, got {version}",
                )
            self._versions[namespace] = version

        def _revoke() -> None:
            with self._lock:
                if not any(ns == namespace for ns, _ in self._methods):
                    self._versions.pop(namespace, None)

        return Registration(_revoke=_revoke, name=f"bridge-namespace:{namespace}")

    def register_method(self, spec: BridgeMethodSpec) -> Registration:
        if not isinstance(spec, BridgeMethodSpec):
            raise TypeError("register_method expects a BridgeMethodSpec")
        key = (spec.namespace, spec.name)
        with self._lock:
            if key in self._methods:
                raise BridgeError(
                    BridgeErrorCode.DUPLICATE_METHOD,
                    namespace=spec.namespace,
                    method=spec.name,
                    detail="a handler is already registered",
                    hint="deregister the old handle before replacing it",
                )
            declared = self._versions.get(spec.namespace)
            if declared is None:
                self._versions[spec.namespace] = spec.version
            elif _parse_version(declared) < _parse_version(spec.version):
                raise BridgeError(
                    BridgeErrorCode.VERSION_MISMATCH,
                    namespace=spec.namespace,
                    method=spec.name,
                    detail=f"method version {spec.version} > namespace {declared}",
                    hint="declare the namespace with the newer version first",
                )
            self._methods[key] = spec

        def _revoke() -> None:
            with self._lock:
                if self._methods.get(key) is spec:
                    self._methods.pop(key, None)

        return Registration(_revoke=_revoke, name=f"bridge-method:{spec.qualified_name}")

    def register_extension_function(
        self,
        namespace: str,
        name: str,
        loader: Callable[[], Callable[..., Any] | None],
        *,
        signature: str = "()Ljava/lang/Object;",
        version: str = "1.0.0",
    ) -> Registration:
        """Register a runtime extension point and resolve it immediately.

        Mirrors ``Misc_registerExtensionFunctions0``: the loader may return a
        callable or ``None``; ``None`` is a hard error with diagnostics rather
        than a deferred silent failure.
        """
        if not callable(loader):
            raise BridgeError(
                BridgeErrorCode.INVALID_ARGUMENT,
                namespace=namespace,
                method=name,
                detail="loader must be callable",
            )
        slot = _ExtensionSlot(namespace=namespace, name=name, loader=loader,
                              version=version, signature=signature)
        resolved = self._resolve_extension(slot)
        key = (namespace, name)
        with self._lock:
            if key in self._methods:
                raise BridgeError(
                    BridgeErrorCode.DUPLICATE_METHOD,
                    namespace=namespace,
                    method=name,
                )
            self._extensions[key] = slot
            self._methods[key] = resolved

        def _revoke() -> None:
            with self._lock:
                if self._extensions.get(key) is slot:
                    self._extensions.pop(key, None)
                    self._methods.pop(key, None)

        return Registration(_revoke=_revoke, name=f"bridge-extension:{namespace}.{name}")

    @staticmethod
    def _resolve_extension(slot: _ExtensionSlot) -> BridgeMethodSpec:
        try:
            handler = slot.loader()
        except Exception as exc:  # noqa: BLE001 - wrapped with full diagnostics
            raise BridgeError(
                BridgeErrorCode.EXTENSION_FAILED,
                namespace=slot.namespace,
                method=slot.name,
                detail=f"{type(exc).__name__}: {exc}",
            ) from exc
        if handler is None or not callable(handler):
            raise BridgeError(
                BridgeErrorCode.EXTENSION_NOT_FOUND,
                namespace=slot.namespace,
                method=slot.name,
                detail="loader did not return a callable",
                hint="check the extension module name/version and loader path",
            )
        return BridgeMethodSpec(
            namespace=slot.namespace,
            name=slot.name,
            signature=slot.signature,
            handler=handler,
            version=slot.version,
            extension=True,
        )

    # ------------------------------------------------------------------ dispatch
    def call(self, namespace: str, name: str, *args: Any, **kwargs: Any) -> Any:
        key = (namespace, name)
        with self._lock:
            spec = self._methods.get(key)
            known_namespaces = set(self._versions)
        if spec is None:
            if key in self._extensions:
                spec = self._resolve_extension(self._extensions[key])
                with self._lock:
                    self._methods[key] = spec
            elif namespace not in known_namespaces:
                code = BridgeErrorCode.NAMESPACE_NOT_FOUND.value
                self._record(key, ok=False, started=time.monotonic(), error_code=code)
                raise BridgeError(
                    BridgeErrorCode.NAMESPACE_NOT_FOUND,
                    namespace=namespace,
                    method=name,
                    detail="namespace has no registered methods",
                    hint="call declare_namespace() or register_method() first",
                )
            else:
                code = BridgeErrorCode.METHOD_NOT_FOUND.value
                self._record(key, ok=False, started=time.monotonic(), error_code=code)
                raise BridgeError(
                    BridgeErrorCode.METHOD_NOT_FOUND,
                    namespace=namespace,
                    method=name,
                    detail="no handler registered",
                    hint="available: " + ", ".join(
                        sorted(spec.name for spec in self.methods(namespace))
                    ),
                )
        kwargs_supplied = bool(kwargs)
        if not kwargs_supplied and len(args) != spec.arity:
            code = BridgeErrorCode.INVALID_ARGUMENT.value
            self._record(key, ok=False, started=time.monotonic(), error_code=code)
            raise BridgeError(
                BridgeErrorCode.INVALID_ARGUMENT,
                namespace=namespace,
                method=name,
                detail=f"expected {spec.arity} argument(s), got {len(args)}",
                hint=f"signature is {spec.signature}",
            )
        started = time.monotonic()
        try:
            result = spec.handler(*args, **kwargs)
        except BridgeError:
            code = BridgeErrorCode.EXECUTION_FAILED.value
            self._record(key, ok=False, started=started, error_code=code)
            raise
        except Exception as exc:  # noqa: BLE001 - bridge boundary wraps errors
            code = BridgeErrorCode.EXECUTION_FAILED.value
            self._record(key, ok=False, started=started, error_code=code)
            raise BridgeError(
                BridgeErrorCode.EXECUTION_FAILED,
                namespace=namespace,
                method=name,
                detail=f"{type(exc).__name__}: {exc}",
            ) from exc
        self._record(key, ok=True, started=started)
        return result

    def require_version(self, namespace: str, minimum: str) -> None:
        """Fail unless ``namespace`` is declared at >= ``minimum``."""
        want = _parse_version(minimum)
        with self._lock:
            having = self._versions.get(namespace)
        if having is None:
            raise BridgeError(
                BridgeErrorCode.NAMESPACE_NOT_FOUND,
                namespace=namespace,
                detail=f"required version >= {minimum}",
            )
        if _parse_version(having) < want:
            raise BridgeError(
                BridgeErrorCode.VERSION_MISMATCH,
                namespace=namespace,
                detail=f"have {having}, need >= {minimum}",
                hint="upgrade the bridge provider or relax the requirement",
            )

    # ------------------------------------------------------------------ queries
    def _record(
        self, key: tuple[str, str], *, ok: bool, started: float, error_code: str = ""
    ) -> None:
        rec = BridgeCallRecord(
            namespace=key[0],
            method=key[1],
            ok=ok,
            duration_ms=(time.monotonic() - started) * 1000.0,
            error_code=error_code,
        )
        with self._lock:
            self._audit.append(rec)

    def namespaces(self) -> dict[str, str]:
        with self._lock:
            return dict(sorted(self._versions.items()))

    def methods(self, namespace: str | None = None) -> tuple[BridgeMethodSpec, ...]:
        with self._lock:
            items = [
                spec for (ns, _), spec in self._methods.items()
                if namespace is None or ns == namespace
            ]
        return tuple(sorted(items, key=lambda s: (s.namespace, s.name)))

    def audit(self, limit: int = 20) -> tuple[BridgeCallRecord, ...]:
        with self._lock:
            return tuple(list(self._audit)[-limit:])

    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            namespaces = dict(sorted(self._versions.items()))
            specs = sorted(
                (spec.to_dict() for spec in self._methods.values()),
                key=lambda d: (d["namespace"], d["name"]),
            )
            extension_names = sorted(f"{ns}.{n}" for ns, n in self._extensions)
            failures = sum(1 for rec in self._audit if not rec.ok)
            total = len(self._audit)
        by_namespace: dict[str, list[dict[str, Any]]] = {}
        for spec in specs:
            by_namespace.setdefault(spec["namespace"], []).append(spec)
        return {
            "namespaces": namespaces,
            "methods": by_namespace,
            "extension_points": extension_names,
            "audit": {"calls": total, "failures": failures},
            "recent": [rec.to_dict() for rec in self.audit(5)],
        }


__all__ = [
    "BridgeCallRecord", "BridgeError", "BridgeErrorCode",
    "BridgeMethodSpec", "CapabilityBridge", "count_signature_params",
]
