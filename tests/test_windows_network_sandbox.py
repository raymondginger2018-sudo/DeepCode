"""Windows network sandbox: policy, loopback proxy, and wiring."""

from __future__ import annotations

import base64
import os
import queue
import socket
import ssl
import subprocess
import sys
import threading

import pytest

from core.harness.network_sandbox import (
    BodyBudget,
    BodyBudgetExceeded,
    EgressProxy,
    MitmAuthority,
    NetworkPolicy,
    PROXY_ATTRIBUTION_TOKEN_ENV_KEY,
    PROXY_CA_CERT_ENV_KEYS,
    SecretBinding,
    loopback_host,
    proxy_environment,
)


def _read_until_closed(sock: socket.socket) -> bytes:
    chunks = bytearray()
    sock.settimeout(5)
    while True:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            break
        if not chunk:
            break
        chunks.extend(chunk)
    return bytes(chunks)


def _echo_server() -> tuple[socket.socket, int]:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def serve() -> None:
        try:
            connection, _ = server.accept()
        except OSError:
            return
        with connection:
            try:
                while True:
                    data = connection.recv(4096)
                    if not data:
                        return
                    connection.sendall(data)
            except OSError:
                return
        server.close()

    threading.Thread(target=serve, daemon=True).start()
    return server, port


def test_loopback_is_recognised_in_every_spelling() -> None:
    for host in ("127.0.0.1", "127.1.2.3", "::1", "[::1]", "localhost", "api.localhost"):
        assert loopback_host(host), host
    for host in ("example.com", "10.0.0.1", "localhost.example.com", ""):
        assert not loopback_host(host), host


def test_policy_denies_external_and_permits_loopback() -> None:
    policy = NetworkPolicy(allow_network=False)
    assert policy.permits("127.0.0.1")
    assert policy.permits("localhost")
    assert not policy.permits("example.com")
    assert not policy.permits("10.0.0.1")


def test_policy_domain_lists_deny_wins_and_matches_subdomains() -> None:
    policy = NetworkPolicy(
        allow_network=True,
        allowed_domains=("example.com",),
        denied_domains=("blocked.example.com",),
    )
    assert policy.permits("example.com")
    assert policy.permits("api.example.com")
    assert not policy.permits("evil.example.net")
    assert not policy.permits("blocked.example.com")
    # An open network with only deny rules permits everything else.
    assert NetworkPolicy(allow_network=True, denied_domains=("x.test",)).permits(
        "example.com"
    )
    # A malformed host fails closed.
    assert not NetworkPolicy(allow_network=True).permits("bad host")


def test_proxy_environment_points_every_client_variable_at_loopback() -> None:
    env = proxy_environment(43210)
    assert env["HTTP_PROXY"] == "http://127.0.0.1:43210"
    assert env["https_proxy"] == env["HTTPS_PROXY"] == env["ALL_PROXY"]
    # No inherited exclusion may punch a hole through the gate.
    assert env["NO_PROXY"] == "" and env["no_proxy"] == ""
    assert env["NODE_USE_ENV_PROXY"] == "1"


def test_proxy_denies_connect_without_contacting_the_host() -> None:
    proxy = EgressProxy(NetworkPolicy(allow_network=False)).start()
    try:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(b"CONNECT blocked.invalid:443 HTTP/1.1\r\nHost: blocked.invalid\r\n\r\n")
            response = _read_until_closed(client)
        assert response.startswith(b"HTTP/1.1 403")
        assert b"blocked.invalid" in response
        assert proxy.violations == [("blocked.invalid", 443)]
    finally:
        proxy.stop()


def test_proxy_tunnels_loopback_connect() -> None:
    server, echo_port = _echo_server()
    proxy = EgressProxy(NetworkPolicy(allow_network=False)).start()
    try:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(
                f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\n\r\n".encode()
            )
            header = b""
            while b"\r\n\r\n" not in header:
                chunk = client.recv(4096)
                assert chunk
                header += chunk
            assert header.startswith(b"HTTP/1.1 200")
            client.sendall(b"ping")
            received = b""
            while len(received) < 4:
                chunk = client.recv(4096)
                assert chunk
                received += chunk
            assert received == b"ping"
    finally:
        proxy.stop()
        server.close()


def test_proxy_denies_plain_http_absolute_form() -> None:
    proxy = EgressProxy(NetworkPolicy(allow_network=False)).start()
    try:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(
                b"GET http://blocked.invalid/x HTTP/1.1\r\nHost: blocked.invalid\r\n\r\n"
            )
            response = _read_until_closed(client)
        assert response.startswith(b"HTTP/1.1 403")
        assert proxy.violations == [("blocked.invalid", 80)]
    finally:
        proxy.stop()


def test_proxy_rejects_relative_http_requests() -> None:
    proxy = EgressProxy(NetworkPolicy(allow_network=True)).start()
    try:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(b"GET /local HTTP/1.1\r\nHost: example.com\r\n\r\n")
            response = _read_until_closed(client)
        assert response.startswith(b"HTTP/1.1 400")
    finally:
        proxy.stop()


def _requires_job_backend() -> None:
    from core.harness.sandbox import sandbox_backend

    if sandbox_backend() != "job":  # pragma: no cover - non-Windows machines
        pytest.skip("Windows Job Object backend is not active")


def test_wrap_starts_the_proxy_only_when_the_network_is_gated() -> None:
    _requires_job_backend()
    from core.harness.sandbox import SandboxPolicy, wrap_argv_command

    open_network = wrap_argv_command(
        ["cmd", "/c", "echo hi"],
        SandboxPolicy(allow_network=True),
    )
    assert open_network.proxy is None
    assert open_network.extra_env == {}
    open_network.cleanup()

    gated = wrap_argv_command(
        ["cmd", "/c", "echo hi"],
        SandboxPolicy(allow_network=False),
    )
    try:
        assert gated.proxy is not None
        assert "127.0.0.1" in gated.extra_env["HTTPS_PROXY"]
        assert "--" in gated.argv
    finally:
        gated.cleanup()
    assert gated.proxy is None
    assert gated.extra_env == {}


def test_child_process_receives_the_proxy_environment(tmp_path) -> None:
    _requires_job_backend()
    from core.harness.sandbox import build_exec_command

    wrapped = build_exec_command(
        argv=[
            sys.executable,
            "-c",
            "import os; print(os.environ.get('HTTPS_PROXY', ''))",
        ],
        workspace=tmp_path,
        allow_network=False,
        enabled=True,
    )
    try:
        environment = dict(os.environ)
        environment.update(wrapped.extra_env)
        proc = subprocess.run(
            wrapped.argv,
            env=environment,
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert proc.returncode == 0, proc.stderr
        assert "https_proxy".upper() in proc.stdout.upper() or "127.0.0.1" in proc.stdout
        assert f"127.0.0.1:{wrapped.proxy.port}" in proc.stdout
    finally:
        wrapped.cleanup()


def test_env_domain_lists_gate_an_open_network(tmp_path, monkeypatch) -> None:
    _requires_job_backend()
    from core.harness.sandbox import build_exec_command

    monkeypatch.setenv(
        "DEEPCODE_SANDBOX_ALLOWED_DOMAINS", "example.com, api.example.com;x.test"
    )
    monkeypatch.delenv("DEEPCODE_SANDBOX_DENIED_DOMAINS", raising=False)
    wrapped = build_exec_command(
        argv=[sys.executable, "-c", "print(1)"],
        workspace=tmp_path,
        allow_network=True,
        enabled=True,
    )
    try:
        assert wrapped.proxy is not None
        assert wrapped.proxy.policy.allowed_domains == (
            "example.com",
            "api.example.com",
            "x.test",
        )
        assert "127.0.0.1" in wrapped.extra_env["HTTP_PROXY"]
    finally:
        wrapped.cleanup()


def test_proxy_start_failure_is_fatal_not_silently_unfenced(monkeypatch) -> None:
    _requires_job_backend()
    from core.harness import sandbox

    def explode(self):
        raise OSError("port unavailable")

    monkeypatch.setattr(sandbox.EgressProxy, "start", explode)
    with pytest.raises(OSError, match="refusing to run with the network unfenced"):
        sandbox.wrap_argv_command(
            ["cmd", "/c", "echo hi"], sandbox.SandboxPolicy(allow_network=False)
        )


def test_bash_tool_hands_the_egress_proxy_to_the_command(tmp_path, monkeypatch) -> None:
    """The primary bash tool honours the operator env switch end to end."""
    _requires_job_backend()
    import asyncio

    from core.harness.tools.shell import BashTool

    monkeypatch.setenv("DEEPCODE_SANDBOX_NO_NETWORK", "1")
    monkeypatch.delenv("DEEPCODE_SANDBOX_ALLOWED_DOMAINS", raising=False)
    monkeypatch.delenv("DEEPCODE_SANDBOX_DENIED_DOMAINS", raising=False)
    command = (
        f'"{sys.executable}" -c '
        '"import os; print(os.environ.get(\'HTTPS_PROXY\', \'\'))"'
    )
    tool = BashTool(str(tmp_path), sandbox_enabled=True)

    result = asyncio.run(tool.execute(command=command))

    assert "http://127.0.0.1:" in str(result), str(result)
    assert not getattr(result, "is_error", False), str(result)


# -- Codex-inspired proxy hardening: secrets, budget, attribution, MITM --


def _read_http_request(conn: socket.socket) -> bytes:
    conn.settimeout(5)
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data.extend(chunk)
    head, _, body = bytes(data).partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"content-length":
            length = int(value.strip())
    while len(body) < length:
        chunk = conn.recv(4096)
        if not chunk:
            break
        body += chunk
    return head + b"\r\n\r\n" + body


def _http_capture_once() -> tuple[socket.socket, int, "queue.Queue[bytes]"]:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    captured: queue.Queue[bytes] = queue.Queue()

    def serve() -> None:
        try:
            connection, _ = server.accept()
        except OSError:
            server.close()
            return
        with connection:
            try:
                request = _read_http_request(connection)
                captured.put(request)
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                    b"Connection: close\r\n\r\nok"
                )
            except OSError:
                pass
        server.close()

    threading.Thread(target=serve, daemon=True).start()
    return server, port, captured


def _https_capture_once(
    server_context: ssl.SSLContext,
) -> tuple[socket.socket, int, "queue.Queue[bytes]"]:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    captured: queue.Queue[bytes] = queue.Queue()

    def serve() -> None:
        try:
            connection, _ = server.accept()
        except OSError:
            server.close()
            return
        try:
            with server_context.wrap_socket(connection, server_side=True) as tls:
                request = _read_http_request(tls)
                captured.put(request)
                tls.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                    b"Connection: close\r\n\r\nok"
                )
        except (OSError, ssl.SSLError):
            pass
        finally:
            server.close()

    threading.Thread(target=serve, daemon=True).start()
    return server, port, captured


def _secret_binding(**overrides) -> SecretBinding:
    values = dict(
        name="API_TOKEN",
        value="real-secret-value-123",
        placeholder="deepcode-secret-placeholder-0001",
        hosts=("127.0.0.1",),
    )
    values.update(overrides)
    return SecretBinding(**values)


def test_secret_binding_hides_value_and_substitutes_after_policy_check() -> None:
    binding = _secret_binding()
    assert binding.value not in repr(binding)
    server, upstream_port, captured = _http_capture_once()
    proxy = EgressProxy(
        NetworkPolicy(allow_network=False), secrets=(binding,)
    ).start()
    try:
        env = proxy.environment()
        assert env["API_TOKEN"] == binding.placeholder
        # The default proxy URL stays bare; attribution rides the env var.
        assert env["HTTPS_PROXY"] == f"http://127.0.0.1:{proxy.port}"
        body = b"token=deepcode-secret-placeholder-0001"
        request = (
            f"POST http://127.0.0.1:{upstream_port}/submit HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{upstream_port}\r\n"
            f"Authorization: Bearer {binding.placeholder}\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode() + body
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(request)
            response = _read_until_closed(client)
        assert response.startswith(b"HTTP/1.1 200")
        seen = captured.get(timeout=5)
        assert b"Authorization: Bearer real-secret-value-123" in seen
        assert b"token=real-secret-value-123" in seen
        assert binding.placeholder.encode() not in seen
    finally:
        proxy.stop()
        server.close()


def test_secret_binding_stays_a_placeholder_for_unlisted_hosts() -> None:
    binding = _secret_binding(hosts=("api.example.com",))
    server, upstream_port, captured = _http_capture_once()
    proxy = EgressProxy(
        NetworkPolicy(allow_network=False), secrets=(binding,)
    ).start()
    try:
        request = (
            f"GET http://127.0.0.1:{upstream_port}/x HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{upstream_port}\r\n"
            f"Authorization: Bearer {binding.placeholder}\r\n\r\n"
        ).encode()
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(request)
            _read_until_closed(client)
        seen = captured.get(timeout=5)
        assert binding.placeholder.encode() in seen
        assert b"real-secret-value-123" not in seen
    finally:
        proxy.stop()
        server.close()


def test_body_budget_rejects_oversize_body_with_413() -> None:
    budget = BodyBudget(max_body_bytes=16)
    server, upstream_port, _captured = _http_capture_once()
    proxy = EgressProxy(
        NetworkPolicy(allow_network=False), body_budget=budget
    ).start()
    try:
        request = (
            f"POST http://127.0.0.1:{upstream_port}/big HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{upstream_port}\r\n"
            f"Content-Length: 100\r\n\r\n" + "x" * 100
        ).encode()
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(request)
            response = _read_until_closed(client)
        assert response.startswith(b"HTTP/1.1 413")
        assert budget.rejected_requests >= 1
        assert budget.buffered_requests == 0
    finally:
        proxy.stop()
        server.close()


def test_body_budget_slot_times_out_when_saturated() -> None:
    budget = BodyBudget(max_body_bytes=64, max_concurrent=1, wait_seconds=0.05)
    with budget.slot():
        assert budget.in_flight == 1
        with pytest.raises(BodyBudgetExceeded, match="capacity"):
            with budget.slot():
                pass
    assert budget.in_flight == 0
    with pytest.raises(BodyBudgetExceeded, match="exceeds"):
        budget.check_size(65)


def test_attribution_token_is_injected_stripped_and_recorded() -> None:
    server, upstream_port, captured = _http_capture_once()
    proxy = EgressProxy(NetworkPolicy(allow_network=False)).start()
    try:
        env = proxy.environment()
        token = env[PROXY_ATTRIBUTION_TOKEN_ENV_KEY]
        assert token == proxy.attribution_token
        basic = base64.b64encode(f"deepcode:{token}".encode()).decode()
        request = (
            f"GET http://127.0.0.1:{upstream_port}/x HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{upstream_port}\r\n"
            f"Proxy-Authorization: Basic {basic}\r\n\r\n"
        ).encode()
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(request)
            _read_until_closed(client)
        seen = captured.get(timeout=5)
        assert b"proxy-authorization" not in seen.lower()
        assert proxy.attributed[-1].matched is True
        assert proxy.attributed[-1].host == "127.0.0.1"
    finally:
        proxy.stop()
        server.close()


def test_require_attribution_answers_407_and_embeds_credentials() -> None:
    proxy = EgressProxy(
        NetworkPolicy(allow_network=False), require_attribution=True
    ).start()
    try:
        env = proxy.environment()
        assert env["HTTP_PROXY"].startswith("http://deepcode:")
        assert proxy.attribution_token in env["HTTP_PROXY"]
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(
                b"CONNECT blocked.invalid:443 HTTP/1.1\r\n"
                b"Host: blocked.invalid:443\r\n\r\n"
            )
            # Policy deny wins before the attribution check.
            response = _read_until_closed(client)
        assert response.startswith(b"HTTP/1.1 403")
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(
                b"GET http://127.0.0.1:1/x HTTP/1.1\r\nHost: 127.0.0.1:1\r\n\r\n"
            )
            response = _read_until_closed(client)
        assert response.startswith(b"HTTP/1.1 407")
        assert b"Proxy-Authenticate" in response
    finally:
        proxy.stop()


def test_mitm_substitutes_secret_inside_https_tunnel() -> None:
    upstream_ca = MitmAuthority.create()
    binding = _secret_binding()
    upstream_ctx = ssl.create_default_context(cafile=upstream_ca.ca_cert_path)
    server, upstream_port, captured = _https_capture_once(
        upstream_ca.server_context("127.0.0.1")
    )
    proxy = EgressProxy(
        NetworkPolicy(allow_network=False),
        secrets=(binding,),
        mitm=True,
        upstream_ssl_context=upstream_ctx,
    ).start()
    try:
        proxy_ca_path = proxy.ca_cert_path
        assert proxy_ca_path and os.path.exists(proxy_ca_path)
        env = proxy.environment()
        for key in PROXY_CA_CERT_ENV_KEYS:
            assert env[key] == proxy_ca_path
        client_ctx = ssl.create_default_context(cafile=proxy_ca_path)
        body = b"token=deepcode-secret-placeholder-0001"
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as raw:
            raw.sendall(
                f"CONNECT 127.0.0.1:{upstream_port} HTTP/1.1\r\n\r\n".encode()
            )
            header = b""
            while b"\r\n\r\n" not in header:
                header += raw.recv(4096)
            assert header.startswith(b"HTTP/1.1 200")
            with client_ctx.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                tls.sendall(
                    (
                        "POST /v1/submit HTTP/1.1\r\n"
                        "Host: 127.0.0.1\r\n"
                        f"Authorization: Bearer {binding.placeholder}\r\n"
                        f"Content-Length: {len(body)}\r\n\r\n"
                    ).encode()
                    + body
                )
                response = bytearray()
                while True:
                    try:
                        chunk = tls.recv(4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    response.extend(chunk)
        assert bytes(response).startswith(b"HTTP/1.1 200")
        seen = captured.get(timeout=5)
        assert seen.startswith(b"POST /v1/submit HTTP/1.1")
        assert b"Authorization: Bearer real-secret-value-123" in seen
        assert b"token=real-secret-value-123" in seen
        assert binding.placeholder.encode() not in seen
    finally:
        proxy.stop()
        server.close()
        upstream_ca.cleanup()
    assert proxy_ca_path and not os.path.exists(proxy_ca_path)


def test_windows_policy_wires_secrets_and_mitm_into_the_proxy() -> None:
    _requires_job_backend()
    from core.harness.sandbox import SandboxPolicy, wrap_argv_command

    binding = _secret_binding()
    wrapped = wrap_argv_command(
        ["cmd", "/c", "echo hi"],
        SandboxPolicy(
            allow_network=True,
            proxy_secrets=(binding,),
            proxy_mitm=False,
        ),
    )
    try:
        assert wrapped.proxy is not None
        assert wrapped.proxy.secrets == (binding,)
        assert wrapped.extra_env["API_TOKEN"] == binding.placeholder
    finally:
        wrapped.cleanup()
