#!/usr/bin/env python3
"""Start/stop/check the local router-mcp OpenAI-compatible HTTP gateway."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GATEWAY = ROOT / "deepcode_security" / "mcp_servers" / "router_mcp_gateway.py"
HEALTHZ_URL = "http://127.0.0.1:8090/healthz"
PORT = 8090
LOG_FILE = ROOT / ".deepcode" / "tmp" / "router_mcp_gateway.out.log"
PID_FILE = ROOT / ".deepcode" / "tmp" / "router_mcp_gateway.pid"
CREATE_FLAGS = (
    0x00000008 | 0x00000200 | 0x01000000
)  # DETACHED | NEW_GROUP | BREAKAWAY_FROM_JOB


def _healthy(timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(HEALTHZ_URL, timeout=timeout) as resp:
            return 200 <= resp.status < 400
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _listening_pids(port: int = PORT) -> list[int]:
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids: set[int] = set()
    needle = f":{port} "
    for line in out.splitlines():
        if "LISTENING" not in line or needle not in line:
            continue
        parts = line.split()
        try:
            pids.add(int(parts[-1]))
        except ValueError:
            continue
    return sorted(pids)


def _stop_pids(pids: list[int]) -> None:
    for pid in pids:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                check=False,
            )
        else:
            try:
                os.kill(pid, 15)
            except OSError:
                pass


def cmd_status(_args: argparse.Namespace) -> int:
    up = _healthy()
    pids = _listening_pids()
    print(
        f"router-gateway {'UP' if up else 'DOWN'} port={PORT} pid={','.join(map(str, pids)) or '-'}"
    )
    return 0 if up else 1


def cmd_start(_args: argparse.Namespace) -> int:
    if _healthy():
        print(
            f"router-gateway already UP (pid={','.join(map(str, _listening_pids())) or '-'})"
        )
        return 0
    if not GATEWAY.is_file():
        print(f"router-gateway FAIL missing {GATEWAY}")
        return 1
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("ab") as log:
        proc = subprocess.Popen(
            [sys.executable, str(GATEWAY)],
            cwd=str(ROOT),
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_FLAGS if os.name == "nt" else 0,
        )
    PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if _healthy(timeout=1.0):
            print(f"router-gateway started pid={proc.pid}")
            return 0
        if proc.poll() is not None:
            print(f"router-gateway FAIL exited code={proc.returncode}; see {LOG_FILE}")
            return 1
        time.sleep(0.2)
    print(f"router-gateway FAIL health check timed out; see {LOG_FILE}")
    return 1


def cmd_stop(_args: argparse.Namespace) -> int:
    pids = _listening_pids()
    if PID_FILE.is_file():
        try:
            pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            if pid not in pids:
                pids.append(pid)
        except (OSError, ValueError):
            pass
    if not pids:
        print("router-gateway already DOWN")
        PID_FILE.unlink(missing_ok=True)
        return 0
    _stop_pids(pids)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _healthy(timeout=0.5):
        time.sleep(0.2)
    PID_FILE.unlink(missing_ok=True)
    print(f"router-gateway stopped pid={','.join(map(str, pids))}")
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    cmd_stop(args)
    return cmd_start(args)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, fn in (
        ("start", cmd_start),
        ("stop", cmd_stop),
        ("restart", cmd_restart),
        ("status", cmd_status),
    ):
        sub.add_parser(name).set_defaults(func=fn)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
