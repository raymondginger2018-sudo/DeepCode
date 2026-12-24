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

__all__ = [
    "PROXY_ATTRIBUTION_TOKEN_ENV_KEY",
    "PROXY_CA_CERT_ENV_KEYS",
    "AttributionRecord",
    "BodyBudget",
    "BodyBudgetExceeded",
    "EgressProxy",
    "MitmAuthority",
    "NetworkPolicy",
    "ResolvedAddressBlocked",
    "SecretBinding",
    "loopback_host",
    "proxy_environment",
    "resolve_guarded",
    "resolved_address_blocked",
]

# A request head larger than this is refused rather than buffered without
# bound; real proxied requests are far smaller.
_MAX_HEAD_BYTES = 64 * 1024
# How long a relay may sit idle before it is torn down.
_RELAY_IDLE_SECONDS = 120
# Bound the violation list so a misbehaving client cannot grow it forever.
_MAX_VIOLATIONS = 200

# Body budget defaults, matching Codex's network-proxy: eight requests may
# each buffer up to 16 MiB at once.
DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_CONCURRENT_BODIES = 8
_BODY_SLOT_WAIT_SECONDS = 5.0

# Environment variable that carries the proxy's attribution token into the
# child (and the CA bundle variables handed to clients when MITM is on).
PROXY_ATTRIBUTION_TOKEN_ENV_KEY = "DEEPCODE_SANDBOX_PROXY_TOKEN"
PROXY_CA_CERT_ENV_KEYS = (
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
)


def loopback_host(host: str) -> bool:
    """Whether ``host`` names this machine (no traffic leaves it)."""

    candidate = host.strip().strip("[]").rstrip(".").lower()
    if not candidate:
        return False
    if candidate == "localhost" or candidate.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


class ResolvedAddressBlocked(OSError):
    """A hostname resolved to a local, link-local or otherwise unsafe address."""


def resolved_address_blocked(host: str, address: str) -> bool:
    """Whether a DNS answer for ``host`` must not be dialed.

    Pattern from Anthropic's ``sandbox-runtime`` resolved-address-guard: the
    hostname allow-list alone is bypassable by DNS rebinding (``allowed.example``
    resolving to ``127.0.0.1`` or the cloud metadata address).  A loopback
    *host* is exempt because it never leaves the machine; every other host must
    resolve only to public, global-scope unicast addresses.
    """

    if loopback_host(host):
        return False
    try:
        ip = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    )


def resolve_guarded(
    host: str,
    port: int,
    *,
    resolver=socket.getaddrinfo,
) -> list[tuple[int, tuple]]:
    """Resolve ``host`` once and validate every answer before connecting.

    Returning the resolved sockaddrs lets the caller connect to the validated
    address instead of re-resolving, closing the check-then-connect race.
    Raises :class:`ResolvedAddressBlocked` if any answer is unsafe.
    """

    infos = resolver(host, port, 0, socket.SOCK_STREAM)
    validated: list[tuple[int, tuple]] = []
    for family, _type, _proto, _canon, sockaddr in infos:
        address = str(sockaddr[0])
        if resolved_address_blocked(host, address):
            raise ResolvedAddressBlocked(
                f"{host} resolved to blocked address {address}"
            )
        validated.append((family, sockaddr))
    if not validated:
        raise OSError(f"no addresses resolved for {host}")
    return validated


@dataclass(frozen=True)
class NetworkPolicy:
    """What a sandboxed command may reach.

    ``allow_network=False`` denies every non-loopback destination.  When it is
    true, ``allowed_domains`` (if non-empty) is an allow-list and
    ``denied_domains`` always wins; an empty allow-list with network allowed
    means "any host except the denied ones", matching
    :func:`core.network.hostnames.is_domain_allowed`.
    """

    allow_network: bool = False
    allowed_domains: tuple[str, ...] = ()
    denied_domains: tuple[str, ...] = ()

    def permits(self, host: str) -> bool:
        """Whether a connection to ``host`` is allowed."""

        if loopback_host(host):
            # Cannot leave the machine, so the egress policy does not apply.
            return True
        if not self.allow_network:
            return False
        return is_domain_allowed(
            host,
            allowed_domains=self.allowed_domains,
            blocked_domains=self.denied_domains,
        )


@dataclass(frozen=True)
class SecretBinding:
    """A placeholder the sandboxed child sees in place of a real secret.

    The child receives :attr:`placeholder` through :attr:`env_name` (defaults
    to :attr:`name`) when :attr:`inject_env` is true.  After the proxy has
    authorized the destination host, it replaces the placeholder bytes with
    :attr:`value` in request header lines and in identity-encoded bodies.
    ``hosts`` scopes the binding to an allow-list of hosts; empty means any
    destination the policy permits.  The real value is hidden from ``repr``
    and never logged.
    """

    name: str
    value: str = field(repr=False)
    placeholder: str = ""
    hosts: tuple[str, ...] = ()
    env_name: str = ""
    inject_env: bool = True

    def __post_init__(self) -> None:
        placeholder = self.placeholder or f"deepcode-secret-{uuid.uuid4().hex}"
        object.__setattr__(self, "placeholder", placeholder)
        if not self.value:
            raise ValueError("SecretBinding requires a non-empty value")
        if not (16 <= len(placeholder) <= 256) or not placeholder.isascii():
            raise ValueError(
                "secret placeholders must be opaque ASCII markers of 16 to 256 bytes"
            )
        if not str(self.name or self.env_name or "").strip():
            raise ValueError("SecretBinding requires a name or env_name")

    def applies(self, host: str) -> bool:
        """Whether this binding may be substituted for a request to ``host``."""

        if not self.hosts:
            return True
        return is_domain_allowed(
            host, allowed_domains=self.hosts, blocked_domains=()
        )


class BodyBudgetExceeded(Exception):
    """A buffered request body exceeded its byte or concurrency budget."""


class BodyBudget:
    """Bounds how many request bodies the proxy buffers and how large they are.

    ``slot()`` waits up to ``wait_seconds`` for one of ``max_concurrent``
    buffer slots; ``check_size()`` rejects a body larger than
    ``max_body_bytes``.  Both raise :class:`BodyBudgetExceeded` rather than
    buffering without bound.
    """

    def __init__(
        self,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT_BODIES,
        wait_seconds: float = _BODY_SLOT_WAIT_SECONDS,
    ) -> None:
        if max_body_bytes <= 0 or max_concurrent <= 0:
            raise ValueError("body budget limits must be positive")
        self.max_body_bytes = max_body_bytes
        self.max_concurrent = max_concurrent
        self.wait_seconds = wait_seconds
        self._slots = threading.BoundedSemaphore(max_concurrent)
        self._lock = threading.Lock()
        self._in_flight = 0
        self.buffered_requests = 0
        self.rejected_requests = 0

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def check_size(self, size: int) -> None:
        if size > self.max_body_bytes:
            with self._lock:
                self.rejected_requests += 1
            raise BodyBudgetExceeded(
                f"request body of {size} bytes exceeds the sandbox proxy "
                f"budget of {self.max_body_bytes} bytes"
            )

    @contextmanager
    def slot(self):
        if not self._slots.acquire(timeout=self.wait_seconds):
            with self._lock:
                self.rejected_requests += 1
            raise BodyBudgetExceeded("request buffer capacity unavailable")
        with self._lock:
            self._in_flight += 1
            self.buffered_requests += 1
        try:
            yield
        finally:
            with self._lock:
                self._in_flight -= 1
            self._slots.release()


def proxy_environment(
    port: int,
    *,
    attribution_token: str | None = None,
    embed_credentials: bool = False,
    secrets: tuple[SecretBinding, ...] = (),
    ca_cert_path: str | None = None,
) -> dict[str, str]:
    """Environment that points proxy-aware clients at a loopback proxy.

    ``NO_PROXY`` is set empty on purpose: an inherited exclusion (``localhost``,
    a corporate ``.internal``) would let a client bypass the gate.  Loopback
    stays usable because :class:`NetworkPolicy` permits it.

    When ``attribution_token`` is given it is exported as
    :data:`PROXY_ATTRIBUTION_TOKEN_ENV_KEY` (and, with
    ``embed_credentials=True``, as the proxy URL's user-info so standard
    clients send it in ``Proxy-Authorization``).  Secret bindings export their
    placeholders, and ``ca_cert_path`` points the common CA-bundle variables
    at the proxy's certificate when HTTPS inspection is active.
    """

    if attribution_token and embed_credentials:
        url = f"http://deepcode:{attribution_token}@127.0.0.1:{port}"
    else:
        url = f"http://127.0.0.1:{port}"
    env = {
        "HTTP_PROXY": url,
        "HTTPS_PROXY": url,
        "ALL_PROXY": url,
        "http_proxy": url,
        "https_proxy": url,
        "all_proxy": url,
        "NO_PROXY": "",
        "no_proxy": "",
        # Node's fetch does not read the proxy variables without this opt-in;
        # older runtimes ignore the unknown name.
        "NODE_USE_ENV_PROXY": "1",
    }
    if attribution_token:
        env[PROXY_ATTRIBUTION_TOKEN_ENV_KEY] = attribution_token
    for binding in secrets:
        if binding.inject_env:
            env[binding.env_name or binding.name] = binding.placeholder
    if ca_cert_path:
        for name in PROXY_CA_CERT_ENV_KEYS:
            env[name] = ca_cert_path
    return env


@dataclass(frozen=True)
class AttributionRecord:
    """One authorized request seen by the proxy, with attribution outcome."""

    host: str
    port: int
    method: str
    matched: bool
    token_seen: bool


class MitmAuthority:
    """Ephemeral local CA + per-host leaf certificates for HTTPS inspection.

    Created only when a proxy is started with ``mitm=True``.  The CA private
    key stays in memory; the CA certificate PEM is written to a private temp
    directory (``0o700``) so clients can be pointed at it through the CA-bundle
    environment variables.  Leaf certificates and keys are minted per host on
    first use and cleaned up with the directory by :meth:`cleanup`.
    """

    def __init__(self, directory: str, ca_cert_path: str, ca_cert, ca_key) -> None:
        self._directory = directory
        self.ca_cert_path = ca_cert_path
        self._ca_cert = ca_cert
        self._ca_key = ca_key
        self._lock = threading.Lock()
        self._contexts: dict[str, ssl.SSLContext] = {}

    @classmethod
    def create(cls) -> "MitmAuthority":
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.x509.oid import NameOID
        except ImportError as exc:  # pragma: no cover - dependency is installed here
            raise RuntimeError(
                "HTTPS inspection needs the 'cryptography' package"
            ) from exc
        directory = tempfile.mkdtemp(prefix="deepcode-proxy-ca-")
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        now = datetime.datetime.now(datetime.timezone.utc)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "DeepCode Sandbox Proxy"),
            ]
        )
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(
                x509.BasicConstraints(ca=True, path_length=0), critical=True
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        cert_path = os.path.join(directory, "ca.pem")
        with open(cert_path, "wb") as handle:
            handle.write(cert.public_bytes(serialization.Encoding.PEM))
        try:
            os.chmod(cert_path, 0o644)
        except OSError:
            pass
        return cls(directory, cert_path, cert, key)

    def server_context(self, host: str) -> ssl.SSLContext:
        """TLS server context presenting a freshly minted certificate for ``host``."""

        key = host.strip().strip("[]").rstrip(".").lower()
        with self._lock:
            cached = self._contexts.get(key)
        if cached is not None:
            return cached
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        now = datetime.datetime.now(datetime.timezone.utc)
        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        try:
            san = x509.IPAddress(ipaddress.ip_address(key))
        except ValueError:
            san = x509.DNSName(key)
        leaf = (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, key[:64])])
            )
            .issuer_name(self._ca_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None), critical=True
            )
            .add_extension(x509.SubjectAlternativeName([san]), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self._ca_key.public_key()
                ),
                critical=False,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=True,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(self._ca_key, hashes.SHA256())
        )
        token = uuid.uuid4().hex
        cert_path = os.path.join(self._directory, f"leaf-{token}.pem")
        key_path = os.path.join(self._directory, f"leaf-{token}.key")
        with open(cert_path, "wb") as handle:
            handle.write(leaf.public_bytes(serialization.Encoding.PEM))
        with open(key_path, "wb") as handle:
            handle.write(
                leaf_key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=cert_path, keyfile=key_path)
        with self._lock:
            self._contexts[key] = context
        return context

    def cleanup(self) -> None:
        shutil.rmtree(self._directory, ignore_errors=True)


@dataclass
class EgressProxy:
    """A per-command loopback HTTP(S) proxy enforcing a :class:`NetworkPolicy`.

    ``start()`` binds an ephemeral loopback port and accepts connections until
    ``stop()``.  ``violations`` records blocked ``(host, port)`` pairs for
    diagnostics; values are hostnames and ports only.  ``attributed`` records
    authorized requests with whether they carried this proxy's attribution
    token.  ``secrets`` drive placeholder substitution, ``body_budget`` caps
    buffered request bodies, and ``mitm=True`` inspects HTTPS ``CONNECT``
    tunnels through an ephemeral CA (needs the ``cryptography`` package).
    """

    policy: NetworkPolicy
    secrets: tuple[SecretBinding, ...] = ()
    body_budget: BodyBudget = field(default_factory=BodyBudget)
    attribution_token: str = field(default_factory=lambda: f"dcp-{uuid.uuid4().hex}")
    require_attribution: bool = False
    mitm: bool = False
    upstream_ssl_context: ssl.SSLContext | None = field(default=None, repr=False)
    violations: list[tuple[str, int]] = field(default_factory=list)
    attributed: list[AttributionRecord] = field(default_factory=list)
    _listener: socket.socket | None = field(default=None, init=False, repr=False)
    _thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _connections: set[socket.socket] = field(
        default_factory=set, init=False, repr=False
    )
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _port: int = field(default=0, init=False, repr=False)
    _ca: MitmAuthority | None = field(default=None, init=False, repr=False)

    # -- lifecycle -----------------------------------------------------------

    @property
    def port(self) -> int:
        return self._port

    @property
    def ca_cert_path(self) -> str | None:
        return self._ca.ca_cert_path if self._ca is not None else None

    def start(self) -> "EgressProxy":
        ca: MitmAuthority | None = None
        if self.mitm:
            ca = MitmAuthority.create()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(64)
            # Short: cleanup joins this thread, so a closed listener must not
            # delay the end of a command by a full second.
            listener.settimeout(0.2)
        except OSError:
            listener.close()
            if ca is not None:
                ca.cleanup()
            raise
        self._ca = ca
        self._listener = listener
        self._port = listener.getsockname()[1]
        self._thread = threading.Thread(
            target=self._accept_loop, name="deepcode-egress-proxy", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            listener, self._listener = self._listener, None
            connections = list(self._connections)
            self._connections.clear()
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                connection.close()
            except OSError:
                pass
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        ca, self._ca = self._ca, None
        if ca is not None:
            ca.cleanup()

    def environment(self) -> dict[str, str]:
        return proxy_environment(
            self._port,
            attribution_token=self.attribution_token,
            embed_credentials=self.require_attribution,
            secrets=self.secrets,
            ca_cert_path=self.ca_cert_path,
        )

    # -- accept loop ---------------------------------------------------------

    def _accept_loop(self) -> None:
        listener = self._listener
        if listener is None:
            return
        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                client, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not self._track(client):
                try:
                    client.close()
                except OSError:
                    pass
                continue
            threading.Thread(
                target=self._serve,
                args=(client,),
                name="deepcode-egress-client",
                daemon=True,
            ).start()

    def _track(self, connection: socket.socket) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._connections.add(connection)
            return True

    def _untrack(self, connection: socket.socket) -> None:
        with self._lock:
            self._connections.discard(connection)

    # -- request handling ----------------------------------------------------

    def _serve(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(30)
            head, rest = _read_head(client)
            if head is None:
                return
            lines = head.split(b"\r\n")
            try:
                method, target, version = (
                    lines[0].decode("iso-8859-1").split(" ", 2)
                )
            except ValueError:
                _respond(client, 400, "Bad Request", "Malformed request line.")
                return
            token = _extract_attribution_token(lines)
            if method.upper() == "CONNECT":
                upstream = self._handle_connect(client, target, token)
            else:
                upstream, payload = self._handle_http(
                    client, method, target, version, lines, rest, token
                )
                if upstream is None:
                    return
                if payload:
                    upstream.sendall(payload)
            if upstream is not None:
                _relay(client, upstream)
        except OSError:
            pass
        except Exception as exc:  # noqa: BLE001 - a proxy must not crash on input
            logger.debug("egress proxy client failed: {}", exc)
        finally:
            for connection in (client, upstream):
                if connection is not None:
                    self._untrack(connection)
                    try:
                        connection.close()
                    except OSError:
                        pass

    def _handle_connect(
        self, client: socket.socket, target: str, token: str | None = None
    ) -> socket.socket | None:
        host, port = _split_host_port(target, default=443)
        if host is None:
            _respond(client, 400, "Bad Request", "Malformed CONNECT target.")
            return None
        if not self._authorize(client, host, port, "CONNECT", token):
            return None
        if self.mitm and self._ca is not None:
            self._handle_connect_mitm(client, host, port)
            return None
        upstream = _connect(client, host, port)
        if upstream is None:
            return None
        try:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        except OSError:
            upstream.close()
            return None
        return upstream

    def _handle_connect_mitm(
        self, client: socket.socket, host: str, port: int
    ) -> None:
        """Terminate TLS for a permitted CONNECT and proxy one HTTP exchange."""

        upstream = _connect(client, host, port)
        if upstream is None:
            return
        try:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        except OSError:
            upstream.close()
            return
        tls_client: ssl.SSLSocket | None = None
        tls_upstream: ssl.SSLSocket | None = None
        try:
            authority = self._ca
            if authority is None:
                return
            tls_client = authority.server_context(host).wrap_socket(
                client, server_side=True
            )
            self._untrack(client)
            self._track(tls_client)
            upstream_ctx = self.upstream_ssl_context or ssl.create_default_context()
            tls_upstream = upstream_ctx.wrap_socket(upstream, server_hostname=host)
            tls_client.settimeout(30)
            tls_upstream.settimeout(_RELAY_IDLE_SECONDS)
            head, rest = _read_head(tls_client)
            if head is None:
                return
            lines = head.split(b"\r\n")
            try:
                method, target, version = (
                    lines[0].decode("iso-8859-1").split(" ", 2)
                )
            except ValueError:
                _respond(tls_client, 400, "Bad Request", "Malformed request line.")
                return
            built = self._prepare_request(
                tls_client,
                method,
                target,
                version,
                lines,
                rest,
                preauthorized=(host, port),
            )
            if built is None:
                return
            _host, _port, payload = built
            tls_upstream.sendall(payload)
            _relay_response(tls_client, tls_upstream)
        except (OSError, ssl.SSLError) as exc:
            logger.debug("egress proxy HTTPS inspection failed: {}", exc)
        finally:
            for connection in (tls_client, tls_upstream, upstream):
                if connection is not None:
                    self._untrack(connection)
                    try:
                        connection.close()
                    except OSError:
                        pass

    def _handle_http(
        self,
        client: socket.socket,
        method: str,
        target: str,
        version: str,
        lines: list[bytes],
        rest: bytes,
        token: str | None = None,
    ) -> tuple[socket.socket | None, bytes]:
        built = self._prepare_request(
            client, method, target, version, lines, rest, attribution_token=token
        )
        if built is None:
            return None, b""
        host, port, payload = built
        upstream = _connect(client, host, port)
        if upstream is None:
            return None, b""
        return upstream, payload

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


def _connect(
    client: socket.socket, host: str, port: int
) -> socket.socket | None:
    try:
        addresses = resolve_guarded(host, port)
    except ResolvedAddressBlocked as exc:
        logger.warning("Sandbox network policy blocked DNS answer: {}", exc)
        _respond(
            client,
            403,
            "Forbidden",
            f"Blocked by the DeepCode sandbox network policy: {exc}.",
        )
        return None
    except OSError as exc:
        _respond(
            client,
            502,
            "Bad Gateway",
            f"The sandbox proxy could not resolve {host}:{port}: {exc}.",
        )
        return None
    last_error: OSError | None = None
    for family, sockaddr in addresses:
        upstream = socket.socket(family, socket.SOCK_STREAM)
        upstream.settimeout(15)
        try:
            upstream.connect(sockaddr)
            return upstream
        except OSError as exc:
            last_error = exc
            try:
                upstream.close()
            except OSError:
                pass
    _respond(
        client,
        502,
        "Bad Gateway",
        f"The sandbox proxy could not connect to {host}:{port}: {last_error}.",
    )
    return None


def _split_host_port(target: str, *, default: int) -> tuple[str | None, int]:
    value = target.strip()
    if not value:
        return None, default
    if value.startswith("["):
        closing = value.find("]")
        if closing < 0:
            return None, default
        host = value[1:closing]
        remainder = value[closing + 1 :]
        if remainder.startswith(":"):
            try:
                return host, int(remainder[1:])
            except ValueError:
                return None, default
        return host, default
    if value.count(":") == 1:
        host, raw_port = value.rsplit(":", 1)
        try:
            return host, int(raw_port)
        except ValueError:
            return None, default
    return value, default


def _extract_attribution_token(lines: list[bytes]) -> str | None:
    """Read the proxy attribution token from request headers, if any."""

    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if not sep:
            continue
        header = name.strip().lower()
        text = value.strip().decode("iso-8859-1")
        if header == b"proxy-authorization":
            if text.lower().startswith("basic "):
                try:
                    decoded = base64.b64decode(text[6:].strip()).decode(
                        "utf-8", "replace"
                    )
                except Exception:  # noqa: BLE001 - malformed auth is just absent
                    return None
                _user, _sep, token = decoded.partition(":")
                return token or None
            scheme, _sep, token = text.partition(" ")
            if scheme.lower() in {"deepcode", "bearer"}:
                return token.strip() or None
        elif header == b"x-deepcode-proxy-token":
            return text or None
    return None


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


def _read_head(client: socket.socket) -> tuple[bytes | None, bytes]:
    buffer = bytearray()
    while b"\r\n\r\n" not in buffer:
        try:
            chunk = client.recv(4096)
        except (socket.timeout, ssl.SSLWantReadError):
            return None, b""
        if not chunk:
            return None, b""
        buffer.extend(chunk)
        if len(buffer) > _MAX_HEAD_BYTES:
            _respond(client, 431, "Request Header Fields Too Large", "Head too large.")
            return None, b""
    head, _, rest = bytes(buffer).partition(b"\r\n\r\n")
    return head, rest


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


def _relay(client: socket.socket, upstream: socket.socket) -> None:
    """Copy bytes in both directions until both sides close (or go idle)."""

    client.settimeout(_RELAY_IDLE_SECONDS)
    upstream.settimeout(_RELAY_IDLE_SECONDS)
    selector = selectors.DefaultSelector()
    selector.register(client, selectors.EVENT_READ, upstream)
    selector.register(upstream, selectors.EVENT_READ, client)
    open_sides = 2
    try:
        while open_sides:
            try:
                events = selector.select(timeout=_RELAY_IDLE_SECONDS)
            except OSError:
                break
            if not events:
                break
            for key, _ in events:
                source = key.fileobj
                destination = key.data
                try:
                    data = source.recv(64 * 1024)
                except OSError:
                    data = b""
                if data:
                    try:
                        destination.sendall(data)
                    except OSError:
                        return
                    continue
                try:
                    selector.unregister(source)
                except (KeyError, ValueError):
                    pass
                open_sides -= 1
                try:
                    destination.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
    finally:
        selector.close()


def _relay_response(client: ssl.SSLSocket, upstream: ssl.SSLSocket) -> None:
    """Copy an upstream HTTPS response to the client until upstream closes."""

    while True:
        try:
            data = upstream.recv(64 * 1024)
        except ssl.SSLWantReadError:
            continue
        except OSError:
            return
        if not data:
            return
        try:
            client.sendall(data)
        except OSError:
            return
