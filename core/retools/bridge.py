"""Extension-API bridge for the retools catalog (core.extension_api.CapabilityBridge).

Registers one versioned ``re.*`` namespace per tool family so DEEPCODE
extensions/modules can call reverse-engineering tools through the same
revocable, audited bridge used for other capabilities.
"""

from __future__ import annotations

from typing import Any

from core.extension_api.bridge import BridgeMethodSpec, CapabilityBridge
from core.extension_api.registration import Registration
from core.retools import binaries, catalog, launch as launch_mod, managed
from core.retools.runner import RetoolError

_SIG = "(Ljava/lang/Object;)Ljava/lang/Object;"


def _guard(fn: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except RetoolError as exc:
        return exc.to_dict()
    except FileNotFoundError as exc:
        return {"ok": False, "error_code": "missing_tool_entry", "error": str(exc)}
    except (KeyError, ValueError, TypeError) as exc:
        return {"ok": False, "error_code": "bad_request", "error": str(exc)}


def _payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise TypeError("bridge payload must be a dict of keyword arguments")
    return dict(payload)


def _call_catalog_list(payload: dict[str, Any]) -> dict[str, Any]:
    result = _guard(catalog.catalog, **_payload(payload))
    if "error" not in result:
        return {"ok": True, **result}
    return result


def _call_catalog_health(payload: dict[str, Any]) -> dict[str, Any]:
    result = _guard(catalog.health, **_payload(payload))
    if "error" not in result:
        return {"ok": result.get("tools_ok") == result.get("tools_total"), **result}
    return result


def _payload_call(fn: Any):
    def _handler(payload: dict[str, Any]) -> dict[str, Any]:
        data = _payload(payload)
        target = data.pop("target", "")
        return _guard(fn, target, **data)

    return _handler


def _kw_call(fn: Any):
    def _handler(payload: dict[str, Any]) -> dict[str, Any]:
        return _guard(fn, **_payload(payload))

    return _handler


# namespace -> (method, handler, description)
_METHODS: tuple[tuple[str, str, Any, str], ...] = (
    ("re.catalog", "list", _call_catalog_list, "List all retools tools and entries"),
    ("re.catalog", "health", _call_catalog_health, "Check tool binaries exist"),
    ("re.disasm", "run", _payload_call(binaries.disasm), "radare2/rizin analysis/disasm"),
    ("re.retdec", "run", _payload_call(binaries.retdec), "RetDec decompile/fileinfo"),
    ("re.die", "run", _payload_call(binaries.die_scan), "Detect It Easy scan"),
    ("re.capa", "run", _payload_call(binaries.capa_scan), "capa capability scan"),
    ("re.floss", "run", _payload_call(binaries.floss_scan), "FLOSS string extraction"),
    ("re.upx", "run", _kw_call(binaries.upx_op), "UPX list/test/decompress/compress"),
    ("re.dependencies", "run", _payload_call(binaries.dependencies), "Dependencies walker"),
    ("re.sysinternals", "run", _kw_call(binaries.sysinternals), "Sysinternals CLIs"),
    ("re.imhex", "run", _kw_call(binaries.imhex), "ImHex CLI"),
    ("re.process_scan", "run", _kw_call(binaries.process_scan), "pe-sieve / HollowsHunter"),
    ("re.dotnet", "run", _kw_call(managed.dotnet), "dnSpyEx console / de4dot"),
    ("re.java", "run", _kw_call(managed.java_decompile), "jadx / CFR / Vineflower"),
    ("re.android", "run", _kw_call(managed.android), "apktool / dex2jar"),
    ("re.python", "run", _kw_call(managed.python_run), "retools Python venv runner"),
    ("re.capstone", "run", _kw_call(managed.capstone_disasm), "Capstone byte disassembly"),
    ("re.launch", "gui", _kw_call(launch_mod.launch), "Launch a GUI tool detached"),
)


def register_bridge(bridge: CapabilityBridge) -> tuple[Registration, ...]:
    """Register every ``re.*`` bridge method; returns revocable handles."""
    handles: list[Registration] = []
    try:
        for namespace, method, handler, doc in _METHODS:
            spec = BridgeMethodSpec(
                namespace=namespace,
                name=method,
                signature=_SIG,
                handler=handler,
                version="1.0.0",
                doc=doc,
            )
            handles.append(bridge.register_method(spec))
    except Exception:
        for handle in reversed(handles):
            handle.deregister()
        raise
    return tuple(handles)


def install_into_host(host: Any) -> tuple[Registration, ...]:
    """Attach retools namespaces to an ``ExtensionHost`` (``host.bridge``)."""
    return register_bridge(host.bridge)


__all__ = ["install_into_host", "register_bridge"]
