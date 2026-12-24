"""Secret value shapes, credential env-path denies, and hardened git env."""

from __future__ import annotations

from core.harness.env_sanitize import (
    credential_paths_from_env,
    is_secret_env_value,
    log_scrubbed_env,
    scrubbed_parent_env,
)
from core.harness.permissions import sensitive_locations_with_env
from core.safe_git import safe_git_env


def _fake_openai_key() -> str:
    return "s" + "k-" + "a" * 24


def _fake_aws_key() -> str:
    return "AK" + "IA" + "A" * 16


def _fake_pem() -> str:
    return "-----BEGIN " + "PRIVATE KEY-----\nMII..."


def test_value_shaped_secrets_are_detected_regardless_of_name(monkeypatch):
    assert is_secret_env_value(_fake_openai_key())
    assert is_secret_env_value(_fake_aws_key())
    assert is_secret_env_value("https://user:pass@example.com/path")
    assert is_secret_env_value(_fake_pem())
    assert not is_secret_env_value("hello world")
    assert not is_secret_env_value("")


def test_scrubbed_env_drops_value_shaped_secret(monkeypatch):
    monkeypatch.setenv("HARMLESS_NAME", _fake_openai_key())
    monkeypatch.setenv("MY_API_KEY", "value")
    monkeypatch.setenv("NORMAL", "ok")
    env = scrubbed_parent_env()
    assert "HARMLESS_NAME" not in env
    assert "MY_API_KEY" not in env
    assert env.get("NORMAL") == "ok"


def test_keep_target_env_is_an_explicit_escape_hatch(monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "value")
    monkeypatch.setenv("DEEPCODE_KEEP_TARGET_ENV", "MY_API_KEY")
    assert scrubbed_parent_env().get("MY_API_KEY") == "value"


def test_explicit_extra_env_merges_after_the_scrub(monkeypatch):
    monkeypatch.setenv("KEEP_ME", "ok")
    env = scrubbed_parent_env(
        {"FORWARDED": "value", "SNEAKY_TOKEN": "gh" + "p_" + "a" * 30}
    )
    assert env["FORWARDED"] == "value"
    assert env["SNEAKY_TOKEN"].endswith("a" * 30)  # explicit forward is deliberate


def test_credential_paths_from_env_finds_dirs(tmp_path):
    secret_file = tmp_path / "aws_creds"
    secret_file.write_text("[default]\n", encoding="utf-8")
    env = {
        "AWS_SHARED_CREDENTIALS_FILE": str(secret_file),
        "DOCKER_CONFIG": str(tmp_path),
        "NOT_A_SECRET": str(tmp_path),
        "URL_TOKEN": "https://example.com/a",
    }
    paths = credential_paths_from_env(env)
    assert str(tmp_path).lower() in {p.lower() for p in paths}


def test_sensitive_locations_include_env_named_credentials(tmp_path, monkeypatch):
    secret_dir = tmp_path / "kube"
    secret_dir.mkdir()
    monkeypatch.setenv("KUBECONFIG", str(secret_dir / "config"))
    (secret_dir / "config").write_text("apiVersion: v1", encoding="utf-8")
    locations = {p.lower() for p in sensitive_locations_with_env()}
    assert str(secret_dir).lower() in locations


def test_log_scrubbed_env_redacts_secrets():
    summary = log_scrubbed_env(
        {"MY_TOKEN": "abc", "LEAK": _fake_aws_key(), "PATH": "/usr/bin"}
    )
    assert summary["MY_TOKEN"] == "<redacted>"
    assert summary["LEAK"] == "<redacted>"
    assert summary["PATH"] == "/usr/bin"


def test_safe_git_env_hardens_injected_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/tmp/evil-hooks")
    env = safe_git_env()
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_PAGER"] == "cat"
    assert env["GIT_EXTERNAL_DIFF"] == ""
    assert isinstance(env["GIT_CONFIG_COUNT"], str)
    count = int(env["GIT_CONFIG_COUNT"])
    pairs = {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(count)
    }
    assert pairs["core.hooksPath"] != "/tmp/evil-hooks"
    assert pairs["core.fsmonitor"] == "false"
    assert pairs["protocol.ext.allow"] == "never"
    assert pairs["credential.helper"] == ""
