#!/usr/bin/env python3
"""MCP self-check + self-heal for the servers the host spawns at startup.

The host spawns every configured server once, at session start.  A server that
exits before the handshake just... is gone: no error, no log, only fewer tools.
Real cases (see .deepcode/skills/deepcode-repair): mode 59 — user layer supplies
``args`` while the project layer supplies ``command``, the host merges *per
field*, and the ``.cmd`` shim receives ``["@playwright/mcp@latest"]`` =>
``error: too many arguments`` => 24 tools silently gone; 2026-10-21 — bare
``python3`` entries resolved to the Microsoft Store stub.

So config that *looks* right is not evidence.  This script spawns each server
the way the host does, speaks JSON-RPC (initialize + tools/list), and on failure
tries **evidence-gated** repairs: a replacement is written only after the
replacement itself handshakes.  Backups + atomic replace + idempotent writes,
and nothing is invented that a layer did not already declare.

Design notes: the observer lives outside the observed (a CLI script, not an MCP
server — a self-hosting checker cannot report "the whole layer is down"); merge
semantics are copied from ``mergeMcpServers``; bytes in, explicit UTF-8 decode;
stderr drained on its own thread; CREATE_NO_WINDOW; hook path is fail-open.

Usage::

    py scripts/mcp_selfcheck.py                 # full check (spawns servers)
    py scripts/mcp_selfcheck.py --static-only   # config only, no spawn
    py scripts/mcp_selfcheck.py --hook          # SessionStart fast path
    py scripts/mcp_selfcheck.py --json --no-repair --only fetch

Exit codes: 0 healthy, 1 unhealthy/unrepaired, 2 checker error; ``--hook`` is
always 0.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, TypedDict

PROTOCOL_VERSION = "2024-11-05"
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
STDERR_KEEP = 40
STATE_DIRNAME = "mcp-selfcheck"
DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_AGE_MIN = 240
SCAN_LOCK_MAX_AGE_MIN = 15
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# Bare names that resolve to the Microsoft Store stub on this platform.
BARE_INTERPRETERS = frozenset({"python", "python3", "python.exe", "python3.exe"})
STUB_MARKERS = (
    "Python was not found",
    "was not found; run without arguments to install from the Microsoft Store",
)
_SHIM_SUFFIXES = (".cmd", ".bat")
_EXE_SUFFIXES = (".exe", ".com", "")


class Finding(TypedDict):
    severity: str  # fail | warn | info
    code: str
    server: str
    detail: str
    repairable: bool


class ProbeResult(TypedDict):
    name: str
    status: str  # ok | error | dead
    detail: str
    command: str
    command_source: str
    args_source: str
    tool_count: int
    tools: list[str]
    server_info: dict[str, Any]
    elapsed_ms: int
    stderr_tail: list[str]


# --------------------------------------------------------------------------
# config layers
# --------------------------------------------------------------------------
def project_root(explicit: str | None = None) -> Path:
    """Locate the workspace root (the dir that owns ``.deepcode/settings.json``)."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    here = Path(__file__).resolve().parent.parent
    if (here / ".deepcode").is_dir():
        return here
    cur = Path.cwd().resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".deepcode").is_dir():
            return candidate
    return cur


def user_settings_path() -> Path:
    return Path(os.path.expanduser("~")) / ".deepcode" / "settings.json"


def read_json(path: Path) -> dict[str, Any] | None:
    """Read a settings file; tolerate BOM, never raise (a broken file is a finding)."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def extract_mcp_env(env: dict[str, Any] | None) -> dict[str, str]:
    """``MCP_FOO=bar`` in a settings ``env`` block becomes ``FOO=bar`` for servers."""
    out: dict[str, str] = {}
    for key, value in (env or {}).items():
        if isinstance(key, str) and key.startswith("MCP_") and len(key) > 4:
            out[key[4:]] = str(value)
    return out


class MergedServer(TypedDict):
    name: str
    command: str
    args: list[str]
    env: dict[str, str]
    sources: dict[str, str]
    raw: dict[str, dict[str, Any]]


def merge_servers(
    user_settings: dict[str, Any] | None,
    project_settings: dict[str, Any] | None,
    user_env: dict[str, Any] | None = None,
    project_env: dict[str, Any] | None = None,
    system_env: dict[str, Any] | None = None,
) -> dict[str, MergedServer]:
    """Replicate the host's ``mergeMcpServers`` exactly (field-level merge).

    The per-field union is deliberate: it is what the host does, and the reason
    a ``(command, args)`` pair can exist that no single layer ever wrote.
    """
    user_servers = (user_settings or {}).get("mcpServers") or {}
    project_servers = (project_settings or {}).get("mcpServers") or {}
    user_servers = user_servers if isinstance(user_servers, dict) else {}
    project_servers = project_servers if isinstance(project_servers, dict) else {}

    user_env = user_env or {}
    project_env = project_env or {}
    system_env = system_env or {}

    merged: dict[str, MergedServer] = {}
    for name in list(user_servers) + [
        n for n in project_servers if n not in user_servers
    ]:
        user_cfg = user_servers.get(name)
        project_cfg = project_servers.get(name)
        user_cfg = user_cfg if isinstance(user_cfg, dict) else None
        project_cfg = project_cfg if isinstance(project_cfg, dict) else None

        command = (project_cfg or {}).get("command") or (user_cfg or {}).get("command")
        if not isinstance(command, str) or not command.strip():
            # Comment-shaped keys ("//note") and half-written entries land here.
            continue

        args = (project_cfg or {}).get("args")
        args_source = "project"
        if args is None:
            args = (user_cfg or {}).get("args")
            args_source = "user"
        args = [str(a) for a in args] if isinstance(args, list) else []

        env = {
            **user_env,
            **((user_cfg or {}).get("env") or {}),
            **extract_mcp_env(user_env),
            **project_env,
            **((project_cfg or {}).get("env") or {}),
            **extract_mcp_env(project_env),
            **system_env,
            **extract_mcp_env(system_env),
        }
        env = {str(k): str(v) for k, v in env.items()}

        merged[name] = MergedServer(
            name=name,
            command=command,
            args=args,
            env=env,
            sources={
                "command": "project" if (project_cfg or {}).get("command") else "user",
                "args": args_source
                if (
                    args
                    or (project_cfg or {}).get("args") is not None
                    or (user_cfg or {}).get("args") is not None
                )
                else "none",
            },
            raw={"user": user_cfg or {}, "project": project_cfg or {}},
        )
    return merged


# --------------------------------------------------------------------------
# static checks (no spawn — this is the hook fast path)
# --------------------------------------------------------------------------
def resolve_command(command: str) -> str | None:
    """Absolute paths must exist; bare names go through PATHEXT-aware which()."""
    if not command:
        return None
    if (
        os.path.isabs(command)
        or os.sep in command
        or (os.altsep and os.altsep in command)
    ):
        candidate = Path(command)
        return str(candidate) if candidate.exists() else None
    return shutil.which(command)


def _pair_never_written_together(cfg: MergedServer) -> bool:
    """True when no layer ever wrote this exact (command, args) pair.

    Deterministic form of the Playwright incident: exact-pair equality, not
    "does some layer have both fields" (a layer can declare both and still have
    written a different pair than the field-level merge produced).
    """
    merged = (cfg["command"], tuple(cfg["args"]))
    for layer in ("project", "user"):
        layer_cfg = cfg["raw"][layer]
        if not isinstance(layer_cfg, dict) or "command" not in layer_cfg:
            continue
        layer_args = layer_cfg.get("args")
        layer_args = (
            tuple(str(a) for a in layer_args) if isinstance(layer_args, list) else ()
        )
        if (str(layer_cfg["command"]), layer_args) == merged:
            return False
    return True


def static_findings(servers: dict[str, MergedServer]) -> list[Finding]:
    findings: list[Finding] = []
    for name, cfg in servers.items():
        command = cfg["command"]
        resolved = resolve_command(command)
        if resolved is None:
            detail = f"command not resolvable: {command!r}"
            findings.append(_finding("fail", "command_missing", name, detail, True))
        elif command in BARE_INTERPRETERS:
            where = resolved.lower()
            stub = "windowsapps" in where
            detail = f"bare interpreter {command!r} resolves to {resolved!r}" + (
                " (Microsoft Store stub)"
                if stub
                else " (PATH-dependent; use an absolute path)"
            )
            severity = "fail" if stub else "warn"
            findings.append(_finding(severity, "bare_interpreter", name, detail, True))

        if _pair_never_written_together(cfg):
            detail = (
                f"(command, args) was assembled across layers: "
                f"command from {cfg['sources']['command']}, "
                f"args from {cfg['sources']['args']}; no single layer ever wrote this pair"
            )
            findings.append(_finding("warn", "cross_layer_pair", name, detail, True))

        for field, value in _scalar_fields(cfg):
            for var in _ENV_REF.findall(value):
                if var not in os.environ:
                    detail = (
                        f"{field} references ${{{var}}} but the host does not expand "
                        f"placeholders in .deepcode/settings.json and the variable is unset"
                    )
                    findings.append(
                        _finding("fail", "unresolved_env_ref", name, detail, False)
                    )
    return findings


def _scalar_fields(cfg: MergedServer):
    yield "command", cfg["command"]
    for index, arg in enumerate(cfg["args"]):
        yield f"args[{index}]", arg
    for key, value in cfg["env"].items():
        yield f"env.{key}", value


def canonical_drift_note(
    root: Path, servers: dict[str, MergedServer]
) -> Finding | None:
    """Report-only: canonical is the declared truth, the host reads settings.json.

    The two files legitimately hold different member sets, so this never repairs.
    """
    canonical_path = root / "mcp_servers_canonical.json"
    canonical = read_json(canonical_path)
    if not canonical:
        return None
    declared = canonical.get("mcpServers") or {}
    if not isinstance(declared, dict):
        return None
    declared_names = {k for k, v in declared.items() if isinstance(v, dict)}
    enabled = set(servers)
    only_project = sorted(enabled - declared_names)
    if not only_project:
        return None
    detail = (
        f"{len(only_project)} server(s) are enabled in .deepcode/settings.json but absent from "
        f"mcp_servers_canonical.json (the declared truth source); the host only reads the former"
    )
    return _finding(
        "info", "canonical_drift", ",".join(only_project[:5]), detail, False
    )


# --------------------------------------------------------------------------
# probe: spawn the server the way the host does, then speak JSON-RPC
# --------------------------------------------------------------------------
def build_invocation(
    command: str, args: list[str]
) -> tuple[list[str] | str, str | None]:
    """Reproduce the host's spawn shape (see test_probe_reproduces_the_host_shim_shape).

    ``.cmd``/``.bat`` need a raw command-line *string*: an argv list makes Python
    escape the inner quotes, ``cmd /s`` then strips the outer pair and a path
    with a space splits (measured: cmd cut the shim path at the first space).
    Everything else is a plain argv spawn.
    """
    if os.name == "nt" and command.lower().endswith(_SHIM_SUFFIXES):
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        inner = subprocess.list2cmdline([command, *args])
        return f'"{comspec}" /d /s /c "{inner}"', comspec
    return [command, *args], None


def _pump(
    stream, sink: deque, tag: str, out_q: "queue.Queue[tuple[str, bytes]]"
) -> None:
    """Drain a pipe forever so the child never blocks on a full buffer."""
    try:
        for raw in iter(stream.readline, b""):
            sink.append(raw)
            if tag == "out":
                out_q.put((tag, raw))
    except (OSError, ValueError):
        pass
    finally:
        if tag == "out":
            out_q.put((tag, b""))


def _decode(lines) -> list[str]:
    return [raw.decode("utf-8", errors="replace").rstrip() for raw in lines]


def probe_server(
    name: str,
    cfg: MergedServer,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    command: str | None = None,
    args: list[str] | None = None,
) -> ProbeResult:
    """Handshake one server. ``command``/``args`` override let repairs test candidates."""
    command = command if command is not None else cfg["command"]
    args = list(args) if args is not None else list(cfg["args"])
    started = time.monotonic()
    result = ProbeResult(
        name=name,
        status="dead",
        detail="",
        command=command,
        command_source=cfg["sources"]["command"],
        args_source=cfg["sources"]["args"],
        tool_count=0,
        tools=[],
        server_info={},
        elapsed_ms=0,
        stderr_tail=[],
    )

    resolved = resolve_command(command)
    if resolved is None:
        result["detail"] = f"command not found: {command!r}"
        return result

    env = os.environ.copy()
    env.update(cfg["env"])
    env.setdefault("PYTHONUNBUFFERED", "1")

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = CREATE_NO_WINDOW

    invocation, executable = build_invocation(resolved, args)
    if executable:
        popen_kwargs["executable"] = executable
    try:
        proc = subprocess.Popen(invocation, **popen_kwargs)
    except OSError as exc:
        result["detail"] = f"spawn failed: {exc}"
        return result

    out_q: "queue.Queue[tuple[str, bytes]]" = queue.Queue()
    err_buf: deque = deque(maxlen=STDERR_KEEP)
    threading.Thread(
        target=_pump, args=(proc.stdout, deque(maxlen=200), "out", out_q), daemon=True
    ).start()
    threading.Thread(
        target=_pump, args=(proc.stderr, err_buf, "err", out_q), daemon=True
    ).start()

    def send(payload: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(payload).encode("utf-8") + b"\n")
        proc.stdin.flush()

    def wait_response(req_id: int, budget: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            try:
                _tag, raw = out_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if not raw:
                # stdout closed: everything already written has been enqueued
                # first, so a missing response here is final (no poll() race).
                return None
            if not raw.strip():
                continue
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue  # banner text, not protocol
            if isinstance(msg, dict) and msg.get("id") == req_id:
                return msg
        return None

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "deepcode-mcp-selfcheck", "version": "1.0"},
                },
            }
        )
        init = wait_response(1, timeout)
        if init is None:
            result["detail"] = f"no initialize response within {timeout:.0f}s"
            return result
        if "error" in init:
            result["detail"] = f"initialize error: {json.dumps(init['error'])[:300]}"
            return result
        info = (init.get("result") or {}).get("serverInfo") or {}
        result["server_info"] = info if isinstance(info, dict) else {}

        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed = wait_response(2, min(timeout, 15.0))
        if listed is None or "error" in listed:
            result["status"] = "error"
            result["detail"] = "tools/list failed" + (
                f": {json.dumps(listed['error'])[:200]}"
                if listed and "error" in listed
                else ""
            )
            return result

        tools = (listed.get("result") or {}).get("tools") or []
        result["tools"] = [
            str(t.get("name", "?")) for t in tools if isinstance(t, dict)
        ]
        result["tool_count"] = len(result["tools"])
        result["status"] = "ok"
        result["detail"] = "handshake ok"
        if not tools:
            result["status"] = "error"
            result["detail"] = "handshake ok but tools/list is empty"
        return result
    finally:
        result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        if result["status"] != "ok":
            stderr_lines = _decode(err_buf)
            result["stderr_tail"] = stderr_lines[-8:]
            joined = "\n".join(stderr_lines)
            if any(marker in joined for marker in STUB_MARKERS[:2]):
                result["status"] = "dead"
                result["detail"] = "Microsoft Store python stub output detected"
            elif not result["detail"]:
                result["detail"] = f"process exited rc={proc.poll()}"
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass


# --------------------------------------------------------------------------
# repair (evidence-gated)
# --------------------------------------------------------------------------
class Repair(TypedDict):
    server: str
    action: str
    applied: bool
    backup: str
    evidence: str


def _finding(
    severity: str, code: str, server: str, detail: str, repairable: bool
) -> Finding:
    """Build a Finding without repeating the TypedDict keys at every site."""
    return Finding(
        severity=severity,
        code=code,
        server=server,
        detail=detail,
        repairable=repairable,
    )


def _repair(server: str, action: str, evidence: str) -> Repair:
    """Build a Repair record; ``applied``/``backup`` are filled in by the caller."""
    return Repair(
        server=server, action=action, applied=False, backup="", evidence=evidence
    )


def _candidate_interpreters(root: Path) -> list[str]:
    """Real interpreters, most specific first. Never a bare bare name."""
    out: list[str] = []
    if sys.executable and os.path.isabs(sys.executable):
        out.append(sys.executable)
    local_python = Path(os.environ.get("LOCALAPPDATA", "")) / "Python"
    if local_python.is_dir():
        for child in sorted(local_python.glob("pythoncore-*/python.exe"), reverse=True):
            out.append(str(child))
    venv_python = root / ".venv" / "Scripts" / "python.exe"
    if venv_python.is_file():
        out.append(str(venv_python))
    for name in ("python3.exe", "python.exe"):
        found = shutil.which(name)
        if found and "windowsapps" not in found.lower():
            out.append(found)
    seen: set[str] = set()
    return [p for p in out if not (p in seen or seen.add(p))]


def _candidate_commands(root: Path, command: str) -> list[str]:
    """Alternatives for a command path that no longer exists."""
    base = Path(command.replace("\\", "/")).name
    stems = {base}
    for suffix in (".exe", ".cmd", ".bat"):
        if base.lower().endswith(suffix):
            stems.add(base[: -len(suffix)])
    candidates: list[str] = []
    npm_dir = Path(os.environ.get("APPDATA", "")) / "npm"
    for stem in sorted(stems):
        for suffix in _SHIM_SUFFIXES + _EXE_SUFFIXES[1:]:
            candidate = npm_dir / f"{stem}{suffix}"
            if candidate.is_file():
                candidates.append(str(candidate))
    found = shutil.which(base)
    if found:
        candidates.append(found)
    venv_scripts = root / ".venv" / "Scripts"
    if venv_scripts.is_dir():
        for stem in sorted(stems):
            for suffix in _EXE_SUFFIXES:
                candidate = venv_scripts / f"{stem}{suffix}"
                if candidate.is_file():
                    candidates.append(str(candidate))
    seen: set[str] = set()
    return [p for p in candidates if not (p in seen or seen.add(p))]


def plan_repair(
    cfg: MergedServer,
    findings: list[Finding],
    probe: ProbeResult,
    root: Path,
    timeout: float,
) -> tuple[dict[str, Any] | None, Repair | None]:
    """Return (updates, repair_record).

    ``updates`` maps layer -> {field: value}.  A candidate is only accepted
    after it handshakes on its own — no guessing, no "looks better" edits.
    """
    codes = {f["code"] for f in findings if f["server"] == cfg["name"]}
    name = cfg["name"]
    if not codes - {"unresolved_env_ref"}:
        return None, None

    attempts: list[str] = []
    user_cfg = cfg["raw"]["user"]
    project_cfg = cfg["raw"]["project"]

    # Rule 1: the merged (command, args) pair was never written by one layer.
    # Prefer the command layer's own pair => minimal change (one field at most).
    if "cross_layer_pair" in codes:
        seen: set[tuple[str, tuple[str, ...]]] = set()
        for layer_name in ("project", "user"):
            layer_cfg = project_cfg if layer_name == "project" else user_cfg
            if not isinstance(layer_cfg, dict) or "command" not in layer_cfg:
                continue
            cand_command = str(layer_cfg.get("command"))
            cand_args = layer_cfg.get("args")
            cand_args = (
                [str(a) for a in cand_args] if isinstance(cand_args, list) else []
            )
            key = (cand_command, tuple(cand_args))
            if key in seen:
                continue
            seen.add(key)
            attempt = probe_server(
                name, cfg, timeout, command=cand_command, args=cand_args
            )
            attempts.append(
                f"{layer_name} pair rc={attempt['status']} ({attempt['detail']})"
            )
            if attempt["status"] == "ok":
                updates: dict[str, Any] = {}
                if cand_command != cfg["command"]:
                    updates["command"] = cand_command
                if cand_args != cfg["args"]:
                    updates["args"] = cand_args
                if not updates:
                    continue
                layers = [layer_name]
                # Keep the other layer consistent when it also declares the server.
                other = "user" if layer_name == "project" else "project"
                if isinstance(cfg["raw"][other], dict) and cfg["raw"][other]:
                    layers.append(other)
                return (
                    {"layers": layers, "updates": {name: updates}},
                    _repair(
                        name,
                        f"unify (command, args) from {layer_name} layer: {updates}",
                        f"merged pair failed: {probe['detail']}; "
                        + " | ".join(attempts),
                    ),
                )
        return None, _repair(
            name,
            "cross-layer pair needs a human decision",
            "merged pair failed: " + probe["detail"] + "; " + " | ".join(attempts),
        )

    # Rule 2: bare/store-stub interpreter -> a real interpreter that handshakes.
    if "bare_interpreter" in codes or "command_missing" in codes:
        alternatives = (
            _candidate_interpreters(root)
            if "bare_interpreter" in codes
            else _candidate_commands(root, cfg["command"])
        )
        for candidate in alternatives:
            if os.path.normcase(candidate) == os.path.normcase(cfg["command"]):
                continue
            attempt = probe_server(name, cfg, timeout, command=candidate)
            attempts.append(f"{candidate} rc={attempt['status']}")
            if attempt["status"] == "ok":
                layers = [cfg["sources"]["command"]]
                other = "user" if layers[0] == "project" else "project"
                if isinstance(cfg["raw"][other], dict) and cfg["raw"][other]:
                    layers.append(other)
                return (
                    {"layers": layers, "updates": {name: {"command": candidate}}},
                    _repair(
                        name,
                        f"replace command {cfg['command']!r} -> {candidate!r}",
                        f"merged failed: {probe['detail']}; "
                        + " | ".join(attempts[-4:]),
                    ),
                )
        return None, _repair(
            name, "no working command found", " | ".join(attempts) or "no candidates"
        )

    return None, None


def apply_layer_updates(
    path: Path,
    updates: dict[str, Any],
    backup_dir: Path,
    *,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Patch one settings file: backup, atomic replace, reload-verify.

    Returns (changed, backup_path).  Idempotent: equal values are a no-op.
    """
    data = read_json(path)
    if data is None:
        return False, ""
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return False, ""
    changed = False
    for name, fields in updates.items():
        entry = servers.get(name)
        if not isinstance(entry, dict):
            continue  # never invent an entry a layer did not already declare
        for field, value in fields.items():
            if entry.get(field) == value:
                continue
            entry[field] = value
            changed = True
    if not changed or dry_run:
        return changed, ""

    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = backup_dir / f"{path.stem}-{stamp}.json"
    backup.write_bytes(path.read_bytes())

    tmp = path.with_name(path.name + ".tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(payload, encoding="utf-8", newline="\n")
    os.replace(tmp, path)

    verify = read_json(path)
    if (
        verify is None or verify.get("mcpServers") != servers
    ):  # pragma: no cover - guard
        backup_bytes = backup.read_bytes()
        path.write_bytes(backup_bytes)
        return False, str(backup)
    return True, str(backup)


def apply_repair(
    contract: dict[str, Any],
    root: Path,
    report_dir: Path,
    *,
    dry_run: bool = False,
) -> tuple[bool, list[str]]:
    """Write a repair contract to the layers it names."""
    backups: list[str] = []
    applied = False
    paths = {
        "project": root / ".deepcode" / "settings.json",
        "user": user_settings_path(),
    }
    for layer in contract["layers"]:
        path = paths.get(layer)
        if path is None or not path.is_file():
            continue
        changed, backup = apply_layer_updates(
            path, contract["updates"], report_dir / "backups", dry_run=dry_run
        )
        if changed:
            applied = True
            if backup:
                backups.append(backup)
    return applied, backups


# --------------------------------------------------------------------------
# reports
# --------------------------------------------------------------------------
def write_reports(report_dir: Path, report: dict[str, Any]) -> None:
    try:
        from deepcode_security.report_safety import atomic_write_text
    except ImportError:  # script mode: repo root is not on sys.path
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from deepcode_security.report_safety import atomic_write_text

    report_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        report_dir / "last.json", json.dumps(report, ensure_ascii=False, indent=2)
    )
    atomic_write_text(report_dir / "last.md", render_markdown(report))
    with (report_dir / "history.jsonl").open(
        "a", encoding="utf-8", newline="\n"
    ) as handle:
        handle.write(
            json.dumps(
                {
                    "ts": report["ts"],
                    "mode": report["mode"],
                    "summary": report["summary"],
                    "failures": [
                        s["name"] for s in report["servers"] if s["status"] != "ok"
                    ],
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    atomic_write_text(
        report_dir / "state.json",
        json.dumps(
            {"last_full_ts": time.time(), "last_mode": report["mode"]}, indent=2
        ),
    )


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# MCP self-check {report['ts']}",
        "",
        f"- root: `{report['root']}`",
        f"- mode: {report['mode']}",
        f"- summary: ok={report['summary']['ok']} error={report['summary']['error']}"
        f" dead={report['summary']['dead']} total={report['summary']['total']}",
        "",
        "## Servers",
        "",
        "| server | status | tools | ms | command source | detail |",
        "|---|---|---|---|---|---|",
    ]
    for server in report["servers"]:
        lines.append(
            f"| {server['name']} | {server['status']} | {server['tool_count']} | "
            f"{server['elapsed_ms']} | {server['command_source']} | {server['detail']} |"
        )
    if report["findings"]:
        lines += ["", "## Findings", ""]
        for finding in report["findings"]:
            lines.append(
                f"- [{finding['severity'].upper()}] `{finding['code']}` "
                f"{finding['server']}: {finding['detail']}"
            )
    if report["repairs"]:
        lines += ["", "## Repairs", ""]
        for repair in report["repairs"]:
            state = "APPLIED" if repair["applied"] else "SKIPPED"
            lines.append(f"- [{state}] {repair['server']}: {repair['action']}")
            if repair["backup"]:
                lines.append(f"  - backup: `{repair['backup']}`")
            lines.append(f"  - evidence: {repair['evidence']}")
    lines.append("")
    return "\n".join(lines)


def summarize(servers: list[ProbeResult]) -> dict[str, int]:
    return {
        "ok": sum(1 for s in servers if s["status"] == "ok"),
        "error": sum(1 for s in servers if s["status"] == "error"),
        "dead": sum(1 for s in servers if s["status"] == "dead"),
        "total": len(servers),
    }


# --------------------------------------------------------------------------
# modes
# --------------------------------------------------------------------------
def load_merged(root: Path) -> tuple[dict[str, MergedServer], dict[str, Any]]:
    user_path = user_settings_path()
    project_path = root / ".deepcode" / "settings.json"
    user_settings = read_json(user_path)
    project_settings = read_json(project_path)
    user_env = (user_settings or {}).get("env") or {}
    project_env = (project_settings or {}).get("env") or {}
    user_env = user_env if isinstance(user_env, dict) else {}
    project_env = project_env if isinstance(project_env, dict) else {}
    servers = merge_servers(
        user_settings, project_settings, user_env, project_env, dict(os.environ)
    )
    meta = {
        "user_path": str(user_path),
        "project_path": str(project_path),
        "user_present": user_settings is not None,
        "project_present": project_settings is not None,
    }
    return servers, meta


def run_check(
    root: Path,
    *,
    only: list[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    repair: bool = True,
    dry_run: bool = False,
    static_only: bool = False,
    quiet: bool = False,
) -> dict[str, Any]:
    servers, meta = load_merged(root)
    if only:
        servers = {n: c for n, c in servers.items() if n in set(only)}

    findings = static_findings(servers)
    drift = canonical_drift_note(root, servers)
    if drift:
        findings.append(drift)

    results: list[ProbeResult] = []
    repairs: list[Repair] = []
    if not static_only:
        for name, cfg in servers.items():
            if not quiet:
                print(f"[..] {name}", flush=True)
            result = probe_server(name, cfg, timeout)

            server_findings = [f for f in findings if f["server"] == name]
            if result["status"] == "ok":
                info = result["server_info"] or {}
                result["detail"] = (
                    f"handshake ok ({result['tool_count']} tools)"
                    f" | {info.get('name', '?')} v{info.get('version', '?')}"
                )
            else:
                severity = "fail"
                repairable = bool(
                    {"cross_layer_pair", "bare_interpreter", "command_missing"}
                    & {f["code"] for f in server_findings}
                )
                findings.append(
                    _finding(
                        severity,
                        f"probe_{result['status']}",
                        name,
                        result["detail"],
                        repairable,
                    )
                )
                if repair:
                    contract, record = plan_repair(
                        cfg, server_findings, result, root, timeout
                    )
                    if contract:
                        applied, backups = apply_repair(
                            contract,
                            root,
                            root / ".deepcode" / STATE_DIRNAME,
                            dry_run=dry_run,
                        )
                        record["applied"] = applied
                        record["backup"] = backups[0] if backups else ""
                        repairs.append(record)
                        if applied and not dry_run:
                            # Re-probe the repaired config so the report states the truth.
                            merged_after, _ = load_merged(root)
                            if name in merged_after:
                                result = probe_server(name, merged_after[name], timeout)
                                findings = [
                                    f
                                    for f in findings
                                    if not (
                                        f["server"] == name
                                        and f["code"].startswith("probe_")
                                    )
                                ]
                                if result["status"] == "ok":
                                    detail = (
                                        f"repaired and verified: {record['action']}"
                                    )
                                    findings.append(
                                        _finding(
                                            "info", "repaired", name, detail, False
                                        )
                                    )
                                else:
                                    detail = (
                                        f"still failing after {record['action']}: "
                                        f"{result['detail']}"
                                    )
                                    code = f"probe_{result['status']}_after_repair"
                                    findings.append(
                                        _finding("fail", code, name, detail, False)
                                    )
                    elif record:
                        repairs.append(record)
            results.append(result)

    status_counts = summarize(results)
    report = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "root": str(root),
        "mode": "static" if static_only else "full",
        "config": meta,
        "config_count": len(servers),
        "summary": status_counts,
        "servers": results,
        "findings": findings,
        "repairs": repairs,
    }
    return report


def hook_mode(root: Path, max_age_min: int, quiet: bool) -> int:
    """SessionStart fast path: seconds, never blocks, never raises the exit code.

    1. static findings (config-level, no process spawn)
    2. spawn the full probe detached if the last scan is stale
    3. print the *previous* scan's unresolved failures so they are visible now
    """
    report_dir = root / ".deepcode" / STATE_DIRNAME
    report_dir.mkdir(parents=True, exist_ok=True)

    static = static_findings(load_merged(root)[0])
    static_fails = [f for f in static if f["severity"] == "fail"]
    static_warns = [f for f in static if f["severity"] == "warn"]

    last = read_json(report_dir / "last.json") or {}
    last_ts = 0.0
    try:
        last_ts = time.mktime(
            time.strptime(str(last.get("ts", "")), "%Y-%m-%dT%H:%M:%S")
        )
    except (ValueError, TypeError):
        last_ts = 0.0
    age_min = (time.time() - last_ts) / 60.0 if last_ts else 1e9

    spawned = False
    if age_min >= max_age_min:
        spawned = _spawn_detached(root, report_dir)

    bad = [s for s in last.get("servers", []) if s.get("status") != "ok"]
    if last and not bad and not static_fails:
        if not quiet:
            print(
                f"[mcp-selfcheck] {last.get('summary', {}).get('ok', 0)}/{last.get('summary', {}).get('total', 0)} ok"
            )
        return 0

    if bad:
        names = ", ".join(s["name"] for s in bad[:5])
        print(
            f"[mcp-selfcheck] UNHEALTHY {len(bad)}: {names} — see .deepcode/{STATE_DIRNAME}/last.md"
        )
        for server in bad[:3]:
            print(f"[mcp-selfcheck]   {server['name']}: {server['detail']}")
    for finding in static_fails[:3]:
        print(
            f"[mcp-selfcheck] CONFIG {finding['code']} {finding['server']}: {finding['detail']}"
        )
    for finding in static_warns[:2]:
        print(
            f"[mcp-selfcheck] warn {finding['code']} {finding['server']}: {finding['detail']}"
        )
    if spawned:
        print(
            "[mcp-selfcheck] background probe started; repairs land on disk before the next session"
        )
    elif static_fails:
        print("[mcp-selfcheck] run: py scripts/mcp_selfcheck.py")
    return 0


def _spawn_detached(root: Path, report_dir: Path) -> bool:
    """Start a full scan that outlives this hook process (no console, no wait)."""
    lock = report_dir / "scan.lock"
    try:
        if (
            lock.is_file()
            and (time.time() - lock.stat().st_mtime) < SCAN_LOCK_MAX_AGE_MIN * 60
        ):
            return False
    except OSError:
        pass
    try:
        lock.write_text(f"{os.getpid()} {time.time():.0f}", encoding="utf-8")
    except OSError:
        return False

    log_path = report_dir / "scan.log"
    flags = 0
    if os.name == "nt":
        flags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--root",
        str(root),
        "--quiet",
    ]
    try:
        with log_path.open("ab") as log:
            subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                cmd,
                stdout=log,
                stderr=log,
                stdin=subprocess.DEVNULL,
                creationflags=flags,
                close_fds=True,
            )
        return True
    except OSError:
        try:
            lock.unlink()
        except OSError:
            pass
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MCP self-check / self-heal")
    parser.add_argument("--root", default=None, help="workspace root")
    parser.add_argument("--only", nargs="*", help="limit to these server names")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--static-only", action="store_true", help="config only")
    parser.add_argument("--no-repair", action="store_true", help="never write config")
    parser.add_argument(
        "--dry-run", action="store_true", help="show repairs, no writes"
    )
    parser.add_argument("--hook", action="store_true", help="SessionStart fast path")
    parser.add_argument("--max-age-min", type=int, default=DEFAULT_MAX_AGE_MIN)
    parser.add_argument("--quiet", action="store_true", help="no progress lines")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass

    root = project_root(args.root)

    if args.hook:
        return hook_mode(root, args.max_age_min, args.quiet)

    try:
        report = run_check(
            root,
            only=args.only,
            timeout=args.timeout,
            repair=not args.no_repair,
            dry_run=args.dry_run,
            static_only=args.static_only,
            quiet=args.quiet,
        )
    except Exception as exc:  # noqa: BLE001 - checker must explain, not traceback
        print(f"[X] self-check failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if not args.static_only:
        write_reports(root / ".deepcode" / STATE_DIRNAME, report)
        lock = root / ".deepcode" / STATE_DIRNAME / "scan.lock"
        try:
            lock.unlink()
        except OSError:
            pass

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report))
        summary = report["summary"]
        if report["mode"] == "static":
            counts = {"fail": 0, "warn": 0, "info": 0}
            for finding in report["findings"]:
                counts[finding["severity"]] = counts.get(finding["severity"], 0) + 1
            print(
                f"[SUM] configs={report.get('config_count', 0)} "
                f"fail={counts['fail']} warn={counts['warn']} info={counts['info']}"
            )
        else:
            print(
                f"[SUM] ok={summary['ok']} error={summary['error']} "
                f"dead={summary['dead']} total={summary['total']}"
            )

    unhealthy = [s for s in report["servers"] if s["status"] != "ok"]
    unresolved = [
        f
        for f in report["findings"]
        if f["severity"] == "fail" and f["code"] != "repaired"
    ]
    if args.static_only:
        return 0 if not unresolved else 1
    return 0 if not unhealthy and not unresolved else 1


if __name__ == "__main__":
    raise SystemExit(main())
