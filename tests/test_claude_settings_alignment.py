"""Claude Code permission rules in ``.claude/settings.json`` are honoured.

The compatibility layer has three rules with security weight:

1. ``deny > ask > allow`` is fixed and cannot be reordered by the files.
2. A Bash rule is matched per simple command: an allow only covers a compound
   line when every part is covered, and a prefix allow never covers an opaque
   construct such as ``$(...)``.
3. Project settings are trust-gated; only the user file loads unconditionally.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.domain.execution_security import ApprovalPolicy
from core.harness.claude_settings import (
    load_claude_permission_settings,
    parse_claude_permission_rule,
    parse_claude_permission_rules,
)
from core.harness.permissions import (
    PermissionDecision,
    PermissionEngine,
    PermissionMode,
    PermissionRule,
)

ALLOW = PermissionDecision.ALLOW
ASK = PermissionDecision.ASK
DENY = PermissionDecision.DENY


def _rules(**blocks):
    return load_from_lists(**blocks)


def load_from_lists(allow=(), ask=(), deny=(), default_mode=None):
    from core.harness.claude_settings import ClaudePermissionSettings

    return ClaudePermissionSettings(
        allow=parse_claude_permission_rules(allow),
        ask=parse_claude_permission_rules(ask),
        deny=parse_claude_permission_rules(deny),
        default_mode=default_mode,
        sources=("test",),
    )


def _engine(claude, *, mode=PermissionMode.DEFAULT, cwd="/w", native=None, **kwargs):
    return PermissionEngine(
        mode=mode,
        rules=native or [],
        cwd=cwd,
        approval_policy=kwargs.pop("approval_policy", ApprovalPolicy.ON_REQUEST),
        protect_sensitive_paths=kwargs.pop("protect_sensitive_paths", True),
        claude_rules=claude,
        **kwargs,
    )


def _decide(engine, tool, **args):
    decision, _ = engine.evaluate(tool, args)
    return decision


# ---- parsing ---------------------------------------------------------------


def test_rule_parsing_prefix_exact_bare_and_mcp():
    prefix = parse_claude_permission_rule("Bash(git diff:*)")
    assert prefix is not None and prefix.prefix and prefix.argument == "git diff"
    exact = parse_claude_permission_rule("Bash(git status)")
    assert exact is not None and not exact.prefix and exact.argument == "git status"
    bare = parse_claude_permission_rule("Read")
    assert bare is not None and bare.argument is None
    mcp = parse_claude_permission_rule("mcp__github__get_issue")
    assert mcp is not None and mcp.tool == "mcp__github__get_issue"
    assert parse_claude_permission_rule("not a rule ((") is None


def test_unknown_tool_rules_are_ignored():
    assert parse_claude_permission_rule("ImaginaryThing(*)") is None


# ---- precedence ------------------------------------------------------------


def test_deny_beats_ask_and_allow():
    claude = load_from_lists(
        allow=["Bash"],
        ask=["Bash(rm:*)"],
        deny=["Bash(rm -rf:*)"],
    )
    engine = _engine(claude, mode=PermissionMode.FULL_AUTO)
    assert _decide(engine, "bash", command="rm -rf build") is DENY


def test_ask_beats_allow():
    claude = load_from_lists(allow=["Bash"], ask=["Bash(git push:*)"])
    engine = _engine(claude, mode=PermissionMode.FULL_AUTO)
    assert _decide(engine, "bash", command="git push origin main") is ASK


def test_allow_applies_without_a_native_rule():
    claude = load_from_lists(allow=["Bash(git status)"])
    engine = _engine(claude, mode=PermissionMode.DEFAULT)
    assert _decide(engine, "bash", command="git status") is ALLOW
    assert _decide(engine, "bash", command="git commit -m x") is ASK


def test_native_rules_keep_precedence():
    claude = load_from_lists(allow=["Bash"])
    engine = _engine(
        claude,
        mode=PermissionMode.FULL_AUTO,
        native=[PermissionRule("bash", "*", DENY)],
    )
    assert _decide(engine, "bash", command="ls") is DENY


# ---- Bash segment matching -------------------------------------------------


def test_prefix_allow_does_not_cover_compound_line():
    claude = load_from_lists(allow=["Bash(git diff:*)"])
    engine = _engine(claude, mode=PermissionMode.FULL_AUTO)
    assert _decide(engine, "bash", command="git diff HEAD") is ALLOW
    # The trailing destructive command is not covered: it falls through to the
    # mode default, which asks (full_auto has no implicit gate, so ALLOW would
    # be wrong only if the segment were silently allowed -- assert ASK instead
    # by using the default mode).
    default_engine = _engine(claude, mode=PermissionMode.DEFAULT)
    assert _decide(default_engine, "bash", command="git diff HEAD") is ALLOW
    assert (
        _decide(default_engine, "bash", command="git diff HEAD && rm -rf /")
        is ASK
    )


def test_compound_line_allowed_when_every_segment_is_covered():
    claude = load_from_lists(allow=["Bash(git diff:*)", "Bash(git log:*)"])
    engine = _engine(claude, mode=PermissionMode.DEFAULT)
    assert _decide(engine, "bash", command="git diff HEAD && git log -3") is ALLOW


def test_opaque_command_construct_is_never_prefix_allowed():
    claude = load_from_lists(allow=["Bash(git diff:*)"])
    engine = _engine(claude, mode=PermissionMode.DEFAULT)
    assert _decide(engine, "bash", command="git diff; $(rm -rf /)") is ASK
    # Deny still sees the apparent segment.
    deny = load_from_lists(deny=["Bash(rm:*)"])
    assert _decide(_engine(deny, mode=PermissionMode.FULL_AUTO), "bash", command="git diff; $(rm -rf /)") is DENY


def test_deny_prefix_matches_any_segment():
    claude = load_from_lists(deny=["Bash(rm:*)"])
    engine = _engine(claude, mode=PermissionMode.FULL_AUTO)
    assert _decide(engine, "bash", command="echo hi && rm -rf build") is DENY


# ---- path rules ------------------------------------------------------------


def test_path_glob_allows_inside_and_not_outside(tmp_path: Path):
    cwd = str(tmp_path)
    claude = load_from_lists(allow=["Read(./src/**)"])
    engine = _engine(claude, mode=PermissionMode.DEFAULT, cwd=cwd)
    inside = str(tmp_path / "src" / "a.ts")
    outside = str(tmp_path / "secrets.txt")
    assert _decide(engine, "read", file_path=inside) is ALLOW
    assert _decide(engine, "read", file_path="src/a.ts") is ALLOW
    assert _decide(engine, "read", file_path=outside) is ASK


def test_path_traversal_does_not_match_allow_glob(tmp_path: Path):
    cwd = str(tmp_path)
    claude = load_from_lists(allow=["Read(./src/**)"])
    engine = _engine(claude, mode=PermissionMode.DEFAULT, cwd=cwd)
    assert _decide(engine, "read", file_path="src/../secrets.txt") is ASK


def test_sensitive_path_denylist_still_wins():
    claude = load_from_lists(allow=["Read"])
    engine = _engine(claude, mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert _decide(engine, "read", file_path="/home/u/.ssh/id_rsa") is DENY


def test_allow_cannot_cover_a_hook_config_write(tmp_path: Path):
    claude = load_from_lists(allow=["Write(./.claude/settings.json)"])
    engine = _engine(claude, mode=PermissionMode.FULL_AUTO, cwd=str(tmp_path))
    assert _decide(engine, "write", file_path=".claude/settings.json") is ASK


def test_allow_cannot_lift_plan_mode():
    claude = load_from_lists(allow=["Bash", "Write", "Read"])
    engine = _engine(
        claude, mode=PermissionMode.PLAN, cwd="/w", read_only_tools=frozenset({"read"})
    )
    # Plan mode is a read-only upper bound: an allow rule covers read, but
    # neither shell (not read-only) nor writes may run.
    assert _decide(engine, "read", file_path="/w/a.txt") is ALLOW
    assert _decide(engine, "bash", command="git status") is DENY
    assert _decide(engine, "write", file_path="/w/a.txt") is DENY


# ---- MCP -------------------------------------------------------------------


def test_mcp_server_rule_covers_its_tools():
    claude = load_from_lists(allow=["mcp__github"])
    engine = _engine(claude, mode=PermissionMode.DEFAULT)
    assert _decide(engine, "mcp__github__get_issue", number=1) is ALLOW
    assert _decide(engine, "mcp__sentry__list_issues") is ASK


# ---- loading and trust -----------------------------------------------------


def test_user_settings_load_but_project_settings_need_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "claude-home"
    workspace = tmp_path / "project"
    (home).mkdir()
    (workspace / ".claude").mkdir(parents=True)
    (home / "settings.json").write_text(
        json.dumps(
            {
                "permissions": {
                    "allow": ["Bash(git status)"],
                    "defaultMode": "default",
                }
            }
        ),
        encoding="utf-8",
    )
    (workspace / ".claude" / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash(rm:*)"]}}),
        encoding="utf-8",
    )
    (workspace / ".claude" / "settings.local.json").write_text(
        json.dumps({"permissions": {"deny": ["Read(./.env*)"]}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))

    untrusted = load_claude_permission_settings(str(workspace), project_trusted=False)
    assert [rule.raw for rule in untrusted.allow] == ["Bash(git status)"]
    assert untrusted.deny == ()
    assert untrusted.default_mode == "default"

    trusted = load_claude_permission_settings(str(workspace), project_trusted=True)
    assert {rule.raw for rule in trusted.allow} == {"Bash(git status)", "Bash(rm:*)"}
    assert [rule.raw for rule in trusted.deny] == ["Read(./.env*)"]


def test_malformed_settings_file_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "claude-home"
    home.mkdir()
    (home / "settings.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    loaded = load_claude_permission_settings(str(tmp_path), project_trusted=True)
    assert loaded.empty


def test_additional_directories_resolve_and_follow_project_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "claude-home"
    workspace = tmp_path / "project"
    home.mkdir()
    (workspace / ".claude").mkdir(parents=True)
    shared = tmp_path / "shared"
    shared.mkdir()
    (home / "settings.json").write_text(
        json.dumps(
            {
                "permissions": {
                    "additionalDirectories": ["../shared", "~/libs", "../shared"]
                }
            }
        ),
        encoding="utf-8",
    )
    (workspace / ".claude" / "settings.json").write_text(
        json.dumps({"permissions": {"additionalDirectories": ["./vendor"]}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))

    untrusted = load_claude_permission_settings(str(workspace), project_trusted=False)
    assert untrusted.additional_directories == (
        str(shared.resolve()),
        str((Path.home() / "libs").resolve()),
    )

    trusted = load_claude_permission_settings(str(workspace), project_trusted=True)
    assert trusted.additional_directories == (
        str(shared.resolve()),
        str((Path.home() / "libs").resolve()),
        str((workspace / "vendor").resolve()),
    )


def test_claude_bash_deny_applies_to_powershell():
    claude = load_from_lists(deny=["Bash(Remove-Item:*)"])
    engine = _engine(claude, mode=PermissionMode.FULL_AUTO)
    decision = _decide(
        engine,
        "powershell",
        command="Remove-Item -Recurse -Force C:\\temp\\x",
    )
    assert decision is DENY


def test_claude_bash_allow_covers_powershell():
    claude = load_from_lists(allow=["Bash(Get-ChildItem:*)"])
    engine = _engine(claude, mode=PermissionMode.DEFAULT)
    decision = _decide(engine, "powershell", command="Get-ChildItem .")
    assert decision is ALLOW
