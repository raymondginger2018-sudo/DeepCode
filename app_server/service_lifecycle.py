"""Manage the local service without opening another execution runtime."""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from app_server.service_client import (
    ServiceClient,
    ServiceOperationError,
    ServiceUnavailable,
)
from app_server.service_state import (
    DEFAULT_PORT,
    EXIT_PORT_UNAVAILABLE,
    LAUNCH_INSTANCE_ENV,
    ServiceFiles,
    service_command,
    service_working_directory,
)
from core.file_lock import exclusive_file_lock
from core.persistence.database import default_database_path
from core.private_storage import open_existing_private_file

logger = logging.getLogger(__name__)

# How long a start waits for "Service ready" before giving up. A detached
# boot measured 4-6s; starting through the Windows scheduled task measured
# 25-160s, so on-demand starts no longer use it (see
# _prefer_detached_launch). Keep headroom for the first boot after an
# upgrade, which also rebuilds the session index and can legitimately take
# minutes on a cold machine. The stdio relay waits slightly longer than this
# so the service's own readiness error surfaces first.
_START_READY_TIMEOUT: float = 240.0


def _service_manager(files: ServiceFiles):
    if sys.platform == "darwin":
        from app_server.launchd import LaunchAgent

        return LaunchAgent(files)
    if sys.platform == "linux":
        from app_server.systemd_user import SystemdUserService

        return SystemdUserService(files)
    if sys.platform == "win32":
        from app_server.windows_task import WindowsUserTask

        return WindowsUserTask(files)
    return None


def _prefer_detached_launch() -> bool:
    """Start on demand without the OS service manager.

    On Windows the manager is a Task Scheduler job. Starting it on demand
    measured 25-160s while an identical detached spawn boots in 4-6s, so the
    task is kept for logon autostart only. Other platforms keep using their
    manager (launchd/systemd) for on-demand starts.
    """
    return sys.platform == "win32"


def start_service(
    files: ServiceFiles,
    *,
    port: int | None = None,
    timeout: float = _START_READY_TIMEOUT,
    previous_port: int | None = None,
) -> dict:
    """``previous_port`` is where a stopped service listened; a detached one
    started without ``port`` comes back there instead of on the default."""
    with exclusive_file_lock(files.directory / "management.lock"):
        return _start_service(
            files, port=port, timeout=timeout, previous_port=previous_port
        )


def _start_service(
    files: ServiceFiles,
    *,
    port: int | None,
    timeout: float,
    previous_port: int | None = None,
) -> dict:
    if files.running():
        status = _wait_ready(
            ServiceClient(files), timeout, port=port, existing_only=True
        )
        if status is not None:
            return status
    effective_port = previous_port if port is None else port
    agent = _service_manager(files)
    if agent is not None and agent.path.exists():
        if _prefer_detached_launch():
            try:
                return _start_detached(files, port=effective_port, timeout=timeout)
            except OSError as exc:
                # Only a genuine spawn failure (e.g. policy blocks the
                # interpreter) falls back to the installed manager. Startup
                # failures such as a busy port or timeout must surface.
                logger.warning(
                    "Detached service launch failed (%s); falling back to the "
                    "installed service manager",
                    exc,
                )
                try:
                    return _start_via_manager(
                        files, agent, port=effective_port, timeout=timeout
                    )
                except BaseException as fallback_exc:
                    raise fallback_exc from exc
        return _start_via_manager(files, agent, port=effective_port, timeout=timeout)
    # A service keeps its previous address rather than reverting to default.
    return _start_detached(files, port=effective_port, timeout=timeout)


def _start_via_manager(
    files: ServiceFiles, agent, *, port: int | None, timeout: float
) -> dict:
    agent.start(port=port)
    try:
        return _wait_ready(ServiceClient(files), timeout, port=port)
    except BaseException:
        agent.unload()
        raise


def restart_service(
    files: ServiceFiles,
    *,
    port: int | None,
    timeout: float,
    cancel_running: bool,
    previous_port: int | None = None,
) -> dict:
    """Stop the service, then start it again from this installation."""
    with exclusive_file_lock(files.directory / "management.lock"):
        previous = files.read()
        if previous_port is None and port is None and previous is not None:
            previous_port = previous[0].port
        _stop_service(files, timeout=timeout, cancel_running=cancel_running)
        return _start_service(
            files,
            port=port,
            timeout=_START_READY_TIMEOUT,
            previous_port=previous_port,
        )


def stop_service(files: ServiceFiles, *, timeout: float, cancel_running: bool) -> dict:
    with exclusive_file_lock(files.directory / "management.lock"):
        return _stop_service(files, timeout=timeout, cancel_running=cancel_running)


def _stop_service(files: ServiceFiles, *, timeout: float, cancel_running: bool) -> dict:
    agent = _service_manager(files)
    job = agent.job() if agent is not None else {"loaded": False}
    if job["loaded"]:
        discovered = files.read() if files.running() else None
        if files.running() and discovered is None:
            raise ServiceUnavailable("Service is starting; retry stop when it is ready")
        record = discovered[0] if discovered is not None else None
        client = ServiceClient(files)
        if record is not None:
            if job["pid"] not in (None, record.pid):
                raise ServiceOperationError(
                    "Service manager PID does not match the running service; inspect service doctor"
                )
            if not cancel_running:
                client.call(
                    "drain",
                    {"timeout": timeout},
                    timeout=timeout + 10,
                    instance_id=record.instance_id,
                )
        try:
            agent.unload()
        except BaseException:
            if record is not None and not cancel_running:
                client.call("resume", instance_id=record.instance_id)
            raise
        if record is not None:
            if job["pid"] is None:
                # An idle job may coexist with a manual service. Drain that
                # service before unloading too: launchd can start between queries.
                try:
                    client.call(
                        "stop",
                        {"timeout": timeout, "cancelRunning": cancel_running},
                        timeout=timeout + 10,
                        instance_id=record.instance_id,
                    )
                except (ServiceUnavailable, ServiceOperationError):
                    # A launchd child may already be shutting down after bootout.
                    # The bounded identity-aware wait below still verifies exit.
                    pass
            return _wait_stopped(files, record.instance_id, timeout=35)
    return _stop_detached(files, timeout=timeout, cancel_running=cancel_running)


def _start_detached(
    files: ServiceFiles,
    *,
    port: int | None = None,
    timeout: float = _START_READY_TIMEOUT,
) -> dict:
    client = ServiceClient(files)
    command = service_command(files, DEFAULT_PORT if port is None else port)
    instance_id = secrets.token_hex(16)
    process = subprocess.Popen(
        command,
        cwd=service_working_directory(command),
        env={**os.environ, LAUNCH_INSTANCE_ENV: instance_id},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
        # CREATE_NO_WINDOW, not DETACHED_PROCESS. A detached service has no
        # console, so every console program it starts (the interpreter behind a
        # venv's python.exe, shells, MCP stdio servers) opens a visible console
        # window of its own, and closing that window can stop the service.
        # CREATE_NO_WINDOW gives the service a hidden console that those
        # programs share; the service still outlives the launcher.
        creationflags=(
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        )
        if os.name == "nt"
        else 0,
    )
    try:
        result = _wait_ready(client, timeout, process=process, port=port)
        if result["instanceId"] != instance_id:
            # Another concurrent launcher won. Reap our losing child before
            # returning, so it cannot become a replacement after the winner stops.
            _stop_startup_child(process)
        return result
    except BaseException:
        _stop_startup_child(process)
        raise


def _stop_startup_child(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        # A venv python.exe is a launcher: terminating only its PID leaves the
        # real interpreter (and any children) alive, so kill the tree.
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _wait_ready(
    client: ServiceClient,
    timeout: float,
    *,
    process=None,
    port=None,
    existing_only=False,
) -> dict | None:
    deadline = time.monotonic() + timeout
    last_failure = "No service probe completed"
    while True:
        try:
            status = client.call("status", timeout=1)
            # The default port is a preference the service may have moved off.
            if (
                port not in (None, 0, DEFAULT_PORT)
                and status["url"] != f"http://127.0.0.1:{port}"
            ):
                raise ServiceOperationError(
                    f"Service already runs at {status['url']}; stop it before changing ports"
                )
            if status["phase"] == "drained":
                client.call("resume", instance_id=status["instanceId"])
                continue
            if status["phase"] == "ready":
                return status
        except ServiceUnavailable as exc:
            last_failure = str(exc)
        # A status probe can hold the lifetime lock briefly. If that apparent
        # owner exits, the caller must launch instead of waiting for a phantom.
        if existing_only and not client.files.running():
            return None
        if (
            process is not None
            and process.poll() is not None
            and not client.files.running()
        ):
            if process.returncode == EXIT_PORT_UNAVAILABLE:
                raise ServiceUnavailable(
                    f"Port {port} is in use or reserved by another program; "
                    "choose another --port"
                )
            raise ServiceUnavailable(
                f"Service startup failed (exit {process.returncode}); inspect {client.files.log}"
            )
        if time.monotonic() >= deadline:
            raise ServiceUnavailable(
                f"Service did not become ready within {timeout:.0f}s; "
                f"inspect {client.files.log}. Last check: {last_failure}"
            )
        time.sleep(0.1)


def _stop_detached(
    files: ServiceFiles, *, timeout: float, cancel_running: bool
) -> dict:
    if not files.running():
        return {"phase": "stopped"}
    stopped = ServiceClient(files).call(
        "stop",
        {"timeout": timeout, "cancelRunning": cancel_running},
        timeout=timeout + 10,
    )
    return _wait_stopped(files, stopped["instanceId"], timeout=15)


def _wait_stopped(files: ServiceFiles, instance_id: str, *, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while files.running():
        current = files.read()
        if current is not None and current[0].instance_id != instance_id:
            raise ServiceOperationError(
                "The stopped service has been replaced by another instance; the replacement was not stopped"
            )
        if time.monotonic() >= deadline:
            raise ServiceUnavailable(
                "Service accepted stop but cleanup has not finished; inspect service logs"
            )
        time.sleep(0.05)
    return {"phase": "stopped"}


def _logs(files: ServiceFiles, *, lines: int, follow: bool) -> None:
    offset = 0
    identity = None
    first = True
    while True:
        try:
            with os.fdopen(open_existing_private_file(files.log), "rb") as stream:
                info = os.fstat(stream.fileno())
                current = (info.st_dev, info.st_ino)
                if first:
                    stream.seek(max(0, info.st_size - 2 * 1024 * 1024))
                    content = stream.read().decode("utf-8", errors="replace")
                    print("\n".join(content.splitlines()[-lines:]), flush=True)
                else:
                    stream.seek(
                        0 if current != identity or info.st_size < offset else offset
                    )
                    print(
                        stream.read().decode("utf-8", errors="replace"),
                        end="",
                        flush=True,
                    )
                offset = stream.tell()
                identity = current
                first = False
        except FileNotFoundError:
            if not follow:
                print("No service log yet.")
        if not follow:
            return
        time.sleep(0.25)


def browser_link(
    files: ServiceFiles, *, public_url: str | None = None
) -> dict[str, object]:
    """Mint a single-use browser link for this service.

    ``public_url`` is where the user's tunnel or reverse proxy publishes the
    service; the service itself stays bound to loopback.
    """

    discovered = files.read()
    if discovered is None:
        raise ServiceUnavailable("DeepCode service is not running")
    record, _token = discovered
    result = ServiceClient(files).call("auth/issue")
    ticket = result.get("ticket")
    if not isinstance(ticket, str) or not ticket:
        raise ServiceUnavailable("Service did not issue a browser ticket")
    base = (public_url or record.url).rstrip("/")
    return {
        "url": f"{base}/#ticket={quote(ticket, safe='')}",
        "expiresIn": result.get("expiresIn"),
        "remote": public_url is not None,
        "instanceId": record.instance_id,
    }


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="deepcode service",
        description="Start, inspect, and stop the local DeepCode background service.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in (
        "start",
        "status",
        "stop",
        "restart",
        "logs",
        "install",
        "uninstall",
        "doctor",
        "link",
        "snapshot",
        "prepare-upgrade",
        "restore",
    ):
        command = commands.add_parser(name)
        command.add_argument("--database", type=Path)
        command.add_argument("--json", action="store_true")
        if name == "link":
            command.add_argument(
                "--public-url",
                help=(
                    "Public URL of your tunnel/reverse proxy, e.g. "
                    "https://phone.example.com. Requires the service to run "
                    "with DEEPCODE_REMOTE_ACCESS=1 and DEEPCODE_REMOTE_HOSTS."
                ),
            )
        if name in {"start", "restart", "install"}:
            command.add_argument(
                "--port",
                type=int,
                help=f"Listen on this port (default {DEFAULT_PORT}, or a free port "
                f"while another program holds {DEFAULT_PORT})",
            )
        if name in {"snapshot", "prepare-upgrade"}:
            command.add_argument("--output", type=Path, required=True)
        if name in {"snapshot", "prepare-upgrade", "restore"}:
            command.add_argument(
                "--sessions",
                type=Path,
                help="Canonical Session directory for a service without saved layout metadata",
            )
        if name == "restore":
            command.add_argument("--snapshot", type=Path, required=True)
            command.add_argument(
                "--replace-data",
                action="store_true",
                help="Explicitly replace runtime data with the snapshot; project files are not restored",
            )
        if name in {"stop", "restart", "uninstall", "prepare-upgrade"}:
            mode = command.add_mutually_exclusive_group()
            mode.add_argument(
                "--drain",
                action="store_true",
                help="Wait for running tasks and terminals (default)",
            )
            mode.add_argument(
                "--cancel-running",
                action="store_true",
                help="Cancel current service work before stopping",
            )
            command.add_argument("--timeout", type=float, default=60.0)
        if name == "install":
            command.add_argument(
                "--at-login",
                action="store_true",
                required=True,
                help="Opt in to starting after operating-system user login",
            )
            command.add_argument(
                "--path",
                help="PATH for tools in the managed service (default: current PATH)",
            )
        if name == "logs":
            command.add_argument("--lines", type=int, default=100)
            command.add_argument("--follow", action="store_true")
    args = parser.parse_args(argv)
    if getattr(args, "port", None) is not None and not 0 <= args.port <= 65535:
        parser.error("port must be between 0 and 65535")
    if hasattr(args, "timeout") and not 0 <= args.timeout <= 300:
        parser.error("timeout must be between 0 and 300 seconds")
    public_url = getattr(args, "public_url", None)
    if public_url:
        parsed = urlsplit(public_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            parser.error("public URL must be an http(s) origin, e.g. https://x.example")
    files = ServiceFiles(args.database or default_database_path())
    try:
        if args.command == "link":
            try:
                result = browser_link(files, public_url=public_url)
            except ServiceUnavailable as exc:
                print(f"DeepCode service: {exc}", file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(result["url"])
                if public_url:
                    print(
                        "Remote link: the service must run with "
                        "DEEPCODE_REMOTE_ACCESS=1 and "
                        "DEEPCODE_REMOTE_HOSTS=<tunnel-host>; the link is "
                        f"single-use and expires in {result['expiresIn']}s.",
                        file=sys.stderr,
                    )
            return 0
        if args.command in {"snapshot", "prepare-upgrade", "restore"}:
            from app_server.state_backup import (
                StatePaths,
                create_snapshot,
                restore_snapshot,
            )

            paths = StatePaths.current(files, sessions=args.sessions)
            if args.command == "prepare-upgrade":
                stop_service(
                    files, timeout=args.timeout, cancel_running=args.cancel_running
                )
            result = (
                restore_snapshot(paths, args.snapshot, replace_data=args.replace_data)
                if args.command == "restore"
                else create_snapshot(paths, args.output)
            )
            print(
                json.dumps(result, ensure_ascii=False, indent=None if args.json else 2)
            )
            return 0
        if args.command == "logs":
            if not 1 <= args.lines <= 10_000:
                parser.error("lines must be between 1 and 10000")
            _logs(files, lines=args.lines, follow=args.follow)
            return 0
        if args.command in {"install", "uninstall", "doctor"}:
            agent = _service_manager(files)
            if agent is None:
                raise ServiceOperationError(
                    "No user service manager is available on this platform"
                )
            with exclusive_file_lock(files.directory / "management.lock"):
                if args.command == "install":
                    result = agent.install(
                        port=DEFAULT_PORT if args.port is None else args.port,
                        path=args.path,
                    )
                elif args.command == "uninstall":
                    if agent.job()["loaded"]:
                        _stop_service(
                            files,
                            timeout=args.timeout,
                            cancel_running=args.cancel_running,
                        )
                    result = agent.uninstall()
                else:
                    result = agent.doctor()
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(
                    f"{agent.name}: {'installed' if result['installed'] else 'not installed'}"
                )
                print(f"File: {result['path']}")
                if args.command == "install":
                    print(
                        "Starts with the user session. Run 'deepcode service start' to start now."
                    )
                if args.command == "doctor":
                    for check in result["checks"]:
                        print(
                            f"  {check['name']}: {'ok' if check['ok'] else 'needs attention'}"
                        )
                    print(
                        f"User session available: {result.get('sessionAvailable', result.get('guiSessionAvailable', False))} · job loaded: {result['loaded']}"
                    )
                    if result["shellOnlyVariables"]:
                        print(
                            "Shell-only variables are not copied into the service manager: "
                            + ", ".join(result["shellOnlyVariables"])
                        )
            return (
                1
                if args.command == "doctor"
                and any(not check["ok"] for check in result["checks"])
                else 0
            )
        if args.command == "status":
            result = (
                ServiceClient(files).call("status")
                if files.running()
                else {"phase": "stopped"}
            )
            agent = _service_manager(files)
            if agent is not None:
                result["supervision"] = {
                    "installed": agent.path.exists(),
                    **agent.job(),
                }
        elif args.command == "stop":
            result = stop_service(
                files, timeout=args.timeout, cancel_running=args.cancel_running
            )
        elif args.command == "restart":
            result = restart_service(
                files,
                port=args.port,
                timeout=args.timeout,
                cancel_running=args.cancel_running,
            )
        else:
            previous_port = None
            if args.port is None:
                previous = files.read()
                if previous is not None:
                    previous_port = previous[0].port
            result = start_service(
                files,
                port=args.port,
                timeout=_START_READY_TIMEOUT,
                previous_port=previous_port,
            )
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(f"DeepCode service: {result['phase']}")
            if "url" in result:
                print(f"Management endpoint: {result['url']} · PID {result['pid']}")
                print(
                    f"Active turns: {result['activeTurns']} · queued: {result['queuedTurns']} · terminals: {result['terminals']}"
                )
        return 0
    except KeyboardInterrupt:
        return 130
    except (ServiceUnavailable, ServiceOperationError, OSError, ValueError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
