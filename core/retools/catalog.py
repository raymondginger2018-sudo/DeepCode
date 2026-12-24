"""Catalog of the Windows RE toolchain installed under F:\\STUDY\\retools.

Single source of truth used by the MCP server, the extension-api bridge and
the health check. Every entry points at paths relative to the toolchain root
(overridable with ``DEEPCODE_RETOOLS_ROOT``); GUI-only tools are catalogued and
can be launched on request, while CLI/headless entry points are what the
agent-facing tools drive.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_RETOOLS_ROOT = Path(r"F:\STUDY\retools")
ROOT_ENV = "DEEPCODE_RETOOLS_ROOT"
JAVA_ENV = "DEEPCODE_JAVA"

# Known absolute Java fallbacks (JAVA_HOME / PATH are tried first).
_JAVA_FALLBACKS = (
    Path(r"C:\Program Files\Microsoft\jdk-21.0.12.101-hotspot\bin\java.exe"),
    Path(r"C:\Program Files\Java\jdk-21\bin\java.exe"),
)


@dataclass(frozen=True, slots=True)
class ToolSpec:
    id: str
    name: str
    category: str
    kind: str  # cli | gui | jar | python | mixed
    version: str
    entries: dict[str, str]
    integrated_as: tuple[str, ...] = ()
    notes: str = ""
    needs_java: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def entry(self, key: str) -> str:
        return self.entries.get(key, "")


def retools_root() -> Path:
    """Return the active toolchain root (env override or F:\\STUDY\\retools)."""
    raw = os.environ.get(ROOT_ENV, "").strip()
    return Path(raw) if raw else DEFAULT_RETOOLS_ROOT


def resolve_path(root_rel: str) -> Path | None:
    if not root_rel:
        return None
    p = Path(root_rel)
    if p.is_absolute():
        return p if p.exists() else None
    full = retools_root() / root_rel
    return full if full.exists() else None


def find_java() -> Path | None:
    raw = os.environ.get(JAVA_ENV, "").strip()
    candidates: list[Path] = []
    if raw:
        candidates.append(Path(raw))
    java_home = os.environ.get("JAVA_HOME", "").strip()
    if java_home:
        candidates.append(Path(java_home) / "bin" / "java.exe")
    which = shutil.which("java")
    if which:
        candidates.append(Path(which))
    candidates.extend(_JAVA_FALLBACKS)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


# Order follows the categories on disk under F:\STUDY\retools.
TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "radare2", "radare2", "01_disasm_decomp", "cli", "6.2.6",
        {"radare2": "01_disasm_decomp/radare2/bin/radare2.exe",
         "rabin2": "01_disasm_decomp/radare2/bin/rabin2.exe",
         "radiff2": "01_disasm_decomp/radare2/bin/radiff2.exe",
         "rahash2": "01_disasm_decomp/radare2/bin/rahash2.exe",
         "ragg2": "01_disasm_decomp/radare2/bin/ragg2.exe",
         "r2": "01_disasm_decomp/radare2/bin/r2.bat"},
        ("re_disasm",), "CLI disassembler + r2 pseudo-decompiler (pdc)"),
    ToolSpec(
        "rizin", "Rizin", "01_disasm_decomp", "cli", "0.9.1",
        {"rizin": "01_disasm_decomp/rizin/bin/rizin.exe",
         "rz-bin": "01_disasm_decomp/rizin/bin/rz-bin.exe",
         "rz-diff": "01_disasm_decomp/rizin/bin/rz-diff.exe",
         "rz-asm": "01_disasm_decomp/rizin/bin/rz-asm.exe",
         "rz-hash": "01_disasm_decomp/rizin/bin/rz-hash.exe"},
        ("re_disasm",), "radare2 fork; JSON analysis/disassembly (no pdg plugin)"),
    ToolSpec(
        "cutter", "Cutter", "01_disasm_decomp", "gui", "2.5.0",
        {"cutter": "01_disasm_decomp/cutter/cutter.exe",
         "rizin": "01_disasm_decomp/cutter/rizin.exe"},
        ("retools_launch",), "Qt GUI on Rizin; bundled rizin.exe can be used headlessly"),
    ToolSpec(
        "retdec", "RetDec", "01_disasm_decomp", "cli", "5.0",
        {"decompiler": "01_disasm_decomp/retdec/bin/retdec-decompiler.exe",
         "fileinfo": "01_disasm_decomp/retdec/bin/retdec-fileinfo.exe",
         "unpacker": "01_disasm_decomp/retdec/bin/retdec-unpacker.exe",
         "demangler": "01_disasm_decomp/retdec/bin/retdec-demangler.exe"},
        ("re_retdec",), "RetDec decompiler to C; needs OpenSSL 1.1 DLLs (bundled in bin/)"),
    ToolSpec(
        "x64dbg", "x64dbg", "02_debug_dynamic", "mixed", "snapshot 2026-05-27",
        {"x64dbg": "02_debug_dynamic/x64dbg/release/x64/x64dbg.exe",
         "x32dbg": "02_debug_dynamic/x64dbg/release/x32/x32dbg.exe",
         "headless": "02_debug_dynamic/x64dbg/release/x64/headless.exe",
         "launcher": "02_debug_dynamic/x64dbg/release/x96dbg.exe"},
        ("retools_launch", "retools_catalog"),
        "GUI debugger; headless.exe is an experimental scripted debugger (stdin commands)"),
    ToolSpec(
        "systeminformer", "System Informer", "02_debug_dynamic", "gui", "4.0.26241.138",
        {"systeminformer": "02_debug_dynamic/systeminformer/amd64/SystemInformer.exe",
         "peview": "02_debug_dynamic/systeminformer/amd64/peview.exe"},
        ("retools_launch",), "Process/handle/memory viewer (formerly Process Hacker)"),
    ToolSpec(
        "sysinternals", "Sysinternals core set", "02_debug_dynamic", "cli", "latest",
        {"procmon": "02_debug_dynamic/sysinternals/Procmon64.exe",
         "procexp": "02_debug_dynamic/sysinternals/procexp64.exe",
         "autoruns": "02_debug_dynamic/sysinternals/Autoruns64.exe",
         "autorunsc": "02_debug_dynamic/sysinternals/autorunsc64.exe",
         "strings": "02_debug_dynamic/sysinternals/strings64.exe",
         "handle": "02_debug_dynamic/sysinternals/handle64.exe",
         "tcpview": "02_debug_dynamic/sysinternals/tcpview64.exe",
         "tcpvcon": "02_debug_dynamic/sysinternals/tcpvcon64.exe",
         "procmonc": "02_debug_dynamic/sysinternals/procmonc64.exe"},
        ("re_sysinternals", "retools_launch"),
        "Procmon/Process Explorer/Autoruns/Strings/Handle/TCPView (CLI: strings/handle/autorunsc/tcpvcon)"),
    ToolSpec(
        "die", "Detect It Easy", "03_pe_binary", "mixed", "4.0.0",
        {"gui": "03_pe_binary/die/die.exe", "diec": "03_pe_binary/die/diec.exe",
         "diel": "03_pe_binary/die/diel.exe"},
        ("re_die", "retools_launch"), "Packer/compiler/protector detection (CLI: diec)"),
    ToolSpec(
        "pe-bear", "PE-bear", "03_pe_binary", "gui", "0.7.2",
        {"gui": "03_pe_binary/pe-bear/PE-bear.exe"},
        ("retools_launch", "retools_catalog"), "PE header/section/import editor GUI"),
    ToolSpec(
        "dependencies", "Dependencies", "03_pe_binary", "mixed", "1.11.1",
        {"gui": "03_pe_binary/dependencies/DependenciesGui.exe",
         "cli": "03_pe_binary/dependencies/Dependencies.exe"},
        ("re_pe_deps", "retools_launch"), "DLL dependency walker; CLI supports -json"),
    ToolSpec(
        "pe-sieve", "PE-sieve", "03_pe_binary", "cli", "0.4.1.1",
        {"exe": "03_pe_binary/pe-sieve/pe-sieve.exe"},
        ("re_process_scan",), "Scans a live process for injected/hooked modules"),
    ToolSpec(
        "hollows_hunter", "HollowsHunter", "03_pe_binary", "cli", "0.4.1.1",
        {"exe": "03_pe_binary/hollows_hunter/hollows_hunter.exe"},
        ("re_process_scan",), "Batch process memory scan for malicious modifications"),
    ToolSpec(
        "upx", "UPX", "03_pe_binary", "cli", "5.3.1",
        {"exe": "03_pe_binary/upx/upx.exe"},
        ("re_upx",), "Pack/unpack/test/list UPX executables"),
    ToolSpec(
        "imhex", "ImHex", "03_pe_binary", "mixed", "1.38.1",
        {"cli": "03_pe_binary/imhex/imhex.exe",
         "gui": "03_pe_binary/imhex/imhex-gui.exe",
         "bat": "03_pe_binary/imhex/cli/imhex.bat"},
        ("re_imhex", "retools_launch"), "Hex editor GUI + CLI (--hash/--magic/--hexdump/--calc/--demangle)"),
    ToolSpec(
        "floss", "FLOSS", "03_pe_binary", "cli", "3.2.0",
        {"exe": "03_pe_binary/floss/floss.exe"},
        ("re_floss",), "Extracts static/stack/tight/decoded strings"),
    ToolSpec(
        "capa", "capa", "03_pe_binary", "cli", "10.0.0",
        {"exe": "03_pe_binary/capa/capa.exe"},
        ("re_capa",), "Rule-based capability identification (-j JSON)"),
    ToolSpec(
        "innoextract", "innoextract", "03_pe_binary", "cli", "1.9",
        {"exe": "03_pe_binary/innoextract/innoextract.exe"},
        ("retools_catalog",), "Unpacks Inno Setup installers without running them (added for RetDec deps)"),
    ToolSpec(
        "dnspy", "dnSpyEx", "04_dotnet", "mixed", "6.6.0",
        {"gui": "04_dotnet/dnspy/dnSpy.exe",
         "console": "04_dotnet/dnspy/dnSpy.Console.exe"},
        ("re_dotnet", "retools_launch"), "Avalonia .NET decompiler/debugger; Console CLI decompiles to project or type"),
    ToolSpec(
        "ilspy", "ILSpy", "04_dotnet", "gui", "11.3",
        {"gui": "04_dotnet/ilspy/ILSpy.exe"},
        ("retools_launch", "retools_catalog"), "Avalonia .NET decompiler GUI (no ILSpyCmd in this zip)"),
    ToolSpec(
        "de4dot", "de4dot-cex", "04_dotnet", "cli", "4.0.0",
        {"x64": "04_dotnet/de4dot/de4dot-x64.exe", "x86": "04_dotnet/de4dot/de4dot.exe"},
        ("re_dotnet",), ".NET deobfuscator (-d detect, -o output)"),
    ToolSpec(
        "jadx", "jadx", "05_java_android", "java", "1.5.7",
        {"jar": "05_java_android/jadx/lib/jadx-1.5.7-all.jar",
         "bat": "05_java_android/jadx/bin/jadx.bat",
         "gui_bat": "05_java_android/jadx/bin/jadx-gui.bat"},
        ("re_java",), "DEX/APK/JAR -> Java; main class jadx.cli.JadxCLI", True),
    ToolSpec(
        "apktool", "apktool", "05_java_android", "java", "3.0.3",
        {"jar": "05_java_android/apktool/apktool.jar", "bat": "05_java_android/apktool/apktool.bat"},
        ("re_android",), "APK decode/build; called through java -jar (bat pauses on /c)", True),
    ToolSpec(
        "dex2jar", "dex2jar", "05_java_android", "java", "2.4",
        {"lib": "05_java_android/dex2jar/lib", "bat": "05_java_android/dex2jar/d2j-dex2jar.bat"},
        ("re_android",), "DEX -> JAR; runs with lib/* jars on classpath", True,
        {"main_class": "com.googlecode.dex2jar.tools.Dex2jarCmd",
         "smali_class": "com.googlecode.dex2jar.tools.Dex2smaliCmd"}),
    ToolSpec(
        "vineflower", "Vineflower", "05_java_android", "java", "1.12.0",
        {"jar": "05_java_android/vineflower/vineflower-1.12.0.jar"},
        ("re_java",), "Modern Java decompiler; usage: jar <source> <destdir>", True),
    ToolSpec(
        "cfr", "CFR", "05_java_android", "java", "0.152",
        {"jar": "05_java_android/cfr/cfr-0.152.jar"},
        ("re_java",), "Java decompiler; --outputdir or stdout", True),
    ToolSpec(
        "jd-gui", "JD-GUI", "05_java_android", "gui", "1.6.6",
        {"gui": "05_java_android/jd-gui/jd-gui.exe"},
        ("retools_launch", "retools_catalog"), "Java bytecode GUI viewer"),
    ToolSpec(
        "python_venv", "RE Python venv", "06_python_toolchain", "python", "3.14 / 21 libs",
        {"python": "06_python_toolchain/venv/Scripts/python.exe"},
        ("re_python", "re_capstone"),
        "capstone/keystone/unicorn/pefile/lief/elftools/angr/z3/pwntools/ROPGadget/frida/miasm/yara/oletools/androguard/r2pipe/dnfile/pyinstxtractor-ng"),
)

TOOL_BY_ID: dict[str, ToolSpec] = {t.id: t for t in TOOLS}


def get_tool(tool_id: str) -> ToolSpec:
    if tool_id not in TOOL_BY_ID:
        raise KeyError(
            f"unknown retools tool {tool_id!r}; known: {', '.join(sorted(TOOL_BY_ID))}"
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
            f"retools entry missing: {tool_id}.{key} -> {retools_root() / rel if rel else '<unset>'}"
        )
    return path


def tool_health(spec: ToolSpec) -> dict[str, Any]:
    entries: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for key, rel in spec.entries.items():
        path = resolve_path(rel)
        ok = bool(path and path.exists())
        entries[key] = {"path": str(retools_root() / rel), "ok": ok}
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
        "ok": not missing,
        "missing": missing,
        "entries": entries,
    }


def health(*, category: str = "") -> dict[str, Any]:
    specs = [t for t in TOOLS if not category or t.category == category]
    reports = [tool_health(t) for t in specs]
    java = find_java()
    return {
        "root": str(retools_root()),
        "root_exists": retools_root().is_dir(),
        "java": str(java) if java else "",
        "python_venv": str(tool_entry("python_venv", "python") or ""),
        "tools_total": len(reports),
        "tools_ok": sum(1 for r in reports if r["ok"]),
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
            "needs_java": spec.needs_java, "available": tool_health(spec)["ok"],
        }
        if include_entries:
            item["entries"] = {
                k: {"path": str(retools_root() / v), "exists": bool(resolve_path(v))}
                for k, v in spec.entries.items()
            }
        items.append(item)
    return {
        "root": str(retools_root()),
        "java": str(find_java() or ""),
        "count": len(items),
        "tools": items,
    }


__all__ = [
    "DEFAULT_RETOOLS_ROOT",
    "TOOLS",
    "TOOL_BY_ID",
    "ToolSpec",
    "catalog",
    "find_java",
    "get_tool",
    "health",
    "require_entry",
    "resolve_path",
    "retools_root",
    "tool_entry",
    "tool_health",
]
