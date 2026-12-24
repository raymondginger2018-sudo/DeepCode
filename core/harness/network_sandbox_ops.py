"""Userspace egress gate for the Windows sandbox backend.

macOS seatbelt and Linux bubblewrap can deny the network inside the sandbox
(``(deny network*)`` and ``--unshare-net``).  Native Windows offers no
equivalent userspace primitive: a real per-process network fence needs
Windows Filtering Platform (WFP) filters installed under an administrator's
token and a native helper holding them for the sandboxed process tree — the
mechanism Claude Code's ``srt-win`` helper uses.  A Job Object only isolates
the process tree; it does not gate sockets.

This module provides the strongest gate that needs neither admin rights nor a
native binary: a **loopback filtering proxy** that speaks HTTP and HTTPS
(``CONNECT``), applies a hostname allow/deny policy, and is handed to the
child through the standard proxy environment variables.  It mirrors the
domain rules of Claude Code's ``sandbox.network`` configuration — a denied
host always wins, an allowed host is exact-or-subdomain, and loopback is
always reachable because it cannot leave the machine.

Four Codex-inspired hardening pieces sit on top of the filter:

* **Placeholder secrets** (:class:`SecretBinding`) — the child is handed an
  opaque placeholder instead of a real credential; the proxy swaps the
  placeholder back for the real value only after the destination passed the
  host policy (and only for hosts the binding names, if any).  Placeholders
  and real values never leave this process's memory.
* **Body budget** (:class:`BodyBudget`) — buffered request bodies are capped
  in size (``413`` past the cap) and in how many the proxy buffers at once.
* **Attribution** — every proxy mints a per-instance token, exposes it to the
  child (``DEEPCODE_SANDBOX_PROXY_TOKEN``, and embedded in the proxy URL when
  ``require_attribution`` is set) and records which connections carried it.
* **Optional HTTPS inspection** (:class:`MitmAuthority`) — with ``mitm=True``
  a permitted ``CONNECT`` is terminated by an ephemeral local CA and per-host
  leaf certificates, so the same secret substitution and body budget apply to
  HTTPS.  Clients must trust the CA, which the proxy exposes through the
  standard CA-bundle environment variables.  Off by default.

Honest boundary, stated the same way as the rest of the sandbox package:
this gates clients that honour ``HTTP_PROXY`` / ``HTTPS_PROXY`` /
``ALL_PROXY`` (pip, curl, git over HTTP(S), npm, requests, ...).  A program
that opens a raw socket and ignores the environment — a bespoke ``socket``
call in a script, a direct-IP QUIC client — is not stopped.  Callers that
need a kernel-enforced fence must run the command in WSL or use WFP through
:class:`EgressProxy`'s documented gaps; DEEPCODE does not pretend otherwise.
"""

from __future__ import annotations

from .network_sandbox_common import (
    AttributionRecord,
    BodyBudgetExceeded,
    SecretBinding,
    _MAX_VIOLATIONS,
)

import base64
import datetime
import ipaddress
import os
import selectors
import shutil
import socket
import ssl
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from loguru import logger
from core.network.hostnames import is_domain_allowed


class EgressProxyOps:
    def _prepare_request(
        self,
        client: socket.socket,
        method: str,
        target: str,
        version: str,
        lines: list[bytes],
        rest: bytes,
        *,
        attribution_token: str | None = None,
        preauthorized: tuple[str, int] | None = None,
    ) -> tuple[str, int, bytes] | None:
        """Authorize, bound, rewrite and serialize one request.

        Returns ``(host, port, payload)`` or ``None`` after responding to the
        client with an error.  ``preauthorized`` carries the CONNECT target
        for an HTTPS exchange already checked by :meth:`_authorize`.
        """

        from urllib.parse import urlsplit

        if preauthorized is None:
            try:
                parsed = urlsplit(target)
            except ValueError:
                parsed = None
            if (
                parsed is None
                or parsed.scheme.lower() != "http"
                or not parsed.hostname
            ):
                _respond(
                    client,
                    400,
                    "Bad Request",
                    "The sandbox proxy only accepts absolute http:// URLs "
                    "and CONNECT; https:// is tunnelled with CONNECT.",
                )
                return None
            host = parsed.hostname
            port = parsed.port or 80
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            if not self._authorize(client, host, port, method, attribution_token):
                return None
        else:
            host, port = preauthorized
            if target.startswith("/") or target == "*":
                path = target
            else:
                parsed = urlsplit(target)
                path = parsed.path or "/"
                if parsed.query:
                    path = f"{path}?{parsed.query}"

        bindings = tuple(binding for binding in self.secrets if binding.applies(host))
        chunked = _is_chunked(lines)
        if chunked and bindings:
            _respond(
                client,
                501,
                "Not Implemented",
                "Chunked request bodies cannot be rewritten by the sandbox proxy.",
            )
            return None

        body = rest
        if not chunked:
            try:
                declared = _content_length(lines)
            except ValueError:
                _respond(client, 400, "Bad Request", "Malformed Content-Length.")
                return None
            length = declared or 0
            try:
                self.body_budget.check_size(length)
                with self.body_budget.slot():
                    body = _read_exact(client, rest, length)
            except BodyBudgetExceeded as exc:
                _respond(client, 413, "Payload Too Large", str(exc))
                return None
            if body is None:
                _respond(client, 400, "Bad Request", "Incomplete request body.")
                return None
            if bindings and body and _body_rewritable(lines):
                body = self._substitute(body, bindings)
                try:
                    self.body_budget.check_size(len(body))
                except BodyBudgetExceeded as exc:
                    _respond(client, 413, "Payload Too Large", str(exc))
                    return None

        rewritten = self._rewrite_head(method, path, version, lines, bindings)
        if chunked:
            rewritten.append(b"Connection: close")
            head = b"\r\n".join(rewritten) + b"\r\n\r\n"
            return host, port, head + rest
        if declared is not None or body:
            rewritten.append(f"Content-Length: {len(body)}".encode("ascii"))
        rewritten.append(b"Connection: close")
        head = b"\r\n".join(rewritten) + b"\r\n\r\n"
        return host, port, head + body


    def _rewrite_head(
        self,
        method: str,
        path: str,
        version: str,
        lines: list[bytes],
        bindings: tuple[SecretBinding, ...],
    ) -> list[bytes]:
        rewritten = [f"{method} {path} {version}".encode("iso-8859-1")]
        for line in lines[1:]:
            raw_name, sep, _value = line.partition(b":")
            name = raw_name.strip().lower() if sep else b""
            if name in (
                b"proxy-connection",
                b"proxy-authorization",
                b"connection",
                b"x-deepcode-proxy-token",
            ):
                continue
            if name == b"content-length":
                continue  # re-added below with the final body size
            if bindings:
                line = self._substitute(line, bindings)
            rewritten.append(line)
        return rewritten


    def _substitute(self, data: bytes, bindings: tuple[SecretBinding, ...]) -> bytes:
        for binding in bindings:
            placeholder = binding.placeholder.encode("ascii")
            if placeholder in data:
                data = data.replace(placeholder, binding.value.encode("utf-8"))
        return data


    def _authorize(
        self,
        client: socket.socket,
        host: str,
        port: int,
        method: str,
        token: str | None,
    ) -> bool:
        if not self.policy.permits(host):
            self._deny(client, host, port)
            return False
        matched = bool(token) and token == self.attribution_token
        if self.require_attribution and not matched:
            self._record_attribution(
                host, port, method, matched=False, token_seen=bool(token)
            )
            _respond(
                client,
                407,
                "Proxy Authentication Required",
                "The sandbox proxy requires its attribution token.",
                headers=(("Proxy-Authenticate", 'Basic realm="DeepCode sandbox"'),),
            )
            return False
        self._record_attribution(
            host, port, method, matched=matched, token_seen=bool(token)
        )
        return True


    def _record_attribution(
        self, host: str, port: int, method: str, *, matched: bool, token_seen: bool
    ) -> None:
        with self._lock:
            if len(self.attributed) < _MAX_VIOLATIONS:
                self.attributed.append(
                    AttributionRecord(
                        host=host,
                        port=port,
                        method=method,
                        matched=matched,
                        token_seen=token_seen,
                    )
                )


    def _deny(self, client: socket.socket, host: str, port: int) -> None:
        with self._lock:
            if len(self.violations) < _MAX_VIOLATIONS:
                self.violations.append((host, port))
        logger.warning("Sandbox network policy blocked {}:{}", host, port)
        _respond(
            client,
            403,
            "Forbidden",
            f"Blocked by the DeepCode sandbox network policy: {host}:{port}.",
        )


def _body_rewritable(lines: list[bytes]) -> bool:
    """Whether a body may be buffered and rewritten without breaking its framing.

    Only identity-encoded bodies without trailer/digest integrity headers are
    rewritten; anything else is forwarded byte-for-byte (the placeholder then
    simply fails upstream authentication — the real secret never leaks).
    """

    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if not sep:
            continue
        header = name.strip().lower()
        if header == b"content-encoding":
            codings = [part.strip().lower() for part in value.split(b",")]
            if any(coding not in (b"", b"identity") for coding in codings):
                return False
        if header in (
            b"trailer",
            b"x-amz-trailer",
            b"x-amz-decoded-content-length",
            b"content-md5",
            b"digest",
            b"content-digest",
            b"repr-digest",
            b"x-amz-content-sha256",
        ) or header.startswith(b"x-amz-checksum-"):
            return False
    return True


def _content_length(lines: list[bytes]) -> int | None:
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"content-length":
            text = value.strip()
            if not text.isdigit():
                raise ValueError("malformed content-length")
            return int(text)
    return None


def _is_chunked(lines: list[bytes]) -> bool:
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"transfer-encoding":
            if b"chunked" in value.lower():
                return True
    return False


def _read_exact(client: socket.socket, rest: bytes, length: int) -> bytes | None:
    if length <= 0:
        return b""
    buffer = bytearray(rest[:length])
    while len(buffer) < length:
        try:
            chunk = client.recv(min(64 * 1024, length - len(buffer)))
        except (socket.timeout, ssl.SSLWantReadError):
            return None
        except OSError:
            return None
        if not chunk:
            return None
        buffer.extend(chunk)
    return bytes(buffer)


def _respond(
    client: socket.socket,
    status: int,
    reason: str,
    message: str,
    headers: tuple[tuple[str, str], ...] = (),
) -> None:
    body = (message + "\n").encode("utf-8")
    extra = "".join(f"{name}: {value}\r\n" for name, value in headers)
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        f"{extra}"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    try:
        client.sendall(head + body)
    except OSError:
        pass
