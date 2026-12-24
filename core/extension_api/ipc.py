"""Single-instance control channel with bounded retry and diagnostics.

Burp's install4j launcher uses a named pipe: ``createListener`` on the first
instance, and ``connectClient`` on later launches waits up to 5 minutes, then
retries 200 × 500 ms before logging ``could not open file <errno> <name>``.

DEEPCODE keeps that shape but tightens it:

* the endpoint is **loopback-only** (a non-loopback host is rejected);
* retry is bounded by both attempt count and an overall deadline, so a
  stale lock can never hang startup forever;
* every failure raises :class:`ControlChannelError` carrying the errno, the
  address and the number of attempts (no silent retry loops);
* first instance = the one that holds the exclusive bind/lock; a second
  instance can forward a one-line message to it (e.g. "focus"/"open <path>").
"""

from __future__ import annotations

import errno as errno_mod
import json
import os
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_DEFAULT_HOST = "127.0.0.1"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class ControlChannelError(RuntimeError):
    """Control-channel failure with structured diagnostics."""

    def __init__(
        self,
        code: str,
        *,
        address: str = "",
        errno_value: int = 0,
        attempts: int = 0,
        detail: str = "",
        hint: str = "",
    ) -> None:
        self.code = code
        self.address = address
        self.errno_value = errno_value
        self.attempts = attempts
        self.detail = detail
        self.hint = hint
        err = f" errno={errno_value}" if errno_value else ""
        message = f"{code}: address={address or '-'} attempts={attempts}{err}"
        if detail:
            message += f" detail={detail}"
        if hint:
            message += f" (hint: {hint})"
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "address": self.address,
            "errno": self.errno_value,
            "attempts": self.attempts,
            "detail": self.detail,
            "hint": self.hint,
        }


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Bounded wait policy (mirrors WaitNamedPipe + retry loop)."""

    first_wait_s: float = 300.0
    max_attempts: int = 200
    interval_s: float = 0.5
    max_elapsed_s: float = 330.0

    def __post_init__(self) -> None:
        if self.first_wait_s < 0 or self.interval_s < 0 or self.max_elapsed_s < 0:
            raise ValueError("wait durations must be non-negative")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")

    def deadline(self, started: float) -> float:
        # Overall cap; attempt count is bounded separately by max_attempts.
        return started + self.max_elapsed_s

    def sleep_after(self, attempt: int, started: float, now: float) -> float:
        """Seconds to sleep after 1-based ``attempt`` before the next try."""
        del attempt
        remaining = self.deadline(started) - now
        if remaining <= 0:
            return 0.0
        return float(min(self.interval_s, remaining))

    def to_dict(self) -> dict[str, Any]:
        return {
            "first_wait_s": self.first_wait_s,
            "max_attempts": self.max_attempts,
            "interval_s": self.interval_s,
            "max_elapsed_s": self.max_elapsed_s,
        }


@dataclass(frozen=True, slots=True)
class ControlMessage:
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    sent_at: float = 0.0

    def encode(self) -> bytes:
        body = json.dumps(
            {"kind": self.kind, "payload": self.payload, "sent_at": self.sent_at},
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        if len(body) > 64 * 1024:
            raise ControlChannelError(
                "message_too_large", detail=f"{len(body)} bytes > 65536",
                hint="keep control messages small (commands/ids, not data)",
            )
        return body + b"\n"

    @classmethod
    def decode(cls, raw: bytes) -> ControlMessage:
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ControlChannelError("invalid_message", detail=str(exc)) from exc
        if not isinstance(data, dict) or not isinstance(data.get("kind"), str):
            raise ControlChannelError("invalid_message", detail="missing string 'kind'")
        payload = data.get("payload", {})
        if not isinstance(payload, dict):
            raise ControlChannelError("invalid_message", detail="'payload' must be an object")
        return cls(
            kind=data["kind"],
            payload=payload,
            sent_at=float(data.get("sent_at", 0.0) or 0.0),
        )


def _validate_host(host: str) -> str:
    if host not in _LOOPBACK_HOSTS:
        raise ControlChannelError(
            "non_loopback_host", address=f"{host}", detail="control channel must stay local",
            hint="use 127.0.0.1 / localhost / ::1",
        )
    return host


@dataclass(frozen=True, slots=True)
class ControlEndpoint:
    port: int = 0
    host: str = _DEFAULT_HOST

    def __post_init__(self) -> None:
        _validate_host(self.host)
        if self.port < 0 or self.port > 65535:
            raise ControlChannelError("invalid_port", address=str(self.port))

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"


class ControlServer:
    """Loopback TCP control listener; one JSON object per line."""

    def __init__(
        self,
        handler: Callable[[ControlMessage], ControlMessage | dict[str, Any] | None],
        *,
        endpoint: ControlEndpoint | None = None,
        backlog: int = 4,
    ) -> None:
        if not callable(handler):
            raise TypeError("handler must be callable")
        self._handler = handler
        self._requested = endpoint or ControlEndpoint(port=0)
        self._backlog = backlog
        self._lock = threading.RLock()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._bound: ControlEndpoint | None = None

    @property
    def endpoint(self) -> ControlEndpoint:
        with self._lock:
            if self._bound is None:
                raise ControlChannelError("not_started", detail="server has not been started")
            return self._bound

    def start(self) -> ControlEndpoint:
        with self._lock:
            if self._sock is not None:
                return self.endpoint
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((self._requested.host, self._requested.port))
                sock.listen(self._backlog)
                sock.settimeout(0.2)
            except OSError as exc:
                sock.close()
                raise ControlChannelError(
                    "bind_failed",
                    address=self._requested.address,
                    errno_value=exc.errno or 0,
                    detail=str(exc),
                    hint="another instance is already listening on this endpoint",
                ) from exc
            port = sock.getsockname()[1]
            self._sock = sock
            self._bound = ControlEndpoint(port=port, host=self._requested.host)
            self._stop.clear()
            thread = threading.Thread(target=self._serve, name="deepcode-ipc", daemon=True)
            self._thread = thread
            thread.start()
            return self._bound

    def _serve(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                return
            try:
                conn, _addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(2.0)
                try:
                    raw = b""
                    while b"\n" not in raw and len(raw) <= 64 * 1024:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        raw += chunk
                    raw = raw.split(b"\n", 1)[0]
                    if not raw:
                        continue
                    message = ControlMessage.decode(raw)
                    reply = self._handler(message)
                    if reply is not None:
                        out = reply if isinstance(reply, ControlMessage) else ControlMessage(
                            kind="reply", payload=dict(reply)
                        )
                        conn.sendall(out.encode())
                except ControlChannelError as exc:
                    try:
                        conn.sendall(
                            ControlMessage(
                                kind="error", payload=exc.to_dict()
                            ).encode()
                        )
                    except OSError:
                        pass
                except OSError:
                    continue

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            sock, self._sock = self._sock, None
            thread, self._thread = self._thread, None
            self._bound = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def __enter__(self) -> ControlServer:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()


class ControlClient:
    def __init__(self, endpoint: ControlEndpoint, *, timeout_s: float = 2.0) -> None:
        self.endpoint = endpoint
        self.timeout_s = timeout_s

    def send_once(self, message: ControlMessage) -> ControlMessage | None:
        try:
            with socket.create_connection(
                (self.endpoint.host, self.endpoint.port), timeout=self.timeout_s
            ) as sock:
                sock.settimeout(self.timeout_s)
                sock.sendall(message.encode())
                sock.shutdown(socket.SHUT_WR)
                raw = b""
                while len(raw) <= 64 * 1024:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                    if b"\n" in raw:
                        break
        except OSError as exc:
            raise ControlChannelError(
                "connect_failed",
                address=self.endpoint.address,
                errno_value=exc.errno or 0,
                detail=str(exc),
            ) from exc
        line = raw.split(b"\n", 1)[0]
        if not line:
            return None
        reply = ControlMessage.decode(line)
        if reply.kind == "error":
            raise ControlChannelError(
                str(reply.payload.get("code", "remote_error")),
                address=self.endpoint.address,
                detail=str(reply.payload.get("detail", "")),
            )
        return reply

    def wait_and_send(
        self,
        message: ControlMessage,
        *,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> ControlMessage | None:
        """Connect with bounded retry (first wait up to first_wait_s, then
        max_attempts tries spaced by interval_s, all capped by max_elapsed_s)."""
        retry = policy or RetryPolicy()
        waiter = sleep or time.sleep
        started = time.monotonic()
        # Initial wait window: poll until the first wait budget is exhausted.
        first_deadline = started + retry.first_wait_s
        last_err: ControlChannelError | None = None
        attempts = 0
        while True:
            attempts += 1
            try:
                return self.send_once(message)
            except ControlChannelError as exc:
                last_err = exc
                now = time.monotonic()
                if attempts >= retry.max_attempts or now >= retry.deadline(started):
                    break
                if now < first_deadline:
                    pause = min(retry.interval_s, first_deadline - now)
                else:
                    pause = retry.sleep_after(attempts, started, now)
                if pause <= 0:
                    break
                waiter(pause)
            # The first-wait window only matters while we keep polling; once
            # first_wait_s == 0 we behave like the bounded retry loop directly.
        assert last_err is not None
        raise ControlChannelError(
            "wait_timeout",
            address=self.endpoint.address,
            errno_value=last_err.errno_value,
            attempts=attempts,
            detail=last_err.detail,
            hint="start the primary instance first or raise the retry policy",
        )


class SingleInstanceGuard:
    """Exclusive lock file so only one primary instance runs per runtime dir.

    A second launch gets ``acquire() -> False`` and can then forward its
    command line to the primary over the :class:`ControlClient`.
    """

    def __init__(self, directory: str | os.PathLike[str] = "", name: str = "deepcode") -> None:
        base = Path(directory) if directory else Path(tempfile.gettempdir())
        self.path = base / f"{name}.lock"
        self._fd: int | None = None
        self._lock = threading.RLock()

    @property
    def held(self) -> bool:
        with self._lock:
            return self._fd is not None

    def acquire(self) -> bool:
        with self._lock:
            if self._fd is not None:
                return True
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                return False
            except OSError as exc:
                raise ControlChannelError(
                    "lock_failed", address=str(self.path), errno_value=exc.errno or 0,
                    detail=str(exc),
                ) from exc
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            self._fd = fd
            return True

    def owner_pid(self) -> int | None:
        try:
            text = self.path.read_text(encoding="utf-8").strip()
            return int(text.splitlines()[0]) if text else None
        except (OSError, ValueError):
            return None

    def release(self) -> None:
        with self._lock:
            fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                self.path.unlink()
            except OSError as exc:
                if exc.errno != errno_mod.ENOENT:
                    raise
            except Exception:  # noqa: BLE001 - best effort unlink on odd FS
                pass

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


__all__ = [
    "ControlChannelError",
    "ControlClient",
    "ControlEndpoint",
    "ControlMessage",
    "ControlServer",
    "RetryPolicy",
    "SingleInstanceGuard",
]
