#!/usr/bin/env python3
"""retools MCP server — exposes the F:\\STUDY\\retools RE toolchain to DEEPCODE.

Tools (server name ``retools``; host names them mcp__retools__* / mcp_retools_*):
  retools_catalog / retools_health / retools_launch
  re_disasm (radare2/rizin) / re_retdec / re_die / re_capa / re_floss / re_upx
  re_pe_deps (Dependencies) / re_sysinternals / re_imhex / re_process_scan
  re_dotnet (dnSpyEx console, de4dot) / re_java (jadx/CFR/Vineflower)
  re_android (apktool/dex2jar) / re_python (angr/pwntools/capstone venv)
  re_capstone (raw byte disassembly)

All tools return JSON text. Subprocesses are argv-list, shell=False, bounded
timeout, output capped; see core/retools/runner.py. Run with:
    python -m deepcode_security.mcp_servers.retools_mcp_server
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

from core.retools import binaries, catalog, launch as launch_mod, managed  # noqa: E402
from core.retools.runner import RetoolError, cap_text  # noqa: E402

mcp = FastMCP("retools")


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


def _opt_int(value: Any, field: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip(), 0)
    except ValueError as exc:
        raise RetoolError(
            "bad_argument", f"{field} must be an integer, got {value!r}"
        ) from exc


# ---------------------------------------------------------------------------
# Catalog / health / GUI launch
# ---------------------------------------------------------------------------


@mcp.tool()
def retools_catalog(category: str = "", health_check: bool = False) -> str:
    """List the integrated reverse-engineering toolchain (radare2, Rizin, Cutter,
    RetDec, x64dbg, System Informer, Sysinternals, DIE, PE-bear, Dependencies,
    PE-sieve, HollowsHunter, UPX, ImHex, FLOSS, capa, innoextract, dnSpyEx, ILSpy,
    de4dot, jadx, apktool, dex2jar, JD-GUI, Vineflower, CFR, RE Python venv).
    category filters e.g. '01_disasm_decomp','02_debug_dynamic','03_pe_binary',
    '04_dotnet','05_java_android','06_python_toolchain'. Set health_check=True to
    include per-entry existence flags."""
    if health_check:
        report = catalog.health(category=category)
        return _emit({"ok": report["tools_ok"] == report["tools_total"], **report})
    return _emit(
        {"ok": catalog.retools_root().is_dir(), **catalog.catalog(category=category)}
    )


@mcp.tool()
def retools_health(category: str = "") -> str:
    """Check every retools binary/JAR on disk exists; reports root path, detected
    java.exe, venv python, tools_ok/tools_total and missing entries."""
    report = catalog.health(category=category)
    return _emit({"ok": report["tools_ok"] == report["tools_total"], **report})


@mcp.tool()
def retools_launch(tool: str, target: str = "", args: list[str] | None = None) -> str:
    """Launch a GUI RE tool detached on a target file (returns PID, does not wait).
    tool: cutter | x64dbg | x32dbg | systeminformer | peview | pe-bear | die |
    dependencies | imhex | jd-gui | ilspy | dnspy | procmon | procexp | autoruns | tcpview."""
    return _safe(launch_mod.launch, tool, target, args=args)


# ---------------------------------------------------------------------------
# Native binary tooling
# ---------------------------------------------------------------------------


@mcp.tool()
def re_disasm(
    target: str,
    backend: str = "radare2",
    action: str = "info",
    address: str = "",
    instructions: int = 20,
    timeout: int = 120,
) -> str:
    """Analyze/disassemble a binary with radare2 or Rizin (backend='radare2'|'rizin'|'cutter').
    action: info (JSON header) | sections | imports | exports | strings | functions
    | disasm (at address or entry0, N instructions) | decompile (radare2 pseudo-C pdc;
    use re_retdec for real C). JSON for analysis actions; text for disasm/decompile."""
    return _safe(
        binaries.disasm,
        target,
        backend=backend,
        action=action,
        address=address,
        instructions=instructions,
        timeout=timeout,
    )


@mcp.tool()
def re_retdec(
    target: str,
    action: str = "decompile",
    output: str = "",
    timeout: int = 240,
    decompile_timeout: int = 120,
) -> str:
    """RetDec: action='decompile' decompiles a PE/ELF/Mach-O to C (writes output .c
    or a temp file and returns path + 20k preview; decompile_timeout bounds RetDec's
    internal pass), action='fileinfo' returns JSON compiler/packer/entropy metadata."""
    return _safe(
        binaries.retdec,
        target,
        action=action,
        output=output,
        timeout=timeout,
        decompile_timeout=decompile_timeout,
    )


@mcp.tool()
def re_die(
    target: str,
    deep: bool = False,
    heuristic: bool = False,
    entropy: bool = False,
    info: bool = False,
    verbose: bool = False,
    timeout: int = 90,
) -> str:
    """Detect packer/compiler/protector with Detect It Easy CLI (diec).
    entropy/info/verbose add detail; deep + heuristic enable deeper signature scans."""
    return _safe(
        binaries.die_scan,
        target,
        deep=deep,
        heuristic=heuristic,
        entropy=entropy,
        info=info,
        verbose=verbose,
        timeout=timeout,
    )


@mcp.tool()
def re_capa(target: str, verbose: bool = False, timeout: int = 240) -> str:
    """Identify attacker capabilities/behaviors with Mandiant capa; returns parsed
    JSON rules/matches (takes seconds to a minute per binary)."""
    return _safe(
        binaries.capa_scan, target, json=True, verbose=verbose, timeout=timeout
    )


@mcp.tool()
def re_floss(
    target: str,
    min_length: int = 0,
    only: list[str] | None = None,
    timeout: int = 240,
) -> str:
    """Extract static/stack/tight/decoded strings with FLOSS (JSON).
    only optionally restricts to ['static','stack','tight','decoded']; min_length>=4."""
    return _safe(
        binaries.floss_scan,
        target,
        json=True,
        only=only or None,
        min_length=min_length if min_length and min_length >= 4 else None,
        timeout=timeout,
    )


@mcp.tool()
def re_upx(
    action: str,
    target: str = "",
    output: str = "",
    level: int = 9,
    timeout: int = 120,
) -> str:
    """UPX: action='version' | 'list' | 'test' | 'fileinfo' | 'decompress' | 'compress'.
    decompress/compress require explicit output path (never overwrites; original
    file is left untouched)."""
    return _safe(
        binaries.upx_op, action, target, output=output, level=level, timeout=timeout
    )


@mcp.tool()
def re_pe_deps(
    target: str,
    action: str = "imports",
    json_output: bool = True,
    timeout: int = 120,
) -> str:
    """Dump PE dependencies with Dependencies.exe CLI. action: imports | exports |
    modules | chain (full dependency chain) | manifest | sxsentries."""
    return _safe(
        binaries.dependencies, target, action=action, json=json_output, timeout=timeout
    )


@mcp.tool()
def re_sysinternals(
    action: str,
    target: str = "",
    pid: str = "",
    query: str = "",
    min_length: int = 8,
    hide_microsoft: bool = True,
    timeout: int = 90,
) -> str:
    """Sysinternals CLI actions: 'strings' (file strings, min_length>=4) | 'handle'
    (handles for pid or object-name query) | 'autoruns' (CSV autostarts, optionally
    hide Microsoft entries) | 'tcpview' (tcpvcon connection list)."""
    return _safe(
        binaries.sysinternals,
        action,
        target=target,
        pid=_opt_int(pid, "pid"),
        query=query,
        min_length=min_length,
        hide_microsoft=hide_microsoft,
        timeout=timeout,
    )


@mcp.tool()
def re_imhex(
    action: str,
    target: str = "",
    operation: str = "desc",
    algorithm: str = "sha256",
    value: str = "",
    timeout: int = 60,
) -> str:
    """ImHex CLI: version | hash (algorithm md5/sha1/sha256/sha384/sha512 on target)
    | magic (operation desc|mime on target) | hexdump (target) | demangle (value)
    | calc (expression in value)."""
    return _safe(
        binaries.imhex,
        action,
        target,
        operation=operation,
        algorithm=algorithm,
        value=value,
        timeout=timeout,
    )


@mcp.tool()
def re_process_scan(
    tool: str = "pe-sieve",
    pid: str = "",
    name: str = "",
    timeout: int = 120,
) -> str:
    """Scan a live process for injected/hooked code with tool='pe-sieve' (needs pid)
    or 'hollows_hunter' (pid or process name). Local process memory scan."""
    return _safe(
        binaries.process_scan,
        tool,
        pid=_opt_int(pid, "pid"),
        name=name,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# .NET / Java / Android / Python
# ---------------------------------------------------------------------------


@mcp.tool()
def re_dotnet(
    action: str,
    target: str = "",
    output_dir: str = "",
    output: str = "",
    type_name: str = "",
    timeout: int = 240,
) -> str:
    """Decompile .NET assemblies. action: decompile (dnSpyEx console -> output_dir or
    temp dir, returns file list) | type (dnSpyEx -t type_name to stdout) |
    de4dot_detect (obfuscator detection) | de4dot_clean (deobfuscate to output or
    <name>-cleaned<ext>)."""
    return _safe(
        managed.dotnet,
        action,
        target,
        output_dir=output_dir,
        output=output,
        type_name=type_name,
        timeout=timeout,
    )


@mcp.tool()
def re_java(
    tool: str = "jadx",
    target: str = "",
    output_dir: str = "",
    timeout: int = 300,
) -> str:
    """Decompile a JAR/CLASS/APK/DEX with tool='jadx' (best for APK/DEX; output_dir
    default <name>.jadx), 'cfr' (Java CLASS/JAR; stdout if no output_dir), or
    'vineflower' (Java; output_dir default <stem>.vineflower)."""
    return _safe(
        managed.java_decompile, tool, target, output_dir=output_dir, timeout=timeout
    )


@mcp.tool()
def re_android(
    action: str, target: str = "", output: str = "", timeout: int = 300
) -> str:
    """Android tooling: action='apktool_decode' (APK -> smali/resources dir, output
    optional), 'apktool_build' (dir -> APK; output required), 'apktool_version',
    'dex2jar' (DEX/APK -> JAR; output optional), 'dex2smali' (-> smali dir)."""
    return _safe(managed.android, action, target, output=output, timeout=timeout)


@mcp.tool()
def re_python(
    code: str = "",
    script: str = "",
    args: list[str] | None = None,
    timeout: int = 180,
    cwd: str = "",
) -> str:
    """Run Python with the retools venv (angr/z3/pwntools/capstone/unicorn/keystone/
    pefile/lief/miasm/yara/oletools/androguard/frida/r2pipe/dnfile/pyinstxtractor-ng).
    Provide exactly one of code or script; stdout/stderr are returned (capped)."""
    return _safe(
        managed.python_run,
        code=code,
        script=script,
        args=args,
        timeout=timeout,
        cwd=cwd,
    )


@mcp.tool()
def re_capstone(
    hex_bytes: str,
    arch: str = "x64",
    mode: str = "",
    endian: str = "little",
    address: str = "0x1000",
    limit: int = 200,
) -> str:
    """Quickly disassemble raw bytes with Capstone (no file needed). arch: x86 | x64 |
    arm | arm64 | mips32 | mips64 | ppc32 | ppc64; mode: '' or 16/32/64 (x86) or
    'thumb' (arm); endian little|big; address hex or int; limit max instructions."""
    return _safe(
        managed.capstone_disasm,
        hex_bytes,
        arch=arch,
        mode=mode,
        endian=endian,
        address=int(_opt_int(address, "address") or 0x1000),
        limit=limit,
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
