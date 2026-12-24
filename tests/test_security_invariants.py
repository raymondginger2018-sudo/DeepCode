"""Security invariants borrowed from Grok Build's write-deny / trust model."""

from __future__ import annotations

from core.harness.permissions import is_hook_config_path
from core.harness.write_scope import is_protected_metadata_path


def test_claude_control_plane_is_protected_metadata():
    assert is_protected_metadata_path(".claude/settings.json") is True
    assert is_protected_metadata_path(".claude/settings.local.json") is True
    assert is_protected_metadata_path(".claude/hooks/pre.sh") is True
    assert is_protected_metadata_path(".claude/hooks") is True
    # Ordinary project notes under .claude stay writable.
    assert is_protected_metadata_path(".claude/notes.md") is False


def test_deepcode_control_plane_remains_protected_and_scratch_stays_writable():
    assert is_protected_metadata_path(".deepcode/hooks.json") is True
    assert is_protected_metadata_path(".deepcode/hooks/a.json") is True
    assert is_protected_metadata_path(".deepcode/settings.json") is True
    assert is_protected_metadata_path(".deepcode/progress.md") is False
    assert is_protected_metadata_path(".git/config") is True


def test_hook_config_paths_cover_local_settings_and_hooks_dir():
    assert is_hook_config_path("/home/u/proj/.deepcode/hooks.json") is True
    assert is_hook_config_path("/home/u/proj/.claude/settings.json") is True
    assert is_hook_config_path("/home/u/proj/.claude/settings.local.json") is True
    assert is_hook_config_path("/home/u/proj/.claude/hooks/run.sh") is True
    assert is_hook_config_path("/home/u/proj/src/app.py") is False


def test_project_hooks_and_claude_settings_stay_trust_gated(tmp_path, monkeypatch):
    # Project hook declarations are untrusted until the workspace is trusted,
    # while the user-level directory is not part of the project digest.
    from core.harness.claude_settings import load_claude_permission_settings
    from core.harness.hooks.trust import declaration_digest

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty-claude-home"))
    workspace = tmp_path / "proj"
    workspace.mkdir()
    claude_dir = workspace / ".claude"
    claude_dir.mkdir()
    (claude_dir / "settings.json").write_text(
        '{"permissions": {"allow": ["Bash(*)"]}}', encoding="utf-8"
    )
    untrusted = load_claude_permission_settings(str(workspace), project_trusted=False)
    trusted = load_claude_permission_settings(str(workspace), project_trusted=True)
    # The untrusted checkout cannot grant itself Bash(*); the trusted one can.
    assert untrusted.allow == ()
    assert trusted.allow

    digest_a = declaration_digest(str(workspace))
    hooks_file = workspace / ".deepcode" / "hooks.json"
    hooks_file.parent.mkdir()
    hooks_file.write_text(
        '{"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "echo a"}]}]}}',
        encoding="utf-8",
    )
    digest_b = declaration_digest(str(workspace))
    hooks_file.write_text(
        '{"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "echo b"}]}]}}',
        encoding="utf-8",
    )
    digest_c = declaration_digest(str(workspace))
    assert len({digest_a, digest_b, digest_c}) == 3
