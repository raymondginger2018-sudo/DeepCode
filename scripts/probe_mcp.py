#!/usr/bin/env python3
"""MCP server probe — spawn every configured server and do a real
JSON-RPC handshake (initialize + tools/list), then classify each as:

  ok    handshake passed, serverInfo + tools returned
  error server spawned but handshake/tooling failed (stderr evidence kept)
  dead  spawn failed / store-stub output / no response at all

Why this exists: a config entry that *looks* right is not evidence.
Lesson (deepcode-repair skill, 2026-10-21): ".deepcode/settings.json 里
7 个 python3 条目全是 WindowsApps 死桩，tool list 却看不出区别".
Probe proves it instead of assuming.

Usage:
    py scripts/probe_mcp.py                          # default .deepcode/settings.json
    py scripts/probe_mcp.py --settings path.json
    py scripts/probe_mcp.py --only router-mcp fetch
    py scripts/probe_mcp.py --json                   # machine-readable

Windows discipline applied here:
  * stderr drained on a dedicated thread (pipe-deadlock lesson)
  * bytes in, explicit UTF-8 decode (cp936 locale-decode lesson)
  * CREATE_NO_WINDOW so no console windows pop (WT-popup lesson)
  * env values are never printed — keys only (secret hygiene)
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections import deque

CREATE_NO_WINDOW = 0x08000000
PROTOCOL_VERSION = "2024-11-05"
STDERR_KEEP = 40  # last N stderr lines kept as evidence

# Names that are "alive but misbehaving" shapes we want to call out loudly.
STUB_MARKERS = (
    "Python was not found",
    "was not found; run without arguments to install from the Microsoft Store",
)


def _resolve_command(command: str) -> str | None:
    """Resolve a config command the way a real host should.

    Absolute paths are checked for existence; bare names go through
    shutil.which (PATHEXT-aware, so npx -> npx.CMD on Windows).
    """
    if (
        os.path.isabs(command)
        or os.sep in command
        or (os.altsep and os.altsep in command)
    ):
        return command if os.path.exists(command) else None
    return shutil.which(command)


def _pump(stream, sink, tag, q):
    """Drain a pipe forever so the child never deadlocks on a full buffer."""
    for raw in iter(stream.readline, b""):
        sink.append(raw)
        if q is not None:
            q.put((tag, raw))
    if q is not None:
        q.put((tag, b""))


def probe_server(name: str, cfg: dict, timeout: float) -> dict:
    command = cfg.get("command", "")
    args = cfg.get("args", [])
    env_cfg = cfg.get("env", {}) or {}

    result = {
        "name": name,
        "command": command,
        "status": "dead",
        "serverInfo": None,
        "tools": [],
        "tool_count": 0,
        "stderr": [],
        "detail": "",
    }

    resolved = _resolve_command(command)
    if resolved is None:
        result["detail"] = f"command not found on PATH/fs: {command!r}"
        return result

    env = os.environ.copy()
    env.update({str(k): str(v) for k, v in env_cfg.items()})
    env.setdefault("PYTHONUNBUFFERED", "1")

    popen_kwargs = dict(
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    if os.name == "nt":
        popen_kwargs["creationflags"] = CREATE_NO_WINDOW

    try:
        proc = subprocess.Popen([resolved, *args], **popen_kwargs)
    except OSError as exc:
        result["detail"] = f"spawn failed: {exc}"
        return result

    out_q: queue.Queue = queue.Queue()
    stderr_lines: deque = deque(maxlen=STDERR_KEEP)
    threading.Thread(
        target=_pump, args=(proc.stdout, deque(maxlen=200), "out", out_q), daemon=True
    ).start()
    threading.Thread(
        target=_pump, args=(proc.stderr, stderr_lines, "err", None), daemon=True
    ).start()

    pending: dict[int, dict] = {}  # jsonrpc id -> holder
    notices: list = []

    def send(payload: dict):
        proc.stdin.write(json.dumps(payload).encode("utf-8") + b"\n")
        proc.stdin.flush()

    def wait_response(req_id: int, budget: float) -> dict | None:
        deadline = time.monotonic() + budget
        holder = pending.setdefault(req_id, {"resp": None})
        while time.monotonic() < deadline:
            if holder["resp"] is not None:
                return holder["resp"]
            try:
                tag, raw = out_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if tag != "out" or not raw.strip():
                continue
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue  # stray banner line; not our protocol
            mid = msg.get("id")
            if isinstance(mid, int) and mid in pending:
                pending[mid]["resp"] = msg
            else:
                notices.append(msg)
        return holder["resp"]

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "deepcode-probe", "version": "1.0"},
                },
            }
        )
        resp = wait_response(1, timeout)
        if resp is None:
            result["detail"] = "no initialize response (timeout)"
            result["stderr"] = [
                s.decode("utf-8", errors="replace").rstrip() for s in stderr_lines
            ]
            return result
        if "error" in resp:
            result["detail"] = f"initialize error: {json.dumps(resp['error'])[:300]}"
            result["stderr"] = [
                s.decode("utf-8", errors="replace").rstrip() for s in stderr_lines
            ]
            return result

        info = (resp.get("result") or {}).get("serverInfo") or {}
        result["serverInfo"] = info

        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        resp2 = wait_response(2, min(timeout, 15.0))
        if resp2 is None or "error" in resp2:
            result["status"] = "error"
            result["detail"] = "tools/list failed"
            result["stderr"] = [
                s.decode("utf-8", errors="replace").rstrip() for s in stderr_lines
            ]
            return result

        tools = (resp2.get("result") or {}).get("tools") or []
        result["tools"] = [t.get("name", "?") for t in tools]
        result["tool_count"] = len(tools)
        result["status"] = "ok"
        result["detail"] = "handshake ok"
    finally:
        for s in list(stderr_lines)[-5:]:
            text = s.decode("utf-8", errors="replace").rstrip()
            if any(marker in text for marker in STUB_MARKERS):
                result["status"] = "dead"
                result["detail"] = "store-stub interpreter output detected"
        if result["status"] != "ok" and not result["stderr"]:
            result["stderr"] = [
                s.decode("utf-8", errors="replace").rstrip() for s in stderr_lines
            ]
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.stdin.close()
        except OSError:
            pass

    return result


def load_servers(settings_path: str) -> dict:
    with open(settings_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    servers = data.get("mcpServers", data)
    # drop comment-shaped keys ("//..." entries some hand-edited files carry)
    return {
        k: v
        for k, v in servers.items()
        if not k.startswith("//") and isinstance(v, dict)
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Probe configured MCP servers (real handshake)"
    )
    ap.add_argument("--settings", default=os.path.join(".deepcode", "settings.json"))
    ap.add_argument("--only", nargs="*", help="limit to these server names")
    ap.add_argument("--timeout", type=float, default=25.0)
    ap.add_argument("--json", action="store_true", help="emit JSON instead of table")
    args = ap.parse_args()

    if not os.path.exists(args.settings):
        print(f"[X] settings file not found: {args.settings}", file=sys.stderr)
        return 2

    servers = load_servers(args.settings)
    if args.only:
        missing = [n for n in args.only if n not in servers]
        if missing:
            print(f"[X] unknown server names: {missing}", file=sys.stderr)
            return 2
        servers = {n: servers[n] for n in args.only}

    results = []
    for name, cfg in servers.items():
        if not args.json:
            print(f"[..] probing {name} ({cfg.get('command', '?')})", flush=True)
        results.append(probe_server(name, cfg, args.timeout))

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print()
        width = max((len(r["name"]) for r in results), default=10)
        for r in results:
            info = r["serverInfo"] or {}
            tag = {"ok": "OK  ", "error": "FAIL", "dead": "DEAD"}[r["status"]]
            line = f"[{tag}] {r['name']:<{width}}  {r['detail']}"
            if r["status"] == "ok":
                line += (
                    f"  | serverInfo.name={info.get('name', '?')!r}"
                    f" v{info.get('version', '?')}"
                    f" | tools={r['tool_count']}"
                )
            print(line)
            if r["status"] != "ok":
                for s in r["stderr"][-6:]:
                    print(f"       stderr: {s}")
        counts = {
            k: sum(1 for r in results if r["status"] == k)
            for k in ("ok", "error", "dead")
        }
        print(
            f"\n[SUM] ok={counts['ok']} error={counts['error']} dead={counts['dead']} total={len(results)}"
        )

    return 0 if all(r["status"] == "ok" for r in results) else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
