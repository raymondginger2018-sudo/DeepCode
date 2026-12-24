"""Catalog of the Windows security-learning toolchain installed under F:\\STUDY\\pentools.

Single source of truth used by the ``pentools`` MCP server, the extension-api
bridge and the health check. Every entry points at paths relative to the
toolchain root (overridable with ``DEEPCODE_PENTOOLS_ROOT``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.retools.catalog import find_java

DEFAULT_PENTOOLS_ROOT = Path(r"F:\STUDY\pentools")
ROOT_ENV = "DEEPCODE_PENTOOLS_ROOT"


@dataclass(frozen=True, slots=True)
class ToolSpec:
    id: str
    name: str
    category: str
    kind: str  # cli | gui | python | java | reference | mixed
    version: str
    entries: dict[str, str]
    integrated_as: tuple[str, ...] = ()
    notes: str = ""
    needs_java: bool = False
    extra: dict[str, Any] = field(default_factory=dict)
    optional: bool = False

    def entry(self, key: str) -> str:
        return self.entries.get(key, "")


def pentools_root() -> Path:
    raw = os.environ.get(ROOT_ENV, "").strip()
    return Path(raw) if raw else DEFAULT_PENTOOLS_ROOT


def resolve_path(root_rel: str) -> Path | None:
    if not root_rel:
        return None
    p = Path(root_rel)
    if p.is_absolute():
        return p if p.exists() else None
    full = pentools_root() / root_rel
    return full if full.exists() else None


# Order follows the categories on disk under F:\STUDY\pentools.
TOOLS: tuple[ToolSpec, ...] = (
    # 01 — recon / OSINT / asset discovery
    ToolSpec(
        "nmap", "Nmap", "01_recon_osint", "cli", "7.993",
        {"nmap": "01_recon_osint/nmap/nmap.exe",
         "ncat": "01_recon_osint/nmap/ncat.exe",
         "nping": "01_recon_osint/nmap/nping.exe",
         "ndiff": "01_recon_osint/nmap/ndiff.bat",
         "npcap_installer": "01_recon_osint/nmap/$PLUGINSDIR/npcap-1.90.exe"},
        ("recon_nmap", "pentools_launch"),
        "Port/service/OS scanner + NSE scripts; Npcap installer bundled for live capture",
    ),
    ToolSpec(
        "subfinder", "subfinder", "01_recon_osint", "cli", "2.17.0",
        {"exe": "01_recon_osint/subfinder/subfinder.exe"},
        ("recon_subfinder",), "Passive subdomain enumeration",
    ),
    ToolSpec(
        "amass", "OWASP Amass", "01_recon_osint", "cli", "5.1.3",
        {"exe": "01_recon_osint/amass/amass.exe"},
        ("recon_amass",), "In-depth DNS enumeration / attack-surface mapping "
        "(2026-12-22 restored after user disabled 360 active defense; re-run "
        "install_pentools.py --only amass if quarantined again)",
    ),
    ToolSpec(
        "dnsx", "dnsx", "01_recon_osint", "cli", "1.3.1",
        {"exe": "01_recon_osint/dnsx/dnsx.exe"},
        ("recon_dnsx",), "DNS toolkit (A/CNAME/PTR/bruteforce)",
    ),
    ToolSpec(
        "httpx", "httpx (ProjectDiscovery)", "01_recon_osint", "cli", "1.13.1",
        {"exe": "01_recon_osint/httpx/httpx.exe"},
        ("recon_httpx",), "HTTP probe: status/title/tech/TLS",
    ),
    ToolSpec(
        "gau", "gau", "01_recon_osint", "cli", "2.2.4",
        {"exe": "01_recon_osint/gau/gau.exe"},
        ("recon_gau",), "Fetch known URLs from Wayback/CommonCrawl/OTX",
    ),

    # 02 — web application security
    ToolSpec(
        "sqlmap", "sqlmap", "02_web_security", "python", "1.10",
        {"script": "02_web_security/sqlmap/sqlmap.py"},
        ("web_sqlmap",), "Automatic SQL injection detection/exploitation (authorized targets only)",
    ),
    ToolSpec(
        "ffuf", "ffuf", "02_web_security", "cli", "2.3.0",
        {"exe": "02_web_security/ffuf/ffuf.exe"},
        ("web_ffuf",), "Fast web fuzzer (directories/params/vhosts)",
    ),
    ToolSpec(
        "nuclei", "nuclei", "02_web_security", "cli", "3.11.1",
        {"exe": "02_web_security/nuclei/nuclei.exe"},
        ("web_nuclei",), "Template-based vulnerability scanner "
        "(2026-12-22 restored after user disabled 360 active defense; re-run "
        "install_pentools.py --only nuclei if quarantined again)",
    ),
    ToolSpec(
        "gobuster", "gobuster", "02_web_security", "cli", "3.8.2",
        {"exe": "02_web_security/gobuster/gobuster.exe"},
        ("web_gobuster",), "Directory/DNS/vhost brute forcing",
    ),
    ToolSpec(
        "feroxbuster", "feroxbuster", "02_web_security", "cli", "2.14.0",
        {"exe": "02_web_security/feroxbuster/feroxbuster.exe"},
        ("web_feroxbuster",), "Recursive content discovery in Rust",
    ),
    ToolSpec(
        "dirsearch", "dirsearch", "02_web_security", "cli", "0.5.0",
        {"cmd": "02_web_security/dirsearch/dirsearch.cmd",
         "python": "02_web_security/dirsearch/python/python.exe",
         "script": "02_web_security/dirsearch/app/dirsearch.py"},
        ("web_dirsearch",), "Web path scanner (portable Windows build)",
    ),
    ToolSpec(
        "katana", "katana", "02_web_security", "cli", "1.9.0",
        {"exe": "02_web_security/katana/katana.exe"},
        ("web_katana",), "Next-gen crawler (standard/headless)",
    ),
    ToolSpec(
        "zap", "OWASP ZAP", "02_web_security", "java", "2.17.1",
        {"core": "02_web_security/zap/zap.bat",
         "jar": "02_web_security/zap/zap-2.17.1.jar"},
        ("web_zap", "pentools_launch"),
        "Open-source web app scanner/proxy (Core package; needs Java)", True,
    ),

    # 03 — password cracking
    ToolSpec(
        "hashcat", "hashcat", "03_password_cracking", "cli", "8.1.0",
        {"exe": "03_password_cracking/hashcat/hashcat.exe"},
        ("pass_hashcat",), "GPU/CPU password recovery (authorized hashes only)",
    ),

    # 04 — network capture / MITM
    ToolSpec(
        "wireshark", "Wireshark / tshark", "04_network_forensics", "mixed", "4.6.11",
        {"tshark": "04_network_forensics/wireshark/tshark.exe",
         "dumpcap": "04_network_forensics/wireshark/dumpcap.exe",
         "editcap": "04_network_forensics/wireshark/editcap.exe",
         "capinfos": "04_network_forensics/wireshark/capinfos.exe",
         "gui": "04_network_forensics/wireshark/Wireshark.exe"},
        ("net_tshark", "pentools_launch"),
        "Protocol analyzer (CLI tshark/dumpcap + GUI); live capture needs Npcap",
    ),
    ToolSpec(
        "bettercap", "bettercap", "04_network_forensics", "cli", "2.42.0",
        {"exe": "04_network_forensics/bettercap/bettercap.exe"},
        ("net_bettercap",), "Network recon/MITM framework (authorized networks only)",
    ),

    # 05 — mobile / runtime instrumentation
    ToolSpec(
        "platform_tools", "Android platform-tools (adb)", "05_mobile_runtime", "cli", "latest",
        {"adb": "05_mobile_runtime/platform-tools/adb.exe",
         "fastboot": "05_mobile_runtime/platform-tools/fastboot.exe"},
        ("mobile_adb",), "adb/fastboot for Android testing",
    ),
    ToolSpec(
        "frida", "Frida", "05_mobile_runtime", "python", "17.32.1",
        {"cli": "08_python_venv/venv/Scripts/frida.exe",
         "ps": "08_python_venv/venv/Scripts/frida-ps.exe",
         "trace": "08_python_venv/venv/Scripts/frida-trace.exe",
         "ls_devices": "08_python_venv/venv/Scripts/frida-ls-devices.exe",
         "python": "08_python_venv/venv/Scripts/python.exe"},
        ("mobile_frida",), "Dynamic instrumentation (hooking) for desktop/mobile apps",
    ),
    ToolSpec(
        "objection", "objection", "05_mobile_runtime", "python", "1.x",
        {"cli": "08_python_venv/venv/Scripts/objection.exe"},
        ("mobile_objection",), "Frida-powered mobile runtime exploration (patchapk/explore)",
    ),
    ToolSpec(
        "mitmproxy", "mitmproxy", "05_mobile_runtime", "python", "12.x",
        {"cli": "08_python_venv/venv/Scripts/mitmproxy.exe",
         "dump": "08_python_venv/venv/Scripts/mitmdump.exe",
         "web": "08_python_venv/venv/Scripts/mitmweb.exe"},
        ("net_mitmproxy", "web_mitmproxy"), "Interactive HTTPS MITM proxy/CLI",
    ),

    # 06 — forensics / blue team
    ToolSpec(
        "yara", "YARA", "06_forensics_blue", "cli", "4.6.0",
        {"exe": "06_forensics_blue/yara/yara64.exe"},
        ("blue_yara",), "Pattern-matching rules for malware/forensics",
    ),
    ToolSpec(
        "volatility3", "Volatility 3", "06_forensics_blue", "cli", "2.28.2",
        {"exe": "06_forensics_blue/volatility3/vol.exe"},
        ("blue_volatility",), "Memory forensics framework (Windows standalone exe)",
    ),
    ToolSpec(
        "cyberchef", "CyberChef", "06_forensics_blue", "gui", "11.7.0",
        {"html": "06_forensics_blue/cyberchef/CyberChef_v11.7.0.html",
         "dir": "06_forensics_blue/cyberchef"},
        ("pentools_launch", "blue_cyberchef"), "Offline 'cyber swiss army knife' (static HTML app)",
    ),
    ToolSpec(
        "python_venv", "Sec Python venv", "08_python_venv", "python", "3.13 / 9 pkgs",
        {"python": "08_python_venv/venv/Scripts/python.exe"},
        ("blue_scapy", "web_mitmproxy"),
        "frida-tools/objection/mitmproxy/yara-python/scapy/impacket/pwntools/requests/bs4",
    ),

    # 07 — frameworks + reference databases / wordlists
    ToolSpec(
        "metasploit", "Metasploit Framework", "07_framework_refs", "mixed", "6.5.16",
        {"console": "07_framework_refs/metasploit/bin/msfconsole.bat",
         "ruby": "07_framework_refs/metasploit/embedded/bin/ruby.exe",
         "script": "07_framework_refs/metasploit/embedded/framework/msfconsole"},
        ("framework_msf",), "Exploitation framework (msfconsole -q -r script; authorized labs only)",
    ),
    ToolSpec(
        "seclists", "SecLists (curated)", "07_framework_refs", "reference", "2026-12",
        {"common": "07_framework_refs/seclists/Discovery/Web-Content/common.txt",
         "raft_small": "07_framework_refs/seclists/Discovery/Web-Content/raft-small-words.txt",
         "raft_medium": "07_framework_refs/seclists/Discovery/Web-Content/raft-medium-words.txt",
         "dir_small": "07_framework_refs/seclists/Discovery/Web-Content/DirBuster-2007_directory-list-2.3-small.txt",
         "dir_medium": "07_framework_refs/seclists/Discovery/Web-Content/DirBuster-2007_directory-list-2.3-medium.txt",
         "dns_subdomains": "07_framework_refs/seclists/Discovery/DNS/subdomains-top1million-5000.txt",
         "usernames": "07_framework_refs/seclists/Usernames/top-usernames-shortlist.txt",
         "pass_10k": "07_framework_refs/seclists/Passwords/Common-Credentials/10k-most-common.txt",
         "pass_100k": "07_framework_refs/seclists/Passwords/Common-Credentials/Pwdb_top-100000.txt"},
        ("ref_wordlists",), "Curated wordlists for ffuf/gobuster/dirsearch/hashcat",
    ),
    ToolSpec(
        "exploitdb", "Exploit-DB metadata", "07_framework_refs", "reference", "2026-12",
        {"exploits_csv": "07_framework_refs/exploitdb/files_exploits.csv",
         "shellcodes_csv": "07_framework_refs/exploitdb/files_shellcodes.csv"},
        ("ref_exploitdb",), "Local searchable exploit/shellcode index (CSV from offensive-security/exploitdb)",
    ),
    ToolSpec(
        "payloads", "PayloadsAllTheThings", "07_framework_refs", "reference", "2026-12",
        {"readme": "07_framework_refs/PayloadsAllTheThings/README.md",
         "root": "07_framework_refs/PayloadsAllTheThings"},
        ("ref_payloads",), "Reference payloads/checklists per vulnerability class",
    ),
)

TOOL_BY_ID: dict[str, ToolSpec] = {t.id: t for t in TOOLS}


def get_tool(tool_id: str) -> ToolSpec:
    if tool_id not in TOOL_BY_ID:
        raise KeyError(
            f"unknown pentools tool {tool_id!r}; known: {', '.join(sorted(TOOL_BY_ID))}"
        )
    return TOOL_BY_ID[tool_id]


def tool_entry(tool_id: str, key: str) -> Path | None:
    spec = get_tool(tool_id)
    rel = spec.entry(key)
    return resolve_path(rel) if rel else None


def require_entry(tool_id: str, key: str) -> Path:
    path = tool_entry(tool_id, key)
    if path is None or not path.is_file():
        rel = get_tool(tool_id).entry(key)
        raise FileNotFoundError(
            f"pentools entry missing: {tool_id}.{key} -> {pentools_root() / rel if rel else '<unset>'}"
        )
    return path


def _entry_fallback(spec: ToolSpec, key: str) -> Path | None:
    """Allow tools whose archive layout differs slightly from the primary name."""
    direct = tool_entry(spec.id, key)
    if direct and direct.exists():
        return direct
    rel = spec.entry(key)
    if not rel:
        return None
    parent = (pentools_root() / rel).parent
    stem = Path(rel).stem
    if parent.is_dir():
        target = stem.lower()
        for cand in parent.iterdir():
            if cand.is_file() and cand.stem.lower() == target:
                return cand
    return None


def tool_health(spec: ToolSpec) -> dict[str, Any]:
    entries: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for key, rel in spec.entries.items():
        path = resolve_path(rel)
        ok = bool(path and path.exists())
        entries[key] = {"path": str(pentools_root() / rel), "ok": ok}
        if not ok:
            missing.append(key)
    return {
        "id": spec.id,
        "name": spec.name,
        "category": spec.category,
        "kind": spec.kind,
        "version": spec.version,
        "integrated_as": list(spec.integrated_as),
        "notes": spec.notes,
        "needs_java": spec.needs_java,
        "optional": spec.optional,
        "ok": not missing,
        "missing": missing,
        "entries": entries,
    }


def health(*, category: str = "") -> dict[str, Any]:
    specs = [t for t in TOOLS if not category or t.category == category]
    reports = [tool_health(t) for t in specs]
    java = find_java()
    required = [r for r in reports if not r.get("optional")]
    optional_missing = [r["id"] for r in reports if r.get("optional") and not r["ok"]]
    return {
        "root": str(pentools_root()),
        "root_exists": pentools_root().is_dir(),
        "java": str(java) if java else "",
        "python_venv": str(tool_entry("python_venv", "python") or ""),
        "tools_total": len(required),
        "tools_ok": sum(1 for r in required if r["ok"]),
        "optional_missing": optional_missing,
        "tools": reports,
    }


def catalog(*, category: str = "", include_entries: bool = True) -> dict[str, Any]:
    specs = [t for t in TOOLS if not category or t.category == category]
    items: list[dict[str, Any]] = []
    for spec in specs:
        item: dict[str, Any] = {
            "id": spec.id, "name": spec.name, "category": spec.category,
            "kind": spec.kind, "version": spec.version,
            "integrated_as": list(spec.integrated_as), "notes": spec.notes,
            "needs_java": spec.needs_java, "optional": spec.optional,
            "available": tool_health(spec)["ok"],
        }
        if include_entries:
            item["entries"] = {
                k: {"path": str(pentools_root() / v), "exists": bool(resolve_path(v))}
                for k, v in spec.entries.items()
            }
        items.append(item)
    return {
        "root": str(pentools_root()),
        "java": str(find_java() or ""),
        "count": len(items),
        "tools": items,
    }


__all__ = [
    "DEFAULT_PENTOOLS_ROOT",
    "TOOLS",
    "TOOL_BY_ID",
    "ToolSpec",
    "catalog",
    "find_java",
    "get_tool",
    "health",
    "pentools_root",
    "require_entry",
    "resolve_path",
    "tool_entry",
    "tool_health",
]
