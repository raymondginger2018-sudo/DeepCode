"""Shared constants/types for network_sandbox and its split modules."""

from __future__ import annotations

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


@dataclass(frozen=True)
class AttributionRecord:
    """One authorized request seen by the proxy, with attribution outcome."""

    host: str
    port: int
    method: str
    matched: bool
    token_seen: bool


class BodyBudgetExceeded(Exception):
    """A buffered request body exceeded its byte or concurrency budget."""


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


_MAX_VIOLATIONS = 200
