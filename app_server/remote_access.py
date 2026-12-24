"""Opt-in remote access for the loopback DeepCode service.

The service always listens on loopback. Reaching it from a phone or another
machine requires two explicit opt-ins:

* ``DEEPCODE_REMOTE_ACCESS=1`` with one or more ``DEEPCODE_REMOTE_HOSTS``
  (``host`` or ``host:port`` values) — the Host/Origin allowlist a reverse
  proxy or tunnel presents. ``DEEPCODE_REMOTE_ORIGINS`` adds exact origins.
* A tunnel or reverse proxy the user runs themselves (Cloudflare Tunnel,
  ``ssh -L``, Tailscale, …). DeepCode never opens a public listener.

Browsers still authenticate the ordinary way: ``deepcode service link
--public-url https://<tunnel-host>`` mints a single-use, 60-second ticket; the
link exchanges it for a 12-hour in-memory session scoped to that origin.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

ENV_ENABLED = "DEEPCODE_REMOTE_ACCESS"
ENV_HOSTS = "DEEPCODE_REMOTE_HOSTS"
ENV_ORIGINS = "DEEPCODE_REMOTE_ORIGINS"

_TRUTHY = {"1", "true", "yes", "on"}


def _entries(raw: str | None) -> tuple[str, ...]:
    values: list[str] = []
    for part in (raw or "").split(","):
        value = part.strip().lower().rstrip("/")
        if value and value not in values:
            values.append(value)
    return tuple(values)


def _host_header_parts(header: str) -> tuple[str, int | None] | None:
    """Parse a Host header into (hostname, explicit port), or None if invalid."""
    if any(character in header for character in "/\\@?#"):
        return None
    try:
        parsed = urlsplit("//" + header)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not hostname or parsed.path not in ("", "/"):
        return None
    return hostname.lower(), port


def _origin_allows_host(origin: str, header: str) -> bool:
    """Whether a Host header names the same host/port as an allowed origin."""
    if "://" not in origin:
        return False
    try:
        parsed = urlsplit(origin)
        origin_host = parsed.hostname
        origin_port = parsed.port
    except ValueError:
        return False
    if not origin_host:
        return False
    header_parts = _host_header_parts(header)
    if header_parts is None:
        return False
    header_host, header_port = header_parts
    if header_host != origin_host.lower():
        return False
    scheme = parsed.scheme.lower()
    default_port = {"http": 80, "https": 443, "ws": 80, "wss": 443}.get(scheme)
    if origin_port is None:
        if header_port is None:
            return True
        return default_port is not None and header_port == default_port
    effective_header_port = header_port if header_port is not None else default_port
    return effective_header_port == origin_port


@dataclass(frozen=True)
class RemoteAccessConfig:
    """Host/Origin allowlist for an explicitly enabled remote surface."""

    enabled: bool = False
    hosts: tuple[str, ...] = ()
    origins: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> RemoteAccessConfig:
        source = os.environ if env is None else env
        enabled = (source.get(ENV_ENABLED) or "").strip().lower() in _TRUTHY
        hosts = _entries(source.get(ENV_HOSTS))
        origins = _entries(source.get(ENV_ORIGINS))
        if enabled and not hosts and not origins:
            raise ValueError(
                f"{ENV_ENABLED}=1 requires {ENV_HOSTS} "
                f"(and/or {ENV_ORIGINS}) naming the tunnel host"
            )
        return cls(enabled=enabled, hosts=hosts, origins=origins)

    def allows_host(self, host_header: str, port: int) -> bool:
        """Validate one Host header; disabled mode keeps the exact loopback."""
        header = (host_header or "").strip().lower()
        if not header:
            return False
        if not self.enabled:
            return header == f"127.0.0.1:{port}"
        if header in {
            f"127.0.0.1:{port}",
            f"localhost:{port}",
            f"[::1]:{port}",
        }:
            return True
        for entry in self.hosts:
            if header == entry:
                return True
            if ":" not in entry and header.rsplit(":", 1)[0] == entry:
                return True
        for origin in self.origins:
            if _origin_allows_host(origin, header):
                return True
        return False

    def allows_origin(self, origin: str, host_header: str, port: int) -> bool:
        """Validate one Origin header against the allowlist and this request."""
        normalized = (origin or "").strip().lower().rstrip("/")
        if not normalized:
            return False
        if not self.enabled:
            return normalized == f"http://127.0.0.1:{port}"
        if normalized in {
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
        }:
            return True
        if normalized in self.origins:
            return True
        host = (host_header or "").strip().lower()
        return bool(host) and normalized in {
            f"http://{host}",
            f"https://{host}",
        }

    def connect_sources(self, port: int) -> tuple[str, ...]:
        """CSP ``connect-src`` hosts: loopback plus every configured host."""
        sources = [f"ws://127.0.0.1:{port}"]
        if self.enabled:
            for entry in (*self.hosts, *self.origins):
                host = (
                    urlsplit(entry).netloc.lower() if "://" in entry else entry
                )
                for scheme in ("ws", "wss"):
                    value = f"{scheme}://{host}"
                    if host and value not in sources:
                        sources.append(value)
        return tuple(sources)

    def public_status(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "hosts": list(self.hosts),
            "origins": list(self.origins),
            "listener": "loopback",
        }


def content_security_policy(port: int, remote: RemoteAccessConfig) -> str:
    connect = " ".join(("'self'", *remote.connect_sources(port)))
    return (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self' data:; "
        "worker-src 'self' blob:; "
        f"connect-src {connect}; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'"
    )


__all__ = [
    "ENV_ENABLED",
    "ENV_HOSTS",
    "ENV_ORIGINS",
    "RemoteAccessConfig",
    "content_security_policy",
]
