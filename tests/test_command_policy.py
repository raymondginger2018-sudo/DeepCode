"""File-based command policy: global + project merge, fail-safe, Windows paths."""

from __future__ import annotations

from core.harness.command_guard import (
    is_backslash_subdir_executable,
    screen_all,
)
from core.harness.command_policy import (
    load_policy,
    screen_command_policy,
)


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    return home


def test_global_policy_blocks_binary_and_pattern(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _write(
        home / "command_policy.yaml",
        "block:\n  - curl\n  - nc\nblock_patterns:\n  - '\\bgit\\s+push\\b'\n",
    )
    assert screen_command_policy("curl https://example.com") is not None
    assert "blocked binary" in screen_command_policy("nc -l 9000")
    assert screen_command_policy("git push origin main") is not None
    assert screen_command_policy("git status") is None


def test_project_policy_is_additive_and_cannot_remove_global(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _write(home / "command_policy.yaml", "block:\n  - curl\n")
    _write(workspace / ".deepcode" / "command_policy.yaml", "block:\n  - terraform\n")
    policy = load_policy(workspace)
    assert {"curl", "terraform"} <= set(policy.block)
    assert screen_command_policy("terraform apply", workspace=workspace) is not None
    assert screen_command_policy("curl x", workspace=workspace) is not None


def test_broken_project_policy_falls_back_to_global(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _write(home / "command_policy.yaml", "block:\n  - curl\n")
    _write(workspace / ".deepcode" / "command_policy.yaml", "block: [not closed")
    policy = load_policy(workspace)
    assert policy.block == frozenset({"curl"})
    assert any("unreadable command policy" in w for w in policy.warnings)
    assert screen_command_policy("curl x", workspace=workspace) is not None


def test_invalid_regex_is_reported_not_raised(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _write(home / "command_policy.yaml", "block_patterns:\n  - '([unclosed'\n")
    policy = load_policy()
    assert policy.block_patterns == ()
    assert any("invalid command policy pattern" in w for w in policy.warnings)


def test_allow_all_env_disables_policy(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _write(home / "command_policy.yaml", "block:\n  - curl\n")
    monkeypatch.setenv("DEEPCODE_ALLOW_ALL_COMMANDS", "1")
    assert screen_command_policy("curl x") is None


def test_windows_subdir_executable_detection():
    assert is_backslash_subdir_executable(".\\tools\\curl.exe")
    assert is_backslash_subdir_executable("bin/nc.exe") is False  # forward only
    assert is_backslash_subdir_executable("bin\\nc.exe")
    assert not is_backslash_subdir_executable("C:\\Windows\\curl.exe")
    assert not is_backslash_subdir_executable("\\\\server\\share\\curl.exe")
    assert not is_backslash_subdir_executable("curl")


def test_policy_applies_through_screen_all_even_when_not_strict(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _write(home / "command_policy.yaml", "block:\n  - wget\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.delenv("DEEPCODE_COMMAND_SCREEN", raising=False)
    assert screen_all("wget https://example.com/x", workspace=str(workspace)) is not None
