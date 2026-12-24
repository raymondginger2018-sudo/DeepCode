"""Extension-API bridge for the pentools catalog (core.extension_api.CapabilityBridge)."""

from __future__ import annotations

from typing import Any

from core.extension_api.bridge import BridgeMethodSpec, CapabilityBridge
from core.extension_api.registration import Registration
from core.pentools import catalog, launch as launch_mod, wrappers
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


def _catalog_list(payload: dict[str, Any]) -> dict[str, Any]:
    result = _guard(catalog.catalog, **_payload(payload))
    return {"ok": True, **result} if "error" not in result else result


def _catalog_health(payload: dict[str, Any]) -> dict[str, Any]:
    result = _guard(catalog.health, **_payload(payload))
    return {"ok": result.get("tools_ok") == result.get("tools_total"), **result} if "error" not in result else result


def _kw(fn: Any):
    def _handler(payload: dict[str, Any]) -> dict[str, Any]:
        return _guard(fn, **_payload(payload))
    return _handler


def _positional(fn: Any, first: str):
    def _handler(payload: dict[str, Any]) -> dict[str, Any]:
        data = _payload(payload)
        if first not in data:
            return {
                "ok": False, "error_code": "missing_argument",
                "error": f"missing required payload field {first!r}",
            }
        val = data.pop(first)
        return _guard(fn, val, **data)
    return _handler


_METHODS: tuple[tuple[str, str, Any, str], ...] = (
    ("pt.catalog", "list", _catalog_list, "List all pentools tools and entries"),
    ("pt.catalog", "health", _catalog_health, "Check tool binaries exist"),
    ("pt.recon", "nmap", _positional(wrappers.recon_nmap, "target"), "Nmap scan"),
    ("pt.recon", "subfinder", _positional(wrappers.recon_subfinder, "domain"), "subfinder enum"),
    ("pt.recon", "dnsx", _positional(wrappers.recon_dnsx, "domains"), "dnsx resolve"),
    ("pt.recon", "httpx", _positional(wrappers.recon_httpx, "targets"), "httpx probe"),
    ("pt.recon", "gau", _positional(wrappers.recon_gau, "domain"), "gau known URLs"),
    ("pt.recon", "amass", _positional(wrappers.recon_amass, "domain"), "amass enum"),
    ("pt.web", "sqlmap", _positional(wrappers.web_sqlmap, "url"), "sqlmap"),
    ("pt.web", "ffuf", _positional(wrappers.web_ffuf, "url"), "ffuf"),
    ("pt.web", "nuclei", _positional(wrappers.web_nuclei, "target"), "nuclei"),
    ("pt.web", "gobuster", _positional(wrappers.web_gobuster, "mode"), "gobuster"),
    ("pt.web", "feroxbuster", _positional(wrappers.web_feroxbuster, "url"), "feroxbuster"),
    ("pt.web", "dirsearch", _positional(wrappers.web_dirsearch, "url"), "dirsearch"),
    ("pt.web", "katana", _positional(wrappers.web_katana, "url"), "katana"),
    ("pt.web", "zap", _kw(wrappers.web_zap), "OWASP ZAP"),
    ("pt.pass", "hashcat", _positional(wrappers.pass_hashcat, "action"), "hashcat"),
    ("pt.net", "tshark", _kw(wrappers.net_tshark), "tshark"),
    ("pt.net", "bettercap", _kw(wrappers.net_bettercap), "bettercap"),
    ("pt.net", "mitmproxy", _kw(wrappers.net_mitmproxy), "mitmproxy info"),
    ("pt.mobile", "adb", _positional(wrappers.mobile_adb, "action"), "adb"),
    ("pt.mobile", "frida", _positional(wrappers.mobile_frida, "action"), "frida"),
    ("pt.mobile", "objection", _positional(wrappers.mobile_objection, "action"), "objection"),
    ("pt.blue", "yara", _positional(wrappers.blue_yara, "action"), "YARA"),
    ("pt.blue", "volatility", _positional(wrappers.blue_volatility, "action"), "Volatility 3"),
    ("pt.blue", "scapy", _kw(wrappers.blue_scapy), "scapy pcap summary"),
    ("pt.framework", "msf", _positional(wrappers.framework_msf, "action"), "Metasploit"),
    ("pt.refs", "wordlists", _kw(wrappers.ref_wordlists), "SecLists wordlists"),
    ("pt.refs", "exploitdb", _kw(wrappers.ref_exploitdb), "Exploit-DB search"),
    ("pt.refs", "payloads", _kw(wrappers.ref_payloads), "PayloadsAllTheThings search"),
    ("pt.launch", "gui", _kw(launch_mod.launch), "Launch GUI tool detached"),
)


def register_bridge(bridge: CapabilityBridge) -> tuple[Registration, ...]:
    handles: list[Registration] = []
    try:
        for namespace, method, handler, doc in _METHODS:
            spec = BridgeMethodSpec(
                namespace=namespace, name=method, signature=_SIG,
                handler=handler, version="1.0.0", doc=doc,
            )
            handles.append(bridge.register_method(spec))
    except Exception:
        for handle in reversed(handles):
            handle.deregister()
        raise
    return tuple(handles)


def install_into_host(host: Any) -> tuple[Registration, ...]:
    return register_bridge(host.bridge)


__all__ = ["install_into_host", "register_bridge"]
