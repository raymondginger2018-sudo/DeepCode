"""DNS resolved-address guard for the egress proxy (sandbox-runtime pattern)."""

from __future__ import annotations

import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness import network_sandbox
from core.harness.network_sandbox import (
    EgressProxy,
    NetworkPolicy,
    ResolvedAddressBlocked,
    resolve_guarded,
    resolved_address_blocked,
)


def _read_until_closed(client: socket.socket) -> bytes:
    data = b""
    while True:
        chunk = client.recv(4096)
        if not chunk:
            return data
        data += chunk


def test_resolved_address_guard_blocks_local_and_metadata_answers() -> None:
    blocked = [
        ("example.com", "127.0.0.1"),
        ("allowed.example", "169.254.169.254"),
        ("allowed.example", "::1"),
        ("allowed.example", "::ffff:127.0.0.1"),
        ("allowed.example", "0.0.0.0"),
        ("allowed.example", "fe80::1%eth0"),
        ("allowed.example", "224.0.0.1"),
        ("allowed.example", "not-an-ip"),
    ]
    for host, address in blocked:
        assert resolved_address_blocked(host, address), (host, address)

    allowed = [
        ("example.com", "93.184.216.34"),
        ("example.com", "2606:2800:220:1:248:1893:25c8:1946"),
        ("localhost", "127.0.0.1"),
        ("127.0.0.1", "127.0.0.1"),
    ]
    for host, address in allowed:
        assert not resolved_address_blocked(host, address), (host, address)


def test_resolve_guarded_validates_every_answer() -> None:
    def public_resolver(host, port, *_args):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800::1", port, 0, 0)),
        ]

    addresses = resolve_guarded("example.com", 443, resolver=public_resolver)
    assert len(addresses) == 2
    assert addresses[0][1][0] == "93.184.216.34"

    def rebinding_resolver(host, port, *_args):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    try:
        resolve_guarded("allowed.example", 443, resolver=rebinding_resolver)
    except ResolvedAddressBlocked as exc:
        assert "127.0.0.1" in str(exc)
    else:  # pragma: no cover - guard must fail closed
        raise AssertionError("mixed public/loopback answers must be rejected")

    def empty_resolver(host, port, *_args):
        return []

    try:
        resolve_guarded("allowed.example", 443, resolver=empty_resolver)
    except OSError:
        pass
    else:  # pragma: no cover
        raise AssertionError("empty resolution must fail")


def test_proxy_denies_dns_rebinding_with_403(monkeypatch) -> None:
    def blocked(_host, _port):
        raise ResolvedAddressBlocked("allowed.example resolved to blocked address 127.0.0.1")

    monkeypatch.setattr(network_sandbox, "resolve_guarded", blocked)
    proxy = EgressProxy(
        NetworkPolicy(allow_network=True, allowed_domains=("allowed.example",))
    ).start()
    try:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(
                b"CONNECT allowed.example:443 HTTP/1.1\r\n"
                b"Host: allowed.example\r\n\r\n"
            )
            response = _read_until_closed(client)
        assert response.startswith(b"HTTP/1.1 403")
        assert b"blocked address 127.0.0.1" in response
    finally:
        proxy.stop()
