#!/usr/bin/env python3
"""pentools MCP server — exposes F:\\STUDY\\pentools security-learning tools to DEEPCODE.

Categories:
  01_recon_osint      nmap, subfinder, amass, dnsx, httpx, gau
  02_web_security     sqlmap, ffuf, nuclei, gobuster, feroxbuster, dirsearch, katana, ZAP
  03_password_cracking hashcat
  04_network_forensics Wireshark/tshark, bettercap
  05_mobile_runtime   adb, Frida, objection, mitmproxy
  06_forensics_blue   YARA, Volatility 3, CyberChef, scapy
  07_framework_refs   Metasploit, SecLists, Exploit-DB CSV, PayloadsAllTheThings

Use ONLY against systems you own or are explicitly authorized to test
(local labs, CTF, PortSwigger Academy, your own devices). All tools return
JSON text; subprocesses are argv-list, shell=False, bounded timeout, capped
output. Run with:
    python -m deepcode_security.mcp_servers.pentools_mcp_server
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, "") and str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from mcp.server.fastmcp import FastMCP  # noqa: E402

from core.pentools import catalog, launch as launch_mod, wrappers  # noqa: E402
from core.retools.runner import RetoolError, cap_text  # noqa: E402

mcp = FastMCP("pentools")


def _emit(result: dict[str, Any]) -> str:
    out = dict(result)
    if "data" in out and "stdout" in out:
        out.pop("stdout", None)
    if "text" in out and "stdout" in out:
        out.pop("stdout", None)
    text = json.dumps(out, ensure_ascii=False, default=str)
    capped, _ = cap_text(text, 60_000)
    return capped


def _safe(fn, *args: Any, **kwargs: Any) -> str:
    try:
        return _emit(fn(*args, **kwargs))
    except RetoolError as exc:
        return json.dumps(exc.to_dict(), ensure_ascii=False)
    except (FileNotFoundError, KeyError, ValueError, TypeError) as exc:
        return json.dumps(
            {"ok": False, "error_code": type(exc).__name__, "error": str(exc)},
            ensure_ascii=False,
        )


# ---------------------------------------------------------------------------
# Catalog / health / GUI launch
# ---------------------------------------------------------------------------


@mcp.tool()
def pentools_catalog(category: str = "", health_check: bool = False) -> str:
    """List the integrated security-learning toolchain (Nmap, subfinder, amass,
    dnsx, httpx, gau, sqlmap, ffuf, nuclei, gobuster, feroxbuster, dirsearch,
    katana, ZAP, hashcat, Wireshark/tshark, bettercap, adb, Frida, objection,
    mitmproxy, YARA, Volatility 3, CyberChef, Metasploit, SecLists,
    Exploit-DB, PayloadsAllTheThings). Categories: 01_recon_osint,
    02_web_security, 03_password_cracking, 04_network_forensics,
    05_mobile_runtime, 06_forensics_blue, 07_framework_refs, 08_python_venv."""
    if health_check:
        report = catalog.health(category=category)
        return _emit({"ok": report["tools_ok"] == report["tools_total"], **report})
    return _emit(
        {"ok": catalog.pentools_root().is_dir(), **catalog.catalog(category=category)}
    )


@mcp.tool()
def pentools_health(category: str = "") -> str:
    """Check every pentools binary/script on disk exists; returns root path,
    detected java, venv python, tools_ok/tools_total and missing entries."""
    report = catalog.health(category=category)
    return _emit({"ok": report["tools_ok"] == report["tools_total"], **report})


@mcp.tool()
def pentools_launch(tool: str, target: str = "", args: list[str] | None = None) -> str:
    """Launch a GUI pentool detached (returns PID / opened path, does not wait).
    tool: wireshark | zap | cyberchef | nmap."""
    return _safe(launch_mod.launch, tool, target, args=args)


# ---------------------------------------------------------------------------
# Recon / OSINT
# ---------------------------------------------------------------------------


@mcp.tool()
def recon_nmap(
    target: str,
    ports: str = "",
    scan_type: str = "connect",
    ping_only: bool = False,
    service_version: bool = True,
    os_detect: bool = False,
    scripts: str = "",
    timeout: int = 300,
    extra_args: list[str] | None = None,
) -> str:
    """Nmap scan of an AUTHORIZED host/CIDR (default -sT connect scan, no admin).
    scan_type: connect | syn | udp | ack; ports e.g. '22,80,443' or '1-1000';
    ping_only=True does host discovery (-sn)."""
    return _safe(
        wrappers.recon_nmap,
        target,
        ports=ports,
        scan_type=scan_type,
        ping_only=ping_only,
        service_version=service_version,
        os_detect=os_detect,
        scripts=scripts,
        timeout=timeout,
        extra_args=extra_args,
    )


@mcp.tool()
def recon_subfinder(
    domain: str,
    all_sources: bool = False,
    recursive: bool = False,
    limit: int = 500,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> str:
    """Passive subdomain enumeration with subfinder (authorized domains only)."""
    return _safe(
        wrappers.recon_subfinder,
        domain,
        all_sources=all_sources,
        recursive=recursive,
        limit=limit,
        timeout=timeout,
        extra_args=extra_args,
    )


@mcp.tool()
def recon_dnsx(
    domains: list[str] | str,
    record_types: str = "a",
    resolver: str = "",
    json: bool = True,
    timeout: int = 180,
) -> str:
    """Resolve DNS records (a/aaaa/cname/ns/mx/txt/ptr) for domains via dnsx."""
    return _safe(
        wrappers.recon_dnsx,
        domains,
        record_types=record_types,
        resolver=resolver,
        json=json,
        timeout=timeout,
    )


@mcp.tool()
def recon_httpx(
    targets: list[str] | str,
    status_code: bool = True,
    title: bool = True,
    tech_detect: bool = True,
    json: bool = False,
    timeout: int = 180,
) -> str:
    """Probe live HTTP(S) hosts: status code, title, detected technologies (httpx)."""
    return _safe(
        wrappers.recon_httpx,
        targets,
        status_code=status_code,
        title=title,
        tech_detect=tech_detect,
        json=json,
        timeout=timeout,
    )


@mcp.tool()
def recon_gau(
    domain: str,
    include_subs: bool = True,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> str:
    """Fetch known historical URLs for a domain from Wayback/CommonCrawl/OTX (gau)."""
    return _safe(
        wrappers.recon_gau,
        domain,
        include_subs=include_subs,
        timeout=timeout,
        extra_args=extra_args,
    )


@mcp.tool()
def recon_amass(
    domain: str,
    mode: str = "passive",
    timeout: int = 300,
    extra_args: list[str] | None = None,
) -> str:
    """OWASP Amass DNS enumeration / attack-surface mapping (mode=passive|active)."""
    return _safe(
        wrappers.recon_amass,
        domain,
        mode=mode,
        timeout=timeout,
        extra_args=extra_args,
    )


# ---------------------------------------------------------------------------
# Web security
# ---------------------------------------------------------------------------


@mcp.tool()
def web_sqlmap(
    url: str,
    level: int = 1,
    risk: int = 1,
    batch: bool = True,
    dbs: bool = False,
    timeout: int = 300,
    extra_args: list[str] | None = None,
) -> str:
    """sqlmap against an AUTHORIZED URL (basic smart detection by default,
    level/risk 1-5; dbs=True enumerates databases)."""
    return _safe(
        wrappers.web_sqlmap,
        url,
        level=level,
        risk=risk,
        batch=batch,
        dbs=dbs,
        timeout=timeout,
        extra_args=extra_args,
    )


@mcp.tool()
def web_ffuf(
    url: str,
    wordlist: str = "",
    method: str = "GET",
    post_data: str = "",
    headers: list[str] | None = None,
    match_codes: str = "200,204,301,302,307,401,403",
    filter_size: str = "",
    threads: int = 40,
    rate: int = 0,
    json: bool = False,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> str:
    """Fuzz an AUTHORIZED URL with ffuf; URL must contain FUZZ. wordlist defaults
    to curated SecLists common.txt (or a ref_wordlists key / absolute path).
    headers are ['Name: value']."""
    return _safe(
        wrappers.web_ffuf,
        url,
        wordlist=wordlist,
        method=method,
        post_data=post_data,
        headers=headers,
        match_codes=match_codes,
        filter_size=filter_size,
        threads=threads,
        rate=rate,
        json=json,
        timeout=timeout,
        extra_args=extra_args,
    )


@mcp.tool()
def web_nuclei(
    target: str = "",
    action: str = "scan",
    severity: str = "",
    tags: str = "",
    templates: str = "",
    json: bool = False,
    timeout: int = 300,
    extra_args: list[str] | None = None,
) -> str:
    """Template-based vulnerability scan with nuclei (action='version'|'scan').
    severity e.g. 'critical,high'; templates = optional local templates dir."""
    return _safe(
        wrappers.web_nuclei,
        target,
        action=action,
        severity=severity,
        tags=tags,
        templates=templates,
        json=json,
        timeout=timeout,
        extra_args=extra_args,
    )


@mcp.tool()
def web_gobuster(
    mode: str,
    target: str,
    wordlist: str = "",
    extensions: str = "",
    threads: int = 20,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> str:
    """gobuster brute force: mode=dir|dns|vhost|fuzz. target is URL (dir/vhost)
    or domain (dns). wordlist defaults to curated SecLists common.txt / DNS list."""
    return _safe(
        wrappers.web_gobuster,
        mode,
        target,
        wordlist=wordlist,
        extensions=extensions,
        threads=threads,
        timeout=timeout,
        extra_args=extra_args,
    )


@mcp.tool()
def web_feroxbuster(
    url: str,
    wordlist: str = "",
    threads: int = 30,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> str:
    """Recursive content discovery with feroxbuster on an AUTHORIZED URL."""
    return _safe(
        wrappers.web_feroxbuster,
        url,
        wordlist=wordlist,
        threads=threads,
        timeout=timeout,
        extra_args=extra_args,
    )


@mcp.tool()
def web_dirsearch(
    url: str,
    wordlist: str = "",
    extensions: str = "",
    threads: int = 20,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> str:
    """Web path scanner (dirsearch portable) on an AUTHORIZED URL."""
    return _safe(
        wrappers.web_dirsearch,
        url,
        wordlist=wordlist,
        extensions=extensions,
        threads=threads,
        timeout=timeout,
        extra_args=extra_args,
    )


@mcp.tool()
def web_katana(
    url: str,
    depth: int = 2,
    js_crawl: bool = False,
    json: bool = False,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> str:
    """Crawl an AUTHORIZED site with katana (depth 1-10, js_crawl parses JS)."""
    return _safe(
        wrappers.web_katana,
        url,
        depth=depth,
        js_crawl=js_crawl,
        json=json,
        timeout=timeout,
        extra_args=extra_args,
    )


@mcp.tool()
def web_zap(
    action: str = "version", target: str = "", output: str = "", timeout: int = 300
) -> str:
    """OWASP ZAP Core (needs Java): action='version' or 'quick' headless baseline
    scan of an authorized URL (writes an HTML report and returns its path)."""
    return _safe(
        wrappers.web_zap, action=action, target=target, output=output, timeout=timeout
    )


# ---------------------------------------------------------------------------
# Password cracking
# ---------------------------------------------------------------------------


@mcp.tool()
def pass_hashcat(
    action: str = "version",
    hash_file: str = "",
    wordlist: str = "",
    hash_mode: str = "",
    attack_mode: int = 0,
    timeout: int = 300,
    extra_args: list[str] | None = None,
) -> str:
    """hashcat: action='version'|'benchmark'|'crack'. Crack ONLY hashes you own
    or are authorized to test; hash_mode e.g. '0' (MD5), '1000' (NTLM)."""
    return _safe(
        wrappers.pass_hashcat,
        action,
        hash_file=hash_file,
        wordlist=wordlist,
        hash_mode=hash_mode,
        attack_mode=attack_mode,
        timeout=timeout,
        extra_args=extra_args,
    )


# ---------------------------------------------------------------------------
# Network capture / MITM
# ---------------------------------------------------------------------------


@mcp.tool()
def net_tshark(
    action: str = "read",
    pcap: str = "",
    display_filter: str = "",
    fields: str = "",
    limit: int = 50,
    timeout: int = 120,
) -> str:
    """tshark: action='read' an offline pcap (optional display_filter and
    comma-separated fields e.g. 'ip.src,ip.dst,http.host'), 'interfaces', 'version'."""
    return _safe(
        wrappers.net_tshark,
        action=action,
        pcap=pcap,
        display_filter=display_filter,
        fields=fields,
        limit=limit,
        timeout=timeout,
    )


@mcp.tool()
def net_bettercap(
    action: str = "version",
    interface: str = "",
    eval_cmd: str = "",
    caplet: str = "",
    timeout: int = 60,
) -> str:
    """bettercap: action='version' or 'run' with eval_cmd / caplet on AUTHORIZED networks."""
    return _safe(
        wrappers.net_bettercap,
        action=action,
        interface=interface,
        eval_cmd=eval_cmd,
        caplet=caplet,
        timeout=timeout,
    )


@mcp.tool()
def net_mitmproxy(action: str = "version") -> str:
    """mitmproxy version info (run mitmproxy/mitmweb interactively yourself for proxy sessions)."""
    return _safe(wrappers.net_mitmproxy, action=action)


# ---------------------------------------------------------------------------
# Mobile / runtime instrumentation
# ---------------------------------------------------------------------------


@mcp.tool()
def mobile_adb(
    action: str = "devices",
    device: str = "",
    args: list[str] | None = None,
    timeout: int = 60,
) -> str:
    """adb wrapper for YOUR OWN Android devices/emulators: action=version|devices|
    logcat|shell|install. shell requires args=['ls','/sdcard']; install args=[apk]."""
    return _safe(
        wrappers.mobile_adb,
        action,
        device=device,
        args=args,
        timeout=timeout,
    )


@mcp.tool()
def mobile_frida(
    action: str = "version",
    target: str = "",
    usb: bool = True,
    timeout: int = 60,
) -> str:
    """Frida: action=version|devices|ps|ps_apps (usb=True targets -U devices)."""
    return _safe(
        wrappers.mobile_frida,
        action,
        target=target,
        usb=usb,
        timeout=timeout,
    )


@mcp.tool()
def mobile_objection(
    action: str = "version",
    target: str = "",
    timeout: int = 180,
) -> str:
    """objection: action='version' or 'patchapk' (target = APK you own)."""
    return _safe(wrappers.mobile_objection, action, target=target, timeout=timeout)


# ---------------------------------------------------------------------------
# Forensics / blue team
# ---------------------------------------------------------------------------


@mcp.tool()
def blue_yara(
    action: str = "version",
    rule: str = "",
    target: str = "",
    recursive: bool = True,
    timeout: int = 120,
) -> str:
    """YARA: action='version' or 'scan' a file/directory with a rule file."""
    return _safe(
        wrappers.blue_yara,
        action,
        rule=rule,
        target=target,
        recursive=recursive,
        timeout=timeout,
    )


@mcp.tool()
def blue_volatility(
    action: str = "version",
    plugin: str = "",
    image: str = "",
    plugin_args: list[str] | None = None,
    timeout: int = 300,
) -> str:
    """Volatility 3: action='version' or 'run' a plugin (e.g. windows.pslist,
    windows.cmdline) against a memory image you are authorized to analyze."""
    return _safe(
        wrappers.blue_volatility,
        action,
        plugin=plugin,
        image=image,
        plugin_args=plugin_args,
        timeout=timeout,
    )


@mcp.tool()
def blue_scapy(action: str = "pcap_summary", pcap: str = "", limit: int = 50) -> str:
    """scapy helper: summarize the first N packets of a pcap file."""
    return _safe(wrappers.blue_scapy, action=action, pcap=pcap, limit=limit)


# ---------------------------------------------------------------------------
# Framework / references
# ---------------------------------------------------------------------------


@mcp.tool()
def framework_msf(
    action: str = "version",
    resource: str = "",
    timeout: int = 300,
) -> str:
    """Metasploit Framework: action='version' or 'run' an .rc resource script
    (authorized labs only; never against third-party systems)."""
    return _safe(
        wrappers.framework_msf, action=action, resource=resource, timeout=timeout
    )


@mcp.tool()
def ref_wordlists(category: str = "", limit: int = 100) -> str:
    """List curated SecLists wordlists available for ffuf/gobuster/dirsearch/hashcat."""
    return _safe(wrappers.ref_wordlists, category=category, limit=limit)


@mcp.tool()
def ref_exploitdb(
    query: str = "",
    platform: str = "",
    type: str = "",
    limit: int = 20,
) -> str:
    """Search the local Exploit-DB CSV metadata index offline (read-only reference)."""
    return _safe(
        wrappers.ref_exploitdb, query=query, platform=platform, type=type, limit=limit
    )


@mcp.tool()
def ref_payloads(query: str = "", limit: int = 40) -> str:
    """Search PayloadsAllTheThings reference files by keyword."""
    return _safe(wrappers.ref_payloads, query=query, limit=limit)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
