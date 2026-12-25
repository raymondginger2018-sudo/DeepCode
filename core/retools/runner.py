"""Safe subprocess runner shared by all retools wrappers.

Rules (same discipline as the bounty_mcp / decompiler MCP servers):
* argv list only, ``shell=False`` — no string interpolation into a shell;
* ``stdin=DEVNULL`` unless explicit input is supplied (Windows invalid-handle
  bug under test harnesses: see core/extension_api/cleanup.py);
* ``CREATE_NO_WINDOW`` on Windows so no console window flashes;
* bounded timeout with process kill; captured stdout/stderr in bytes, decoded
  as UTF-8 with GB18030 fallback (Chinese-locale Windows tools);
* output capped so a 10 MB disassembly cannot blow up the model context.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

CREATE_NO_WINDOW = 0x08000000
DEFAULT_MAX_OUTPUT = 60_000


class RetoolError(RuntimeError):
    """Structured retools error (stable code + actionable detail)."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        self.code = code
        self.message = message
        self.extra = extra
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        out = {"ok": False, "error_code": self.code, "error": self.message}
        out.update(self.extra)
        return out


def decode_bytes(raw: bytes) -> str:
    if not raw:
        return ""
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def cap_text(text: str, limit: int = DEFAULT_MAX_OUTPUT) -> tuple[str, bool]:
    """Keep head and tail around a marker when output exceeds ``limit``."""
    if limit <= 0 or len(text) <= limit:
        return text, False
    head = int(limit * 0.6)
    tail = limit - head - 64
    if tail <= 0:
        return text[:limit] + "\n...[truncated]", True
    return (
        text[:head]
        + f"\n...[truncated {len(text) - head - tail} chars]...\n"
        + text[-tail:],
        True,
    )


def resolve_command(argv: list[str] | tuple[str, ...]) -> list[str]:
    if not argv:
        raise RetoolError("empty_argv", "no command supplied")
    exe = str(argv[0])
    candidate = Path(exe)
    if candidate.is_file():
        resolved = str(candidate)
    elif os.sep in exe or (os.altsep and os.altsep in exe):
        raise RetoolError("command_not_found", f"executable not found: {exe}")
    else:
        found = shutil.which(exe)
        if not found:
            raise RetoolError(
                "command_not_found", f"executable not found on PATH: {exe}"
            )
        resolved = found
    return [resolved, *(str(a) for a in argv[1:])]


def run_process(
    argv: list[str] | tuple[str, ...],
    *,
    timeout: float = 120.0,
    cwd: str | os.PathLike[str] | None = None,
    input_text: str | None = None,
    max_output: int = DEFAULT_MAX_OUTPUT,
    env_extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run one argv list and return a structured, JSON-serialisable result."""
    started = time.monotonic()
    try:
        cmd = resolve_command(argv)
    except RetoolError as exc:
        out = exc.to_dict()
        out.update({"duration_ms": 0, "argv0": str(argv[0]) if argv else ""})
        return out
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("NO_COLOR", "1")
    if env_extra:
        env.update({str(k): str(v) for k, v in env_extra.items()})
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "timeout": timeout,
        "cwd": str(cwd) if cwd else None,
        "env": env,
        "shell": False,
    }
    if input_text is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input_text.encode("utf-8")
        kwargs["stdin"] = subprocess.PIPE
    from core.agent_runtime.processes import hidden_console_kwargs

    try:
        proc = subprocess.run(cmd, **kwargs, **hidden_console_kwargs())
        rc: int | None = proc.returncode
        stdout = decode_bytes(proc.stdout or b"")
        stderr = decode_bytes(proc.stderr or b"")
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        rc = None
        stdout = decode_bytes(exc.stdout or b"")
        stderr = decode_bytes(exc.stderr or b"")
        timed_out = True
    except OSError as exc:
        return {
            "ok": False,
            "error_code": "exec_failed",
            "error": f"{type(exc).__name__}: {exc}",
            "argv0": cmd[0],
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    out_text, out_trunc = cap_text(stdout, max_output)
    err_text, err_trunc = cap_text(stderr, max_output)
    duration_ms = int((time.monotonic() - started) * 1000)
    result: dict[str, Any] = {
        "ok": (rc == 0 and not timed_out),
        "returncode": rc,
        "timeout": timed_out,
        "duration_ms": duration_ms,
        "argv0": cmd[0],
        "stdout": out_text,
        "stderr": err_text,
        "truncated": out_trunc or err_trunc,
    }
    if timed_out:
        result["error_code"] = "timeout"
        result["error"] = f"process killed after {timeout}s"
    elif rc != 0:
        result["error_code"] = "nonzero_exit"
        tail = (err_text or out_text).strip().splitlines()[-3:]
        result["error"] = f"exit code {rc}: " + " | ".join(tail)[:400]
    return result


def require_file(path: str | os.PathLike[str], field: str = "target") -> Path:
    if not path:
        raise RetoolError("missing_argument", f"{field} is required")
    p = Path(path).expanduser()
    if not p.exists():
        raise RetoolError("file_not_found", f"{field} does not exist: {p}", field=field)
    if not p.is_file():
        raise RetoolError(
            "not_a_file", f"{field} is not a regular file: {p}", field=field
        )
    return p.resolve()


def ensure_dir(path: str | os.PathLike[str], field: str = "output_dir") -> Path:
    if not path:
        raise RetoolError("missing_argument", f"{field} is required")
    p = Path(path).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p.resolve()


def parse_json_output(text: str) -> Any:
    """Best-effort JSON extraction when a tool prints warnings around JSON."""
    import json

    stripped = text.strip()
    if not stripped:
        raise ValueError("empty output")
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(stripped):
        if ch not in "[{":
            continue
        try:
            value, _end = decoder.raw_decode(stripped[idx:])
            return value
        except json.JSONDecodeError:
            continue
    # last resort: try the last non-empty line
    last = stripped.splitlines()[-1].strip()
    return json.loads(last)


def json_result(result: dict[str, Any], *, parse: bool = True) -> dict[str, Any]:
    """Attach parsed JSON under ``data`` when the process succeeded."""
    if not result.get("ok") or not parse:
        return result
    try:
        result["data"] = parse_json_output(result.get("stdout", ""))
    except ValueError as exc:
        result["parse_error"] = str(exc)
    return result


__all__ = [
    "CREATE_NO_WINDOW",
    "DEFAULT_MAX_OUTPUT",
    "RetoolError",
    "cap_text",
    "decode_bytes",
    "ensure_dir",
    "json_result",
    "parse_json_output",
    "require_file",
    "resolve_command",
    "run_process",
]
