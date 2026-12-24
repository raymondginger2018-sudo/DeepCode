"""Wrappers for managed-code / JVM / Android / Python RE tooling.

Covers dnSpyEx console, de4dot, jadx, CFR, Vineflower, apktool, dex2jar, the
retools Python venv (angr/pwntools/capstone/...) and a direct Capstone byte
disassembler.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from core.retools.catalog import find_java, get_tool, require_entry, resolve_path
from core.retools.runner import (
    RetoolError,
    ensure_dir,
    json_result,
    require_file,
    run_process,
)

_JAVA_HINT = "install a JDK or set JAVA_HOME / DEEPCODE_JAVA"


def _java() -> Path:
    java = find_java()
    if java is None:
        raise RetoolError("java_not_found", "java.exe was not found", hint=_JAVA_HINT)
    return java


def _summarize_dir(directory: Path, limit: int = 20) -> dict[str, Any]:
    files = [p for p in directory.rglob("*") if p.is_file()] if directory.exists() else []
    rels = sorted(p.relative_to(directory).as_posix() for p in files)
    return {"file_count": len(files), "files_sample": rels[:limit]}


# ---------------------------------------------------------------------------
# .NET
# ---------------------------------------------------------------------------


def dotnet(
    action: str,
    target: str = "",
    *,
    output_dir: str = "",
    output: str = "",
    type_name: str = "",
    timeout: int = 240,
) -> dict[str, Any]:
    """dnSpyEx console decompile/type + de4dot detect/clean."""
    if action == "decompile":
        path = require_file(target)
        console = require_entry("dnspy", "console")
        if output_dir:
            out = ensure_dir(output_dir)
        else:
            out = Path(tempfile.mkdtemp(prefix="deepcode-dnspy-"))
        result = run_process([str(console), "-o", str(out), str(path)], timeout=timeout,
                             cwd=path.parent)
        result.update({"tool": "dnspy-console", "action": action, "target": str(path),
                       "output_dir": str(out), **_summarize_dir(out)})
        return result
    if action == "type":
        path = require_file(target)
        if not type_name.strip():
            raise RetoolError("missing_argument", "type_name is required for action='type'")
        console = require_entry("dnspy", "console")
        argv = [str(console), "-t", type_name.strip(), str(path)]
        result = run_process(argv, timeout=timeout, cwd=path.parent)
        result.update({"tool": "dnspy-console", "action": action, "target": str(path),
                       "type_name": type_name.strip()})
        if result.get("ok"):
            result["text"] = result.get("stdout", "")
        return result
    if action in ("de4dot_detect", "de4dot_clean"):
        path = require_file(target)
        exe = require_entry("de4dot", "x64")
        if action == "de4dot_detect":
            argv = [str(exe), "-d", str(path)]
            result = run_process(argv, timeout=timeout, cwd=path.parent)
            result.update({"tool": "de4dot", "action": action, "target": str(path)})
        else:
            if output:
                out = Path(output).expanduser().resolve()
            else:
                out = path.with_name(path.stem + "-cleaned" + path.suffix)
            if out.exists():
                raise RetoolError("output_exists", f"refusing to overwrite {out}")
            ensure_dir(out.parent)
            argv = [str(exe), "-f", str(path), "-o", str(out)]
            result = run_process(argv, timeout=timeout, cwd=path.parent)
            result.update({"tool": "de4dot", "action": action, "target": str(path),
                           "output_path": str(out), "output_exists": out.is_file()})
        if result.get("ok"):
            result["text"] = result.get("stdout", "")
        return result
    raise RetoolError(
        "bad_action",
        "dotnet action must be one of: decompile, type, de4dot_detect, de4dot_clean",
    )


# ---------------------------------------------------------------------------
# Java decompilers
# ---------------------------------------------------------------------------


def java_decompile(
    tool: str,
    target: str,
    *,
    output_dir: str = "",
    timeout: int = 300,
    extra_args: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Decompile JAR/CLASS/APK/DEX with jadx, cfr or vineflower."""
    key = (tool or "jadx").strip().lower()
    path = require_file(target)
    java = _java()
    extra = [str(x) for x in (extra_args or ())]
    if key == "jadx":
        jar = require_entry("jadx", "jar")
        out = ensure_dir(output_dir) if output_dir else (
            path.with_name(path.name + ".jadx")).resolve()
        out.mkdir(parents=True, exist_ok=True)
        argv = [str(java), "-Xmx2g", "-Djdk.util.zip.disableZip64ExtraFieldValidation=true",
                "-cp", str(jar), "jadx.cli.JadxCLI", "-d", str(out), *extra, str(path)]
        result = run_process(argv, timeout=timeout, cwd=path.parent)
        result.update({"tool": "jadx", "target": str(path), "output_dir": str(out),
                       **_summarize_dir(out)})
        return result
    if key == "cfr":
        jar = require_entry("cfr", "jar")
        argv = [str(java), "-jar", str(jar), str(path)]
        out_dir = ""
        if output_dir:
            out_dir = str(ensure_dir(output_dir))
            argv += ["--outputdir", out_dir]
        argv += extra
        result = run_process(argv, timeout=timeout, cwd=path.parent)
        result.update({"tool": "cfr", "target": str(path)})
        if out_dir:
            result.update({"output_dir": out_dir,
                           **_summarize_dir(Path(out_dir))})
        elif result.get("ok"):
            result["text"] = result.get("stdout", "")
        return result
    if key in ("vineflower", "vf"):
        jar = require_entry("vineflower", "jar")
        out = ensure_dir(output_dir) if output_dir else (
            path.with_name(path.stem + ".vineflower")).resolve()
        out.mkdir(parents=True, exist_ok=True)
        argv = [str(java), "-jar", str(jar), *extra, str(path), str(out)]
        result = run_process(argv, timeout=timeout, cwd=path.parent)
        result.update({"tool": "vineflower", "target": str(path), "output_dir": str(out),
                       **_summarize_dir(out)})
        return result
    raise RetoolError("bad_argument", "tool must be one of: jadx, cfr, vineflower")


# ---------------------------------------------------------------------------
# Android
# ---------------------------------------------------------------------------


def android(
    action: str,
    target: str = "",
    *,
    output: str = "",
    timeout: int = 300,
    extra_args: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """apktool decode/build/version + dex2jar."""
    java = _java()
    extra = [str(x) for x in (extra_args or ())]
    if action == "apktool_version":
        jar = require_entry("apktool", "jar")
        result = run_process([str(java), "-jar", str(jar), "--version"], timeout=60)
        result.update({"tool": "apktool", "action": action})
        if result.get("ok"):
            result["text"] = result.get("stdout", "")
        return result
    if action in ("apktool_decode", "apktool_build"):
        jar = require_entry("apktool", "jar")
        path = require_file(target)
        if action == "apktool_decode":
            out = ensure_dir(output) if output else (
                path.with_name(path.stem + "_apktool")).resolve()
            out.mkdir(parents=True, exist_ok=True)
            argv = [str(java), "-Xmx1024M", "-Dfile.encoding=UTF-8", "-jar", str(jar),
                    "d", "-f", "-o", str(out), *extra, str(path)]
            result = run_process(argv, timeout=timeout, cwd=path.parent)
            result.update({"tool": "apktool", "action": action, "target": str(path),
                           "output_dir": str(out), **_summarize_dir(out)})
            return result
        if not output:
            raise RetoolError("missing_argument", "output (.apk) is required for apktool_build")
        out_apk = Path(output).expanduser().resolve()
        if out_apk.exists():
            raise RetoolError("output_exists", f"refusing to overwrite {out_apk}")
        ensure_dir(out_apk.parent)
        argv = [str(java), "-Xmx1024M", "-Dfile.encoding=UTF-8", "-jar", str(jar),
                "b", *extra, str(path), "-o", str(out_apk), "-f"]
        result = run_process(argv, timeout=timeout, cwd=path.parent)
        result.update({"tool": "apktool", "action": action, "target": str(path),
                       "output_path": str(out_apk), "output_exists": out_apk.is_file()})
        return result
    if action in ("dex2jar", "dex2smali"):
        path = require_file(target)
        lib = resolve_path(get_tool("dex2jar").entry("lib"))
        if lib is None or not lib.is_dir():
            raise RetoolError("missing_tool_entry", "dex2jar lib directory is missing")
        if action == "dex2jar":
            out = Path(output).expanduser().resolve() if output else path.with_suffix(".jar")
            if out.exists():
                raise RetoolError("output_exists", f"refusing to overwrite {out}")
            ensure_dir(out.parent)
            argv = [str(java), "-Xms512m", "-Xmx2048m", "-cp", str(lib / "*"),
                    "com.googlecode.dex2jar.tools.Dex2jarCmd", "-f", "-o", str(out),
                    *extra, str(path)]
            result = run_process(argv, timeout=timeout, cwd=path.parent)
            result.update({"tool": "dex2jar", "action": action, "target": str(path),
                           "output_path": str(out), "output_exists": out.is_file()})
            return result
        out_dir = ensure_dir(output) if output else path.with_name(path.stem + "_smali").resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        argv = [str(java), "-Xms512m", "-Xmx2048m", "-cp", str(lib / "*"),
                "com.googlecode.dex2jar.tools.Dex2smaliCmd", "-f", "-o", str(out_dir),
                *extra, str(path)]
        result = run_process(argv, timeout=timeout, cwd=path.parent)
        result.update({"tool": "dex2jar", "action": action, "target": str(path),
                       "output_dir": str(out_dir), **_summarize_dir(out_dir)})
        return result
    raise RetoolError(
        "bad_action",
        "android action must be one of: apktool_decode, apktool_build, apktool_version, dex2jar, dex2smali",
    )


# ---------------------------------------------------------------------------
# Python venv + Capstone
# ---------------------------------------------------------------------------


def python_run(
    *,
    code: str = "",
    script: str = "",
    args: list[str] | tuple[str, ...] | None = None,
    timeout: int = 180,
    cwd: str = "",
) -> dict[str, Any]:
    """Run a snippet or script with the retools Python venv."""
    if bool(code) == bool(script):
        raise RetoolError("bad_argument", "provide exactly one of code or script")
    py = require_entry("python_venv", "python")
    argv = [str(py), "-X", "utf8"]
    if code:
        argv += ["-c", code, *[str(a) for a in (args or ())]]
    else:
        path = require_file(script, "script")
        argv += [str(path), *[str(a) for a in (args or ())]]
        if not cwd:
            cwd = str(path.parent)
    result = run_process(argv, timeout=timeout, cwd=cwd or None,
                         env_extra={"PYTHONIOENCODING": "utf-8"})
    result.update({"tool": "retools-python"})
    return result


_CAPSTONE_ARCH = {
    "x86": "CS_ARCH_X86", "x64": "CS_ARCH_X86", "arm": "CS_ARCH_ARM",
    "arm64": "CS_ARCH_ARM64", "aarch64": "CS_ARCH_ARM64", "mips32": "CS_ARCH_MIPS",
    "mips64": "CS_ARCH_MIPS", "ppc32": "CS_ARCH_PPC", "ppc64": "CS_ARCH_PPC",
}

_CAPSTONE_SNIPPET = r"""
import json, sys, capstone
code_hex, arch_name, mode_name, addr_s, limit_s = sys.argv[1:6]
arch = getattr(capstone, arch_name)
mode = 0
for part in mode_name.split("|"):
    mode |= int(getattr(capstone, part.strip()))
md = capstone.Cs(arch, mode)
md.detail = False
data = bytes.fromhex(code_hex)
out = [{"address": hex(i.address), "size": i.size, "mnemonic": i.mnemonic,
        "op_str": i.op_str, "bytes": i.bytes.hex()}
       for i in md.disasm(data, int(addr_s, 0))][: int(limit_s)]
print(json.dumps(out))
"""


def capstone_disasm(
    hex_bytes: str,
    *,
    arch: str = "x64",
    mode: str = "",
    endian: str = "little",
    address: int | str = 0x1000,
    limit: int = 200,
    timeout: int = 30,
) -> dict[str, Any]:
    """Disassemble raw bytes with Capstone from the retools venv."""
    if isinstance(address, str):
        try:
            addr_value = int(address.strip(), 0)
        except ValueError as exc:
            raise RetoolError("bad_argument", f"address must be an integer, got {address!r}") from exc
    else:
        addr_value = int(address)
    raw = "".join(ch for ch in (hex_bytes or "") if not ch.isspace())
    raw = raw.replace("0x", "").replace(",", "")
    if not raw or len(raw) % 2 or any(c not in "0123456789abcdefABCDEF" for c in raw):
        raise RetoolError("bad_argument", "hex_bytes must be an even-length hex string")
    key = (arch or "x64").strip().lower()
    if key not in _CAPSTONE_ARCH:
        raise RetoolError("bad_arch", f"unsupported arch {arch!r}; expected one of: {', '.join(sorted(_CAPSTONE_ARCH))}")
    endian_const = "CS_MODE_BIG_ENDIAN" if endian.lower() == "big" else "CS_MODE_LITTLE_ENDIAN"
    m = (mode or "").strip().lower()
    if key in ("x86", "x64"):
        bits = m or ("64" if key == "x64" else "32")
        if bits not in ("16", "32", "64"):
            raise RetoolError("bad_mode", "x86 mode must be 16, 32 or 64")
        mode_const = f"CS_MODE_{bits}"
    elif key == "arm":
        mode_const = "CS_MODE_THUMB" if m == "thumb" else "CS_MODE_ARM"
        if endian.lower() == "big":
            mode_const = f"{mode_const}|CS_MODE_BIG_ENDIAN"
    elif key in ("arm64", "aarch64"):
        mode_const = "CS_MODE_BIG_ENDIAN" if endian.lower() == "big" else "CS_MODE_LITTLE_ENDIAN"
    elif key in ("mips32", "mips64"):
        width = "CS_MODE_MIPS32" if key == "mips32" else "CS_MODE_MIPS64"
        mode_const = f"{width}|{endian_const}"
    else:  # ppc
        width = "CS_MODE_32" if key == "ppc32" else "CS_MODE_64"
        mode_const = f"{width}|{'CS_MODE_BIG_ENDIAN' if endian.lower() == 'big' else 'CS_MODE_LITTLE_ENDIAN'}"
    # mode_const may be an OR expression; evaluate safely from allowlisted tokens.
    if "|" in mode_const:
        expr_check = [part for part in mode_const.split("|") if part]
        if not all(part.startswith("CS_MODE_") for part in expr_check):
            raise RetoolError("bad_mode", f"invalid mode composition: {mode_const}")
    else:
        if not mode_const.startswith("CS_MODE_"):
            raise RetoolError("bad_mode", f"invalid mode: {mode_const}")
    py = require_entry("python_venv", "python")
    arguments = [raw, _CAPSTONE_ARCH[key], mode_const,
                 str(addr_value), str(max(1, min(int(limit), 2000)))]
    argv = [str(py), "-X", "utf8", "-c", _CAPSTONE_SNIPPET, *arguments]
    result = run_process(argv, timeout=timeout, env_extra={"PYTHONIOENCODING": "utf-8"})
    result.update({"tool": "capstone", "arch": key, "mode": mode_const, "address": hex(addr_value)})
    if result.get("ok"):
        json_result(result)
        if isinstance(result.get("data"), list):
            result["count"] = len(result["data"])
    return result


__all__ = [
    "android",
    "capstone_disasm",
    "dotnet",
    "java_decompile",
    "python_run",
]
