"""Wrappers around native binary-analysis CLIs (radare2/rizin/RetDec/...).

Every function returns a JSON-serialisable dict with ``ok`` plus tool output
(or a structured error via :class:`RetoolError` for invalid arguments).
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any

from core.retools.catalog import require_entry
from core.retools.runner import (
    RetoolError,
    ensure_dir,
    json_result,
    require_file,
    run_process,
)

_DISASM_BACKENDS = {
    "radare2": ("radare2", "radare2"),
    "r2": ("radare2", "radare2"),
    "rizin": ("rizin", "rizin"),
    "rz": ("rizin", "rizin"),
    "cutter": ("cutter", "rizin"),
}

_R2_JSON_ACTIONS = {
    "info": "iIj",
    "sections": "iSj",
    "imports": "iij",
    "exports": "iEj",
    "strings": "izj",
    "functions": "aaa;aflj",
}
_R2_ACTIONS = set(_R2_JSON_ACTIONS) | {"disasm", "decompile"}


def _clean_extra(extra: list[str] | tuple[str, ...] | None) -> list[str]:
    if not extra:
        return []
    return [str(x) for x in extra]


# Strict r2/rizin seek location: hex/dec address, symbol, or flag name only.
# No spaces, ';', '!', backticks, quotes, newlines or '@' modifiers.
_R2_LOC_RE = re.compile(r"^[A-Za-z0-9_.:+-]+$")
# r2/rizin startup flags that must not be passed through extra_args when a
# ``-c`` script is already in use (they could inject commands or write files).
_R2_SAFE_FLAG = set("enA02qbsmzETPLvh")


def _validate_r2_loc(loc: str) -> str:
    loc = (loc or "").strip()
    if not loc:
        return "entry0"
    if (
        not _R2_LOC_RE.match(loc)
        or loc.startswith("-")
        or ".." in loc
    ):
        raise RetoolError(
            "bad_address",
            f"invalid radare2/rizin location {loc!r}",
            hint="use a plain address (0x140001000) or symbol (entry0, sym.main); "
                 "command separators such as ';', '!', '`' or whitespace are rejected",
        )
    return loc


def _clean_r2_extra(extra: list[str] | tuple[str, ...] | None) -> list[str]:
    """Only allow benign r2/rizin flags (e.g. -e k=v, -n, -A) in extra_args."""
    cleaned = _clean_extra(extra)
    out: list[str] = []
    i = 0
    while i < len(cleaned):
        tok = cleaned[i]
        if tok.startswith("-"):
            if tok == "-e":
                if (
                    i + 1 >= len(cleaned)
                    or cleaned[i + 1].startswith("-")
                    or "=" not in cleaned[i + 1]
                ):
                    raise RetoolError("bad_argument", "-e requires key=value")
                out.extend([tok, cleaned[i + 1]])
                i += 2
                continue
            if not (len(tok) == 2 and tok[1] in _R2_SAFE_FLAG and tok[1] != "e"):
                raise RetoolError(
                    "bad_argument",
                    f"disallowed radare2/rizin flag in extra_args: {tok!r}",
                    hint="extra_args only accepts benign flags such as -e k=v, -n, -A",
                )
        out.append(tok)
        i += 1
    return out


def disasm(
    target: str,
    *,
    backend: str = "radare2",
    action: str = "info",
    address: str = "",
    instructions: int = 20,
    timeout: int = 120,
    extra_args: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Analyze a binary with radare2 or Rizin.

    Actions: info | sections | imports | exports | strings | functions |
    disasm | decompile (radare2 pseudo-C ``pdc`` only; use re_retdec for C).
    """
    key = (backend or "radare2").strip().lower()
    if key not in _DISASM_BACKENDS:
        raise RetoolError(
            "bad_backend",
            f"unknown backend {backend!r}; expected one of: radare2, rizin, cutter",
        )
    if action not in _R2_ACTIONS:
        raise RetoolError(
            "bad_action",
            f"unknown action {action!r}; expected one of: {', '.join(sorted(_R2_ACTIONS))}",
        )
    tool_id, entry_key = _DISASM_BACKENDS[key]
    if action == "decompile" and tool_id != "radare2":
        raise RetoolError(
            "unsupported",
            f"{tool_id} has no built-in decompiler plugin in this install",
            hint="use backend='radare2' (pdc) or the re_retdec tool for C output",
        )
    path = require_file(target)
    exe = require_entry(tool_id, entry_key)
    loc = _validate_r2_loc(address)
    if action == "disasm":
        count = max(1, min(int(instructions), 500))
        script = f"s {loc}; pd {count}"
    elif action == "decompile":
        script = f"aaa; s {loc}; pdc"
    else:
        script = _R2_JSON_ACTIONS[action]
    argv = [
        str(exe), "-q", "-e", "scr.color=0", "-e", "bin.relocs.apply=true",
        *_clean_r2_extra(extra_args), "-c", script, str(path),
    ]
    result = run_process(argv, timeout=timeout, cwd=path.parent)
    result["backend"] = tool_id
    result["action"] = action
    result["target"] = str(path)
    if result.get("ok") and action in _R2_JSON_ACTIONS:
        json_result(result)
    elif result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def retdec(
    target: str,
    *,
    action: str = "decompile",
    output: str = "",
    timeout: int = 240,
    decompile_timeout: int = 120,
    cleanup: bool = True,
) -> dict[str, Any]:
    """RetDec: ``fileinfo`` JSON or full ``decompile`` of a binary to C."""
    path = require_file(target)
    if action == "fileinfo":
        exe = require_entry("retdec", "fileinfo")
        result = run_process([str(exe), "-j", str(path)], timeout=min(timeout, 120),
                             cwd=path.parent)
        result.update({"tool": "retdec-fileinfo", "target": str(path)})
        return json_result(result)
    if action != "decompile":
        raise RetoolError("bad_action", "retdec action must be 'decompile' or 'fileinfo'")
    exe = require_entry("retdec", "decompiler")
    if output:
        out_path = Path(output).expanduser().resolve()
        ensure_dir(out_path.parent)
    else:
        tmp = Path(tempfile.mkdtemp(prefix="deepcode-retdec-"))
        out_path = tmp / f"{path.stem}.c"
    argv = [str(exe), "--silent", "--timeout", str(max(10, int(decompile_timeout)))]
    if cleanup:
        argv.append("--cleanup")
    argv += ["-o", str(out_path), str(path)]
    result = run_process(argv, timeout=timeout, cwd=out_path.parent)
    result.update({"tool": "retdec-decompiler", "action": "decompile",
                   "target": str(path), "output_path": str(out_path)})
    if out_path.is_file():
        text = out_path.read_text(encoding="utf-8", errors="replace")
        result["output_bytes"] = out_path.stat().st_size
        preview_limit = 20_000
        result["preview"] = text[:preview_limit]
        result["preview_truncated"] = len(text) > preview_limit
    elif result.get("ok"):
        result["ok"] = False
        result["error_code"] = "no_output"
        result["error"] = "retdec exited 0 but wrote no output file"
    return result


def die_scan(
    target: str,
    *,
    deep: bool = False,
    heuristic: bool = False,
    entropy: bool = False,
    info: bool = False,
    verbose: bool = False,
    extra_args: list[str] | tuple[str, ...] | None = None,
    timeout: int = 90,
) -> dict[str, Any]:
    """Detect packer/compiler/protector with Detect It Easy (diec)."""
    path = require_file(target)
    exe = require_entry("die", "diec")
    argv = [str(exe)]
    if entropy:
        argv.append("-e")
    if info:
        argv.append("-i")
    if deep:
        argv.append("-d")
    if heuristic:
        argv.append("-u")
    if verbose:
        argv.append("-b")
    argv += _clean_extra(extra_args) + [str(path)]
    result = run_process(argv, timeout=timeout, cwd=path.parent)
    result.update({"tool": "diec", "target": str(path)})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def capa_scan(
    target: str,
    *,
    json: bool = True,
    verbose: bool = False,
    timeout: int = 240,
) -> dict[str, Any]:
    """Identify capabilities with Mandiant capa."""
    path = require_file(target)
    exe = require_entry("capa", "exe")
    argv = [str(exe)]
    if json:
        argv.append("-j")
    if verbose:
        argv.append("-v")
    argv += [str(path)]
    result = run_process(argv, timeout=timeout, cwd=path.parent)
    result.update({"tool": "capa", "target": str(path)})
    if json and result.get("ok"):
        json_result(result)
    elif result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def floss_scan(
    target: str,
    *,
    json: bool = True,
    only: list[str] | None = None,
    min_length: int | None = None,
    timeout: int = 240,
) -> dict[str, Any]:
    """Extract static/stack/tight/decoded strings with FLOSS."""
    path = require_file(target)
    exe = require_entry("floss", "exe")
    argv = [str(exe)]
    if json:
        argv.append("-j")
    if min_length is not None:
        if int(min_length) < 4:
            raise RetoolError("bad_argument", "min_length must be >= 4")
        argv += ["-n", str(int(min_length))]
    if only:
        allowed = {"static", "stack", "tight", "decoded"}
        bad = [o for o in only if o not in allowed]
        if bad:
            raise RetoolError("bad_argument", f"unknown --only groups: {bad}")
        argv += ["--only", *only]
    argv.append(str(path))
    result = run_process(argv, timeout=timeout, cwd=path.parent)
    result.update({"tool": "floss", "target": str(path)})
    if json and result.get("ok"):
        json_result(result)
    elif result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


_UPX_ACTIONS = {"version", "list", "test", "fileinfo", "decompress", "compress"}


def upx_op(
    action: str,
    target: str = "",
    *,
    output: str = "",
    level: int = 9,
    timeout: int = 120,
) -> dict[str, Any]:
    """UPX list/test/fileinfo/decompress/compress/version."""
    if action not in _UPX_ACTIONS:
        raise RetoolError("bad_action", f"upx action must be one of: {', '.join(sorted(_UPX_ACTIONS))}")
    exe = require_entry("upx", "exe")
    if action == "version":
        result = run_process([str(exe), "--version"], timeout=30)
        result.update({"tool": "upx", "action": action})
        if result.get("ok"):
            result["text"] = result.get("stdout", "")
        return result
    path = require_file(target)
    argv = [str(exe)]
    if action == "list":
        argv += ["-l", str(path)]
    elif action == "test":
        argv += ["-t", str(path)]
    elif action == "fileinfo":
        argv += ["--fileinfo", str(path)]
    elif action == "decompress":
        if not output:
            raise RetoolError("missing_argument", "output is required for upx decompress")
        out = Path(output).expanduser().resolve()
        if out.exists():
            raise RetoolError("output_exists", f"refusing to overwrite {out}")
        ensure_dir(out.parent)
        argv += ["-d", "-o", str(out), str(path)]
    else:  # compress
        if not output:
            raise RetoolError("missing_argument", "output is required for upx compress")
        if not 1 <= int(level) <= 9:
            raise RetoolError("bad_argument", "level must be 1..9")
        out = Path(output).expanduser().resolve()
        if out.exists():
            raise RetoolError("output_exists", f"refusing to overwrite {out}")
        ensure_dir(out.parent)
        argv += [f"-{int(level)}", "-o", str(out), str(path)]
    result = run_process(argv, timeout=timeout, cwd=path.parent)
    result.update({"tool": "upx", "action": action, "target": str(path)})
    if output and action in ("decompress", "compress"):
        result["output_path"] = str(Path(output).expanduser().resolve())
        result["output_exists"] = Path(result["output_path"]).is_file()
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


_DEP_ACTIONS = {
    "imports": "-imports", "exports": "-exports", "modules": "-modules",
    "chain": "-chain", "manifest": "-manifest", "sxsentries": "-sxsentries",
}


def dependencies(
    target: str,
    *,
    action: str = "imports",
    json: bool = True,
    timeout: int = 120,
) -> dict[str, Any]:
    """Dependencies.exe CLI (imports/exports/modules/chain/manifest/sxsentries)."""
    if action not in _DEP_ACTIONS:
        raise RetoolError("bad_action", f"action must be one of: {', '.join(sorted(_DEP_ACTIONS))}")
    path = require_file(target)
    exe = require_entry("dependencies", "cli")
    argv = [str(exe)]
    if json:
        argv.append("-json")
    argv += [_DEP_ACTIONS[action], str(path)]
    result = run_process(argv, timeout=timeout, cwd=path.parent)
    result.update({"tool": "dependencies", "action": action, "target": str(path)})
    if json and result.get("ok"):
        json_result(result)
    elif result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


_SYSINTERNALS_ACTIONS = {"strings", "handle", "autoruns", "tcpview"}


def sysinternals(
    action: str,
    *,
    target: str = "",
    pid: int | None = None,
    query: str = "",
    min_length: int = 8,
    hide_microsoft: bool = True,
    timeout: int = 90,
) -> dict[str, Any]:
    """Sysinternals core CLIs: strings / handle / autoruns / tcpview."""
    if action not in _SYSINTERNALS_ACTIONS:
        raise RetoolError(
            "bad_action",
            f"action must be one of: {', '.join(sorted(_SYSINTERNALS_ACTIONS))}",
        )
    if action == "strings":
        path = require_file(target)
        if not 4 <= int(min_length) <= 256:
            raise RetoolError("bad_argument", "min_length must be 4..256")
        exe = require_entry("sysinternals", "strings")
        argv = [str(exe), "-accepteula", "-nobanner", "-n", str(int(min_length)), str(path)]
        result = run_process(argv, timeout=timeout, cwd=path.parent)
        result["target"] = str(path)
    elif action == "handle":
        exe = require_entry("sysinternals", "handle")
        argv = [str(exe), "-accepteula", "-nobanner"]
        if pid is not None:
            argv += ["-p", str(int(pid))]
        if query.strip():
            argv.append(query.strip())
        if pid is None and not query.strip():
            raise RetoolError("missing_argument", "handle needs pid or query")
        result = run_process(argv, timeout=timeout)
    elif action == "autoruns":
        exe = require_entry("sysinternals", "autorunsc")
        argv = [str(exe), "-accepteula", "-nobanner", "-a", "*", "-c"]
        if hide_microsoft:
            argv.append("-m")
        result = run_process(argv, timeout=timeout)
    else:  # tcpview
        exe = require_entry("sysinternals", "tcpvcon")
        argv = [str(exe), "-accepteula", "-nobanner", "-a"]
        result = run_process(argv, timeout=timeout)
    result.update({"tool": f"sysinternals-{action}", "action": action})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


_IMHEX_ACTIONS = {"version", "hash", "magic", "hexdump", "demangle", "calc"}


def imhex(
    action: str,
    target: str = "",
    *,
    operation: str = "desc",
    algorithm: str = "sha256",
    value: str = "",
    timeout: int = 60,
) -> dict[str, Any]:
    """ImHex CLI: version/hash/magic/hexdump/demangle/calc."""
    if action not in _IMHEX_ACTIONS:
        raise RetoolError("bad_action", f"imhex action must be one of: {', '.join(sorted(_IMHEX_ACTIONS))}")
    exe = require_entry("imhex", "cli")
    if action == "version":
        argv = [str(exe), "--version-short"]
    elif action == "hash":
        path = require_file(target)
        if algorithm not in {"md5", "sha1", "sha256", "sha384", "sha512"}:
            raise RetoolError("bad_argument", "algorithm must be md5/sha1/sha256/sha384/sha512")
        argv = [str(exe), "--hash", algorithm, str(path)]
    elif action == "magic":
        path = require_file(target)
        if operation not in {"desc", "mime"}:
            raise RetoolError("bad_argument", "operation must be 'desc' or 'mime'")
        argv = [str(exe), "--magic", operation, str(path)]
    elif action == "hexdump":
        path = require_file(target)
        argv = [str(exe), "--hexdump", str(path)]
    elif action == "demangle":
        if not value:
            raise RetoolError("missing_argument", "value (mangled symbol) is required")
        argv = [str(exe), "--demangle", value]
    else:
        if not value:
            raise RetoolError("missing_argument", "value (expression) is required")
        argv = [str(exe), "--calc", value]
    result = run_process(argv, timeout=timeout)
    result.update({"tool": "imhex", "action": action})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


def process_scan(
    tool: str = "pe-sieve",
    *,
    pid: int | None = None,
    name: str = "",
    timeout: int = 120,
    extra_args: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Scan a live process with pe-sieve or HollowsHunter (requires pid or name)."""
    key = (tool or "pe-sieve").strip().lower().replace("_", "-")
    if key in ("pe-sieve", "pesieve"):
        if pid is None:
            raise RetoolError("missing_argument", "pe-sieve requires pid")
        exe = require_entry("pe-sieve", "exe")
        argv = [str(exe), "/pid", str(int(pid)), "/quiet", *_clean_extra(extra_args)]
    elif key in ("hollows-hunter", "hollowshunter", "hollows_hunter"):
        if pid is None and not name.strip():
            raise RetoolError("missing_argument", "hollows_hunter requires pid or name")
        exe = require_entry("hollows_hunter", "exe")
        argv = [str(exe)]
        if pid is not None:
            argv += ["/pid", str(int(pid))]
        if name.strip():
            argv += ["/pname", name.strip()]
        argv += ["/quiet", *_clean_extra(extra_args)]
    else:
        raise RetoolError("bad_argument", "tool must be 'pe-sieve' or 'hollows_hunter'")
    result = run_process(argv, timeout=timeout)
    result.update({"tool": key, "action": "process_scan"})
    if result.get("ok"):
        result["text"] = result.get("stdout", "")
    return result


__all__ = [
    "capa_scan",
    "dependencies",
    "die_scan",
    "disasm",
    "floss_scan",
    "imhex",
    "process_scan",
    "retdec",
    "sysinternals",
    "upx_op",
]
