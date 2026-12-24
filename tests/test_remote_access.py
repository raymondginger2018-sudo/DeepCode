"""Opt-in remote access: allowlists, CSP, and ticket-bearing links."""

from types import SimpleNamespace

import pytest

from app_server.remote_access import (
    RemoteAccessConfig,
    content_security_policy,
)


def test_remote_access_is_off_by_default():
    config = RemoteAccessConfig.from_env({})

    assert config.enabled is False
    assert config.allows_host("127.0.0.1:3090", 3090) is True
    assert config.allows_host("localhost:3090", 3090) is False
    assert config.allows_host("phone.example.com", 3090) is False
    assert config.allows_origin("http://127.0.0.1:3090", "127.0.0.1:3090", 3090)
    assert not config.allows_origin(
        "https://phone.example.com", "phone.example.com", 3090
    )


def test_remote_access_requires_an_allowlist():
    with pytest.raises(ValueError):
        RemoteAccessConfig.from_env({"DEEPCODE_REMOTE_ACCESS": "1"})


def test_remote_access_allows_configured_tunnel_hosts():
    config = RemoteAccessConfig.from_env(
        {
            "DEEPCODE_REMOTE_ACCESS": "1",
            "DEEPCODE_REMOTE_HOSTS": "phone.example.com, tunnel.test:443",
        }
    )

    assert config.enabled is True
    assert config.allows_host("127.0.0.1:3090", 3090) is True
    assert config.allows_host("localhost:3090", 3090) is True
    # A bare host entry accepts the host with any port.
    assert config.allows_host("phone.example.com", 3090) is True
    assert config.allows_host("phone.example.com:8443", 3090) is True
    assert config.allows_host("tunnel.test:443", 3090) is True
    assert config.allows_host("tunnel.test:444", 3090) is False
    assert config.allows_host("evil.test", 3090) is False


def test_remote_origins_must_match_the_tunnel_or_be_explicit():
    config = RemoteAccessConfig.from_env(
        {
            "DEEPCODE_REMOTE_ACCESS": "1",
            "DEEPCODE_REMOTE_HOSTS": "phone.example.com",
            "DEEPCODE_REMOTE_ORIGINS": "https://app.example.com",
        }
    )

    assert config.allows_origin(
        "https://phone.example.com", "phone.example.com", 3090
    )
    assert config.allows_origin(
        "https://app.example.com", "phone.example.com", 3090
    )
    assert not config.allows_origin(
        "https://evil.example.com", "phone.example.com", 3090
    )


def test_origins_only_config_accepts_the_origin_host():
    config = RemoteAccessConfig.from_env(
        {
            "DEEPCODE_REMOTE_ACCESS": "1",
            "DEEPCODE_REMOTE_ORIGINS": (
                "https://app.example.com,https://api.example.com:8443"
            ),
        }
    )

    assert config.allows_host("app.example.com", 3090) is True
    assert config.allows_host("app.example.com:443", 3090) is True
    assert config.allows_host("app.example.com:8443", 3090) is False
    assert config.allows_host("api.example.com:8443", 3090) is True
    assert config.allows_host("api.example.com", 3090) is False
    assert config.allows_host("evil.example.com", 3090) is False
    assert config.allows_host("app.example.com:3090", 3090) is False


def test_csp_adds_tunnel_websockets_without_wildcards():
    config = RemoteAccessConfig.from_env(
        {
            "DEEPCODE_REMOTE_ACCESS": "1",
            "DEEPCODE_REMOTE_HOSTS": "phone.example.com",
            "DEEPCODE_REMOTE_ORIGINS": "https://app.example.com",
        }
    )
    policy = content_security_policy(3090, config)

    assert "ws://127.0.0.1:3090" in policy
    assert "wss://phone.example.com" in policy
    assert "wss://app.example.com" in policy
    assert "https:" not in policy


def test_browser_link_mints_a_single_use_ticket(monkeypatch):
    from cli import service_cli

    class _Files:
        def read(self):
            return (
                SimpleNamespace(
                    url="http://127.0.0.1:3090", instance_id="inst-1"
                ),
                "token",
            )

    class _Client:
        def __init__(self, _files):
            pass

        def call(self, method):
            assert method == "auth/issue"
            return {"ticket": "abc123", "expiresIn": 60}

    monkeypatch.setattr(service_cli, "ServiceClient", _Client)

    local = service_cli.browser_link(_Files())
    assert local["url"] == "http://127.0.0.1:3090/#ticket=abc123"

    remote = service_cli.browser_link(
        _Files(), public_url="https://phone.example.com/"
    )
    assert remote["url"] == "https://phone.example.com/#ticket=abc123"
    assert remote["remote"] is True
