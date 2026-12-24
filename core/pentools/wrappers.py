"""Wrappers for the security-learning toolchain under F:\\STUDY\\pentools.

Every function returns a JSON-serialisable dict with ``ok`` (or raises
``RetoolError`` for invalid arguments). Subprocess discipline is inherited from
``core.retools.runner``: argv list only, shell=False, stdin=DEVNULL by default,
CREATE_NO_WINDOW, bounded timeout, capped output. Tools that scan/crack/exploit
are meant for authorized labs and local targets only.
"""

from __future__ import annotations

import csv
import json
import re
import tempfile
from pathlib import Path
from typing import Any

from core.pentools.catalog import get_tool, pentools_root, require_entry, resolve_path
from core.retools.catalog import find_java
from core.retools.runner import (
    RetoolError,
    cap_text,
    json_result,
    require_file,
    run_process,
)

PentoolError = RetoolError

_DOMAIN_RE = re.compile(r"^(?!-)[A-Za-z0-9.-]{1,253}(?<!-)$")
_URL_RE = re.compile(r"^https?://[^\s]+$", re.I)
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/,@+=%~&?!#\[\]-]+$")
_SAFE_WORD_RE = re.compile(r"^[A-Za-z0-9_,.*\-]+$")


def _check_domain(value: str, field: str = "domain") -> str:
    v = (value or "").strip()
    if not v or not _DOMAIN_RE.match(v):
        raise PentoolError("bad_argument", f"{field} must be a plain hostname (no scheme/path/options): {value!r}")
    return v


def _check_url(value: str, field: str = "url") -> str:
    v = (value or "").strip()
    if not _URL_RE.match(v):
        raise PentoolError("bad_argument", f"{field} must start with http:// or https://: {value!r}")
    return v


def _check_word_token(value: str, field: str) -> str:
    v = (value or "").strip()
    if v and not _SAFE_WORD_RE.match(v):
        raise PentoolError("bad_argument", f"{field} contains unsupported characters: {value!r}")
    return v


def _check_int(value: Any, field: str, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise PentoolError("bad_argument", f"{field} must be an integer, got {value!r}") from exc
    if n < lo or n > hi:
        raise PentoolError("bad_argument", f"{field} must be between {lo} and {hi}, got {n}")
    return n


def _extra_args(extra: Any, field: str = "extra_args") -> list[str]:
    if not extra:
        return []
    if not isinstance(extra, (list, tuple)):
        raise PentoolError("bad_argument", f"{field} must be a list of CLI arguments")
    out: list[str] = []
    for item in extra:
        s = str(item)
        if "\x00" in s or "\r" in s or "\n" in s:
            raise PentoolError("bad_argument", f"{field} item contains control characters")
        out.append(s)
    return out


def _run(tool_id: str, key: str, args: list[str], *, timeout: int = 120, **kw: Any) -> dict[str, Any]:
    exe = require_entry(tool_id, key)
    return run_process([str(exe), *args], timeout=timeout, **kw)


def _resolve_wordlist(wordlist: str = "", default_key: str = "common") -> Path:
    if not wordlist:
        return require_entry("seclists", default_key)
    p = Path(wordlist).expanduser()
    if p.is_file():
        return p.resolve()
    for base in (pentools_root(), pentools_root() / "07_framework_refs" / "seclists"):
        cand = base / wordlist
        if cand.is_file():
            return cand.resolve()
    raise PentoolError(
        "wordlist_not_found",
        f"wordlist not found: {wordlist}",
        hint="pass an absolute path or a key from ref_wordlists (or leave empty for common.txt)",
    )


# ---------------------------------------------------------------------------
# 01 — recon / OSINT
# ---------------------------------------------------------------------------


def recon_nmap(
    target: str,
    *,
    ports: str = "",
    scan_type: str = "connect",
    ping_only: bool = False,
    service_version: bool = True,
    os_detect: bool = False,
    scripts: str = "",
    timeout: int = 300,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Run Nmap against an authorized host/CIDR. scan_type: connect (-sT, no admin)
    | syn (-sS, needs Npcap/admin) | udp (-sU) | ack (-sA)."""
    tgt = (target or "").strip()
    if not tgt or tgt.startswith("-") or not _SAFE_TOKEN_RE.match(tgt):
        raise PentoolError("bad_argument", f"invalid target: {target!r}")
    flags: list[str] = []
    if ping_only:
        flags.append("-sn")
    else:
        flags.extend({
            "connect": ["-sT"], "syn": ["-sS"], "udp": ["-sU"], "ack": ["-sA"],
        }.get((scan_type or "connect").strip().lower(), ["-sT"]))
        if service_version:
            flags.append("-sV")
        if os_detect:
            flags.append("-O")
    if ports:
        if not _SAFE_WORD_RE.match(ports.strip()):
            raise PentoolError("bad_argument", f"invalid ports expression: {ports!r}")
        flags += ["-p", ports.strip()]
    if scripts:
        sc = scripts.strip()
        if not _SAFE_WORD_RE.match(sc):
            raise PentoolError("bad_argument", f"invalid NSE script list: {scripts!r}")
        flags += ["--script", sc]
    flags += ["-n", "-T4"]
    argv = [*flags, *_extra_args(extra_args), "--", tgt]
    result = _run("nmap", "nmap", argv, timeout=timeout)
    result.update({"tool": "nmap", "target": tgt, "action": "scan"})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def recon_subfinder(
    domain: str,
    *,
    all_sources: bool = False,
    recursive: bool = False,
    limit: int = 500,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Passive subdomain enumeration with subfinder."""
    dom = _check_domain(domain)
    flags = ["-d", dom, "-silent", "-nc", "-max-time", str(_check_int(timeout, "timeout", 5, 900))]
    if all_sources:
        flags.append("-all")
    if recursive:
        flags.append("-recursive")
    argv = [*flags, *_extra_args(extra_args)]
    result = _run("subfinder", "exe", argv, timeout=timeout + 30)
    result.update({"tool": "subfinder", "domain": dom, "action": "enum"})
    if result.get("ok"):
        lines = [ln for ln in result.get("stdout", "").splitlines() if ln.strip()]
        result["count"] = len(lines)
        result["text"] = "\n".join(lines[:limit])
        result["truncated_lines"] = max(0, len(lines) - limit)
    return result


def recon_dnsx(
    domains: list[str] | str,
    *,
    record_types: str = "a",
    resolver: str = "",
    json: bool = True,
    timeout: int = 180,
) -> dict[str, Any]:
    """Resolve A/AAAA/CNAME/NS/MX/TXT/PTR for a domain list via stdin."""
    if isinstance(domains, str):
        items = [x.strip() for x in re.split(r"[\s,]+", domains) if x.strip()]
    else:
        items = [str(x).strip() for x in domains if str(x).strip()]
    if not items:
        raise PentoolError("bad_argument", "at least one domain is required")
    if len(items) > 500:
        raise PentoolError("bad_argument", "too many domains (max 500)")
    for d in items:
        _check_domain(d, "domains[]")
    rt = _check_word_token(record_types, "record_types")
    flags = ["-silent", "-nc", "-rt", rt or "a"]
    if resolver:
        res = resolver.strip()
        if not re.match(r"^[A-Za-z0-9_.:\-]+$", res):
            raise PentoolError("bad_argument", f"invalid resolver: {resolver!r}")
        flags += ["-r", res]
    if json:
        flags.append("-json")
    result = _run("dnsx", "exe", flags, timeout=timeout, input_text="\n".join(items) + "\n")
    result.update({"tool": "dnsx", "count": len(items), "record_types": rt})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def recon_httpx(
    targets: list[str] | str,
    *,
    status_code: bool = True,
    title: bool = True,
    tech_detect: bool = True,
    json: bool = False,
    timeout: int = 180,
) -> dict[str, Any]:
    """Probe live HTTP(S) hosts with ProjectDiscovery httpx."""
    if isinstance(targets, str):
        items = [x.strip() for x in re.split(r"[\s,]+", targets) if x.strip()]
    else:
        items = [str(x).strip() for x in targets if str(x).strip()]
    if not items:
        raise PentoolError("bad_argument", "at least one URL/host is required")
    if len(items) > 500:
        raise PentoolError("bad_argument", "too many targets (max 500)")
    flags = ["-silent", "-nc"]
    if status_code:
        flags.append("-sc")
    if title:
        flags.append("-title")
    if tech_detect:
        flags.append("-td")
    if json:
        flags.append("-json")
    result = _run("httpx", "exe", flags, timeout=timeout, input_text="\n".join(items) + "\n")
    result.update({"tool": "httpx", "count": len(items)})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def recon_gau(
    domain: str,
    *,
    include_subs: bool = True,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch known URLs (Wayback/CommonCrawl/OTX) for a domain with gau."""
    dom = _check_domain(domain)
    flags = ["--threads", "5", "--timeout", str(_check_int(timeout, "timeout", 5, 600))]
    if include_subs:
        flags.append("--subs")
    result = _run("gau", "exe", [*flags, *_extra_args(extra_args), dom], timeout=timeout + 30)
    result.update({"tool": "gau", "domain": dom})
    if result.get("ok"):
        lines = [ln for ln in result.get("stdout", "").splitlines() if ln.strip()]
        result["count"] = len(lines)
        result["text"] = "\n".join(lines[:500])
    return result


def recon_amass(
    domain: str,
    *,
    mode: str = "passive",
    timeout: int = 300,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """OWASP Amass enumeration (mode='passive' | 'active')."""
    dom = _check_domain(domain)
    m = (mode or "passive").strip().lower()
    if m not in ("passive", "active"):
        raise PentoolError("bad_argument", "mode must be 'passive' or 'active'")
    flags = ["enum", "-d", dom, "-timeout", str(max(1, timeout // 60))]
    if m == "passive":
        flags.append("-passive")
    result = _run("amass", "exe", [*flags, *_extra_args(extra_args)], timeout=timeout + 30)
    result.update({"tool": "amass", "domain": dom, "mode": m})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


# ---------------------------------------------------------------------------
# 02 — web security
# ---------------------------------------------------------------------------


def web_sqlmap(
    url: str,
    *,
    level: int = 1,
    risk: int = 1,
    batch: bool = True,
    dbs: bool = False,
    timeout: int = 300,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Run sqlmap against an AUTHORIZED URL (basic detection by default)."""
    u = _check_url(url)
    lvl = _check_int(level, "level", 1, 5)
    rsk = _check_int(risk, "risk", 1, 5)
    py = require_entry("python_venv", "python")
    script = require_entry("sqlmap", "script")
    argv = [str(py), str(script), "-u", u, "--level", str(lvl), "--risk", str(rsk), "--smart"]
    if batch:
        argv.append("--batch")
    if dbs:
        argv.append("--dbs")
    argv += _extra_args(extra_args)
    result = run_process(argv, timeout=timeout, cwd=script.parent)
    result.update({"tool": "sqlmap", "url": u, "level": lvl, "risk": rsk})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def _ffuf_output(result: dict[str, Any], path: Path) -> dict[str, Any]:
    if path.is_file():
        text = path.read_text(encoding="utf-8", errors="replace")
        capped, trunc = cap_text(text, 60_000)
        result["text"] = capped
        result["truncated"] = bool(result.get("truncated")) or trunc
        try:
            result["data"] = json_result({"ok": True, "stdout": text})["data"]
        except Exception:
            pass
    return result


def web_ffuf(
    url: str,
    *,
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
) -> dict[str, Any]:
    """Fuzz an authorized URL with ffuf. URL must contain the FUZZ keyword.
    wordlist defaults to curated SecLists common.txt; headers are ['Name: value']."""
    u = _check_url(url)
    if "FUZZ" not in u:
        raise PentoolError("bad_argument", "url must contain the FUZZ keyword", hint="e.g. https://target/FUZZ")
    wl = _resolve_wordlist(wordlist)
    m = (method or "GET").strip().upper()
    if not re.match(r"^[A-Z]+$", m):
        raise PentoolError("bad_argument", f"invalid method: {method!r}")
    th = _check_int(threads, "threads", 1, 200)
    mc = _check_word_token(match_codes, "match_codes")
    argv = [str(require_entry("ffuf", "exe")), "-u", u, "-w", str(wl), "-X", m, "-t", str(th)]
    if mc:
        argv += ["-mc", mc]
    if filter_size:
        argv += ["-fs", _check_word_token(filter_size, "filter_size")]
    if rate:
        argv += ["-rate", str(_check_int(rate, "rate", 0, 5000))]
    if post_data:
        argv += ["-d", post_data]
    for h in headers or []:
        if not isinstance(h, str) or ":" not in h or "\r" in h or "\n" in h:
            raise PentoolError("bad_argument", f"invalid header (expected 'Name: value'): {h!r}")
        argv += ["-H", h]
    tmp_path: Path | None = None
    if json:
        fd, name = tempfile.mkstemp(prefix="pentools-ffuf-", suffix=".json")
        import os as _os
        _os.close(fd)
        tmp_path = Path(name)
        argv += ["-of", "json", "-o", str(tmp_path)]
    else:
        argv.append("-s")
    argv += _extra_args(extra_args)
    result = run_process(argv, timeout=timeout, cwd=wl.parent)
    result.update({"tool": "ffuf", "url": u, "wordlist": str(wl)})
    if tmp_path is not None:
        _ffuf_output(result, tmp_path)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    elif result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def web_nuclei(
    target: str = "",
    *,
    action: str = "scan",
    severity: str = "",
    tags: str = "",
    templates: str = "",
    json: bool = False,
    timeout: int = 300,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Template-based scanning with nuclei (action='version' | 'scan')."""
    act = (action or "scan").strip().lower()
    if act == "version":
        result = _run("nuclei", "exe", ["-version"], timeout=30)
        result.update({"tool": "nuclei", "action": "version"})
        result["text"] = (result.get("stdout") or result.get("stderr") or "").strip()
        return result
    if act != "scan":
        raise PentoolError("bad_argument", "action must be 'version' or 'scan'")
    u = _check_url(target, "target")
    flags = ["-u", u, "-nc", "-silent", "-no-meta"]
    if severity:
        flags += ["-severity", _check_word_token(severity, "severity")]
    if tags:
        flags += ["-tags", _check_word_token(tags, "tags")]
    if templates:
        tp = Path(templates).expanduser()
        if not tp.is_dir():
            raise PentoolError("bad_argument", f"templates directory not found: {templates}")
        flags += ["-t", str(tp)]
    if json:
        flags.append("-jsonl")
    flags += _extra_args(extra_args)
    result = _run("nuclei", "exe", flags, timeout=timeout)
    result.update({"tool": "nuclei", "action": "scan", "target": u})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def web_gobuster(
    mode: str,
    target: str,
    *,
    wordlist: str = "",
    extensions: str = "",
    threads: int = 20,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """gobuster mode: dir | dns | vhost | fuzz."""
    md = (mode or "").strip().lower()
    if md not in ("dir", "dns", "vhost", "fuzz"):
        raise PentoolError("bad_argument", "mode must be dir|dns|vhost|fuzz")
    wl = _resolve_wordlist(wordlist, "common" if md != "dns" else "dns_subdomains")
    th = _check_int(threads, "threads", 1, 200)
    tgt = (target or "").strip()
    if not tgt or tgt.startswith("-"):
        raise PentoolError("bad_argument", f"invalid target: {target!r}")
    flags = [md]
    if md in ("dir", "vhost", "fuzz"):
        flags += ["-u", _check_url(tgt) if md != "vhost" else tgt]
    else:
        flags += ["-d", _check_domain(tgt)]
    flags += ["-w", str(wl), "-t", str(th), "--no-error"]
    if extensions:
        flags += ["-x", _check_word_token(extensions, "extensions")]
    flags += _extra_args(extra_args)
    result = _run("gobuster", "exe", flags, timeout=timeout, cwd=wl.parent)
    result.update({"tool": "gobuster", "mode": md, "target": tgt, "wordlist": str(wl)})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def web_feroxbuster(
    url: str,
    *,
    wordlist: str = "",
    threads: int = 30,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Recursive content discovery with feroxbuster."""
    u = _check_url(url)
    wl = _resolve_wordlist(wordlist)
    th = _check_int(threads, "threads", 1, 200)
    flags = ["-u", u, "-w", str(wl), "-t", str(th), "--silent", "--no-state"]
    flags += _extra_args(extra_args)
    result = _run("feroxbuster", "exe", flags, timeout=timeout, cwd=wl.parent)
    result.update({"tool": "feroxbuster", "url": u, "wordlist": str(wl)})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def web_dirsearch(
    url: str,
    *,
    wordlist: str = "",
    extensions: str = "",
    threads: int = 20,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Scan web paths with dirsearch (portable build)."""
    u = _check_url(url)
    th = _check_int(threads, "threads", 1, 200)
    flags = ["-u", u, "--no-color", "--plain-text-report=-"]
    flags += ["-t", str(th), "--quiet"]
    if wordlist:
        wl = _resolve_wordlist(wordlist)
        flags += ["-w", str(wl)]
    if extensions:
        flags += ["-e", _check_word_token(extensions, "extensions")]
    flags += _extra_args(extra_args)
    py = require_entry("dirsearch", "python")
    script = require_entry("dirsearch", "script")
    result = run_process([str(py), str(script), *flags], timeout=timeout, cwd=script.parent)
    result.update({"tool": "dirsearch", "url": u})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def web_katana(
    url: str,
    *,
    depth: int = 2,
    js_crawl: bool = False,
    json: bool = False,
    timeout: int = 180,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Crawl an authorized site with katana."""
    u = _check_url(url)
    d = _check_int(depth, "depth", 1, 10)
    flags = ["-u", u, "-d", str(d), "-silent", "-nc"]
    if js_crawl:
        flags.append("-jc")
    if json:
        flags.append("-jsonl")
    flags += _extra_args(extra_args)
    result = _run("katana", "exe", flags, timeout=timeout)
    result.update({"tool": "katana", "url": u, "depth": d})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def web_zap(
    *,
    action: str = "version",
    target: str = "",
    output: str = "",
    timeout: int = 300,
) -> dict[str, Any]:
    """OWASP ZAP Core: action='version' or headless 'quick' scan of an authorized URL."""
    act = (action or "version").strip().lower()
    bat = require_entry("zap", "core")
    if act == "version":
        result = run_process([str(bat), "-version"], timeout=90, cwd=bat.parent)
        result.update({"tool": "zap", "action": "version"})
        lines = [ln.strip() for ln in (result.get("stdout") or result.get("stderr") or "").splitlines() if ln.strip()]
        result["text"] = lines[-1] if lines else ""
        return result
    if act != "quick":
        raise PentoolError("bad_argument", "action must be 'version' or 'quick'")
    u = _check_url(target, "target")
    out = Path(output).expanduser().resolve() if output else Path(tempfile.mkdtemp(prefix="pentools-zap-")) / "zap-report.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    argv = [str(bat), "-cmd", "-quickurl", u, "-quickout", str(out), "-quickprogress", "-silent"]
    result = run_process(argv, timeout=timeout, cwd=bat.parent)
    result.update({"tool": "zap", "action": "quick", "url": u, "output": str(out)})
    if out.is_file():
        result["output_size"] = out.stat().st_size
    return result


# ---------------------------------------------------------------------------
# 03 — password cracking
# ---------------------------------------------------------------------------


def pass_hashcat(
    action: str = "version",
    *,
    hash_file: str = "",
    wordlist: str = "",
    hash_mode: str = "",
    attack_mode: int = 0,
    timeout: int = 300,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """hashcat wrapper: action='version'|'benchmark'|'crack'. Only crack hashes you own."""
    act = (action or "version").strip().lower()
    if act == "version":
        result = _run("hashcat", "exe", ["--version"], timeout=30)
        result.update({"tool": "hashcat", "action": "version"})
        result["text"] = (result.get("stdout") or result.get("stderr") or "").strip()
        return result
    if act == "benchmark":
        result = _run("hashcat", "exe", ["-b", *([] if not hash_mode else ["-m", _check_word_token(hash_mode, "hash_mode")])], timeout=timeout)
        result.update({"tool": "hashcat", "action": "benchmark"})
        result["text"] = result.get("stdout", "")
        return result
    if act != "crack":
        raise PentoolError("bad_argument", "action must be version|benchmark|crack")
    hf = require_file(hash_file, "hash_file")
    if not wordlist:
        raise PentoolError("missing_argument", "wordlist is required for action='crack'")
    wl = _resolve_wordlist(wordlist, "pass_10k")
    am = _check_int(attack_mode, "attack_mode", 0, 9)
    flags = ["-a", str(am)]
    if hash_mode:
        flags += ["-m", _check_word_token(hash_mode, "hash_mode")]
    flags += ["--potfile-disable", "--status", "--status-timer=10"]
    flags += _extra_args(extra_args) + [str(hf), str(wl)]
    result = _run("hashcat", "exe", flags, timeout=timeout)
    result.update({"tool": "hashcat", "action": "crack", "hash_file": str(hf), "wordlist": str(wl)})
    return result


# ---------------------------------------------------------------------------
# 04 — network capture / MITM
# ---------------------------------------------------------------------------


def net_tshark(
    *,
    action: str = "read",
    pcap: str = "",
    display_filter: str = "",
    fields: str = "",
    limit: int = 50,
    timeout: int = 120,
) -> dict[str, Any]:
    """tshark: action='read' (offline pcap), 'interfaces', 'version'."""
    act = (action or "read").strip().lower()
    if act == "version":
        result = _run("wireshark", "tshark", ["-v"], timeout=30)
        result["text"] = (result.get("stdout") or "").splitlines()[0] if result.get("ok") else ""
        result.update({"tool": "tshark", "action": "version"})
        return result
    if act == "interfaces":
        result = _run("wireshark", "tshark", ["-D"], timeout=30)
        result.update({"tool": "tshark", "action": "interfaces"})
        result["text"] = result.get("stdout", "")
        return result
    if act != "read":
        raise PentoolError("bad_argument", "action must be read|interfaces|version")
    path = require_file(pcap, "pcap")
    lim = _check_int(limit, "limit", 1, 5000)
    flags = ["-r", str(path), "-c", str(lim), "-n"]
    if display_filter:
        if "\r" in display_filter or "\n" in display_filter:
            raise PentoolError("bad_argument", "display_filter must be a single line")
        flags += ["-Y", display_filter]
    if fields:
        flds = fields.strip()
        if not re.match(r"^[A-Za-z0-9_,.\-]+$", flds):
            raise PentoolError("bad_argument", f"invalid fields expression: {fields!r}")
        flags += ["-T", "fields", "-E", "header=y", "-E", "separator=|"]
        for f in flds.split(","):
            if f.strip():
                flags += ["-e", f.strip()]
    result = _run("wireshark", "tshark", flags, timeout=timeout)
    result.update({"tool": "tshark", "action": "read", "pcap": str(path)})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def net_bettercap(
    *,
    action: str = "version",
    interface: str = "",
    eval_cmd: str = "",
    caplet: str = "",
    timeout: int = 60,
) -> dict[str, Any]:
    """bettercap: action='version' or 'run' (-eval CMD / -caplet FILE, bounded timeout)."""
    act = (action or "version").strip().lower()
    if act == "version":
        result = _run("bettercap", "exe", ["-version"], timeout=30)
        result.update({"tool": "bettercap", "action": "version"})
        result["text"] = (result.get("stdout") or result.get("stderr") or "").strip()
        return result
    if act != "run":
        raise PentoolError("bad_argument", "action must be 'version' or 'run'")
    if not eval_cmd and not caplet:
        raise PentoolError("missing_argument", "provide eval_cmd or caplet for action='run'")
    flags: list[str] = ["-no-colors"]
    if interface:
        if not re.match(r"^[A-Za-z0-9_.:\-]{1,64}$", interface):
            raise PentoolError("bad_argument", f"invalid interface: {interface!r}")
        flags += ["-iface", interface]
    if caplet:
        cp = require_file(caplet, "caplet")
        flags += ["-caplet", str(cp)]
    if eval_cmd:
        if "\x00" in eval_cmd:
            raise PentoolError("bad_argument", "invalid eval_cmd")
        flags += ["-eval", eval_cmd]
    result = _run("bettercap", "exe", flags, timeout=timeout)
    result.update({"tool": "bettercap", "action": "run"})
    return result


def net_mitmproxy(*, action: str = "version") -> dict[str, Any]:
    """mitmproxy tools info (action='version'); run mitmproxy interactively yourself."""
    act = (action or "version").strip().lower()
    if act != "version":
        raise PentoolError("bad_argument", "only action='version' is supported; launch mitmproxy/mitmweb manually")
    result = _run("mitmproxy", "dump", ["--version"], timeout=30)
    result.update({"tool": "mitmproxy", "action": "version"})
    result["text"] = (result.get("stdout") or result.get("stderr") or "").strip()
    return result


# ---------------------------------------------------------------------------
# 05 — mobile / runtime instrumentation
# ---------------------------------------------------------------------------


def mobile_adb(
    action: str = "devices",
    *,
    device: str = "",
    args: list[str] | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    """adb wrapper: action=version|devices|shell|logcat|install. Only your own devices."""
    act = (action or "devices").strip().lower()
    prefix: list[str] = []
    if device:
        dev = device.strip()
        if not re.match(r"^[A-Za-z0-9_.:\-]{1,128}$", dev):
            raise PentoolError("bad_argument", f"invalid device serial: {device!r}")
        prefix = ["-s", dev]
    if act == "version":
        flags = ["version"]
    elif act == "devices":
        flags = ["devices", "-l"]
    elif act == "logcat":
        flags = ["logcat", "-d", "-t", "100"]
    elif act == "install":
        if not args:
            raise PentoolError("missing_argument", "install requires args=[apk_path]")
        apk = require_file(args[0], "apk")
        flags = ["install", "-r", str(apk)]
    elif act == "shell":
        if not args:
            raise PentoolError("missing_argument", "shell requires args=[command, ...]")
        flags = ["shell", *[str(a) for a in args]]
    else:
        raise PentoolError("bad_argument", "action must be version|devices|shell|logcat|install")
    result = _run("platform_tools", "adb", [*prefix, *flags], timeout=timeout)
    result.update({"tool": "adb", "action": act})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def mobile_frida(
    action: str = "version",
    *,
    target: str = "",
    usb: bool = True,
    timeout: int = 60,
) -> dict[str, Any]:
    """Frida helper: action=version|devices|ps|ps_apps (attach/instrument via scripts)."""
    act = (action or "version").strip().lower()
    if act == "version":
        result = _run("frida", "cli", ["--version"], timeout=30)
    elif act == "devices":
        result = _run("frida", "ls_devices", ["-U"] if usb else [], timeout=timeout)
    elif act in ("ps", "ps_apps"):
        flags = ["-U"] if usb else []
        if act == "ps_apps":
            flags.append("-ai")
        if target:
            flags += ["-f", target] if act == "ps" else ["-n", target]
        result = _run("frida", "ps", flags, timeout=timeout)
    else:
        raise PentoolError("bad_argument", "action must be version|devices|ps|ps_apps")
    result.update({"tool": "frida", "action": act})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def mobile_objection(
    action: str = "version",
    *,
    target: str = "",
    timeout: int = 180,
) -> dict[str, Any]:
    """objection: action='version' or 'patchapk' (target = apk file)."""
    act = (action or "version").strip().lower()
    if act == "version":
        result = _run("objection", "cli", ["version"], timeout=60)
    elif act == "patchapk":
        apk = require_file(target, "target")
        result = _run("objection", "cli", ["patchapk", "-s", str(apk)], timeout=timeout, cwd=apk.parent)
    else:
        raise PentoolError("bad_argument", "action must be version|patchapk")
    result.update({"tool": "objection", "action": act})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


# ---------------------------------------------------------------------------
# 06 — forensics / blue team
# ---------------------------------------------------------------------------


def blue_yara(
    action: str = "version",
    *,
    rule: str = "",
    target: str = "",
    recursive: bool = True,
    timeout: int = 120,
) -> dict[str, Any]:
    """YARA: action='version' or 'scan' (rule file + target file/dir)."""
    act = (action or "version").strip().lower()
    if act == "version":
        result = _run("yara", "exe", ["-v"], timeout=30)
        result.update({"tool": "yara", "action": "version"})
        result["text"] = (result.get("stdout") or result.get("stderr") or "").strip()
        return result
    if act != "scan":
        raise PentoolError("bad_argument", "action must be version|scan")
    rp = require_file(rule, "rule")
    tp = Path(target).expanduser()
    if not tp.exists():
        raise PentoolError("file_not_found", f"target does not exist: {target}")
    flags = ["-s"]
    if tp.is_dir() and recursive:
        flags.append("-r")
    flags += [str(rp), str(tp)]
    result = _run("yara", "exe", flags, timeout=timeout, cwd=tp.parent if tp.is_file() else tp)
    result.update({"tool": "yara", "action": "scan", "rule": str(rp), "target": str(tp)})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def blue_volatility(
    action: str = "version",
    *,
    plugin: str = "",
    image: str = "",
    plugin_args: list[str] | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    """Volatility 3: action='version' or 'run' (plugin e.g. windows.pslist, image=mem dump)."""
    act = (action or "version").strip().lower()
    if act == "version":
        result = _run("volatility3", "exe", ["--version"], timeout=60)
        result.update({"tool": "volatility3", "action": "version"})
        text = (result.get("stdout") or result.get("stderr") or "").strip()
        result["text"] = text.splitlines()[0] if text else ""
        if text:
            result["ok"] = True
            result.pop("error", None)
            result.pop("error_code", None)
        return result
    if act != "run":
        raise PentoolError("bad_argument", "action must be version|run")
    if not plugin:
        raise PentoolError("missing_argument", "plugin is required (e.g. windows.pslist)")
    if not re.match(r"^[A-Za-z0-9_.]+$", plugin):
        raise PentoolError("bad_argument", f"invalid plugin name: {plugin!r}")
    img = require_file(image, "image")
    argv = ["-q", "-f", str(img), plugin, *_extra_args(plugin_args, "plugin_args")]
    result = _run("volatility3", "exe", argv, timeout=timeout)
    result.update({"tool": "volatility3", "action": "run", "plugin": plugin, "image": str(img)})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


_SCAPY_SNIPPET = r"""
import json, sys
try:
    from scapy.all import rdpcap
except Exception as e:
    print(json.dumps({"ok": False, "error": f"scapy import failed: {e}"})); sys.exit(0)
path, limit = sys.argv[1], int(sys.argv[2])
pkts = rdpcap(path)
out = []
for i, p in enumerate(pkts):
    if i >= limit:
        break
    out.append({"no": i + 1, "summary": p.summary(),
                "len": len(p),
                "src": getattr(p, "src", ""), "dst": getattr(p, "dst", "")})
print(json.dumps({"ok": True, "total_packets": len(pkts), "packets": out}, ensure_ascii=False))
"""


def blue_scapy(*, action: str = "pcap_summary", pcap: str = "", limit: int = 50) -> dict[str, Any]:
    """Packet-crafting/analysis via scapy venv: pcap_summary lists first N packets."""
    if (action or "").strip().lower() != "pcap_summary":
        raise PentoolError("bad_argument", "only action='pcap_summary' is supported")
    path = require_file(pcap, "pcap")
    lim = _check_int(limit, "limit", 1, 1000)
    py = require_entry("python_venv", "python")
    result = run_process([str(py), "-X", "utf8", "-c", _SCAPY_SNIPPET, str(path), str(lim)], timeout=120)
    result.update({"tool": "scapy", "action": "pcap_summary", "pcap": str(path)})
    if result.get("ok"):
        json_result(result)
        if "data" in result:
            result["text"] = json.dumps(result["data"], ensure_ascii=False)[:20_000]
    return result


# ---------------------------------------------------------------------------
# 07 — frameworks + references
# ---------------------------------------------------------------------------


def framework_msf(
    action: str = "version",
    *,
    resource: str = "",
    timeout: int = 300,
) -> dict[str, Any]:
    """Metasploit: action='version' or 'run' a resource (.rc) script. Authorized labs only."""
    act = (action or "version").strip().lower()
    ruby = require_entry("metasploit", "ruby")
    script = require_entry("metasploit", "script")
    root = script.parents[2] if len(script.parents) > 2 else script.parent
    if act == "version":
        result = run_process([str(ruby), str(script), "-v"], timeout=180, cwd=root)
        result.update({"tool": "metasploit", "action": "version"})
        text = (result.get("stdout") or result.get("stderr") or "").strip()
        lines = [ln for ln in text.splitlines() if "Framework Version" in ln]
        result["text"] = lines[-1] if lines else text
        if lines:
            result["ok"] = True
            result.pop("error", None)
            result.pop("error_code", None)
        return result
    if act != "run":
        raise PentoolError("bad_argument", "action must be version|run")
    rc = require_file(resource, "resource")
    argv = [str(ruby), str(script), "-q", "-r", str(rc)]
    result = run_process(argv, timeout=timeout, cwd=root)
    result.update({"tool": "metasploit", "action": "run", "resource": str(rc)})
    return result


def ref_wordlists(category: str = "", limit: int = 100) -> dict[str, Any]:
    """List curated SecLists wordlists bundled under 07_framework_refs/seclists."""
    spec = get_tool("seclists")
    lim = _check_int(limit, "limit", 1, 1000)
    items: list[dict[str, Any]] = []
    cat = (category or "").strip().lower()
    for key, rel in spec.entries.items():
        path = resolve_path(rel)
        if path is None or not path.is_file():
            continue
        rel_under = path.relative_to(pentools_root() / "07_framework_refs" / "seclists").as_posix()
        if cat and cat not in rel_under.lower() and cat != key.lower():
            continue
        items.append({"key": key, "name": rel_under, "bytes": path.stat().st_size, "path": str(path)})
        if len(items) >= lim:
            break
    return {"ok": bool(items), "count": len(items), "wordlists": items}


def ref_exploitdb(
    query: str = "",
    *,
    platform: str = "",
    type: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    """Search the local Exploit-DB CSV index (offline; no exploitation performed)."""
    csv_path = require_entry("exploitdb", "exploits_csv")
    lim = _check_int(limit, "limit", 1, 200)
    q = (query or "").strip().lower()
    plat = (platform or "").strip().lower()
    typ = (type or "").strip().lower()
    hits: list[dict[str, str]] = []
    with open(csv_path, "r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            desc = (row.get("description") or "").lower()
            row_plat = (row.get("platform") or "").lower()
            row_type = (row.get("type") or "").lower()
            if plat and plat not in row_plat:
                continue
            if typ and typ not in row_type:
                continue
            if q and q not in desc and q not in (row.get("file") or "").lower():
                continue
            hits.append({
                "id": row.get("id", ""), "date": row.get("date", ""),
                "description": row.get("description", ""),
                "platform": row.get("platform", ""), "type": row.get("type", ""),
                "file": row.get("file", ""), "author": row.get("author", ""),
            })
            if len(hits) >= lim:
                break
    return {"ok": True, "count": len(hits), "query": query, "hits": hits}


def ref_payloads(query: str = "", *, limit: int = 40) -> dict[str, Any]:
    """Search PayloadsAllTheThings markdown files by path/title keyword."""
    root = pentools_root() / "07_framework_refs" / "PayloadsAllTheThings"
    if not root.is_dir():
        raise FileNotFoundError(f"PayloadsAllTheThings not found at {root}")
    lim = _check_int(limit, "limit", 1, 500)
    q = (query or "").strip().lower()
    out: list[dict[str, Any]] = []
    for p in sorted(root.rglob("*.md")):
        rel = p.relative_to(root).as_posix()
        if q and q not in rel.lower():
            continue
        out.append({"path": rel, "bytes": p.stat().st_size})
        if len(out) >= lim:
            break
    return {"ok": True, "root": str(root), "count": len(out), "files": out}


__all__ = [
    "PentoolError",
    "recon_nmap", "recon_subfinder", "recon_dnsx", "recon_httpx", "recon_gau", "recon_amass",
    "web_sqlmap", "web_ffuf", "web_nuclei", "web_gobuster", "web_feroxbuster",
    "web_dirsearch", "web_katana", "web_zap",
    "pass_hashcat",
    "net_tshark", "net_bettercap", "net_mitmproxy",
    "mobile_adb", "mobile_frida", "mobile_objection",
    "blue_yara", "blue_volatility", "blue_scapy",
    "framework_msf",
    "ref_wordlists", "ref_exploitdb", "ref_payloads",
]
