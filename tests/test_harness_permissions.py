"""Tests for the P1 three-valued permission engine."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agent_setup import _wire_tool_permissions
from core.domain.execution_security import ApprovalPolicy
from core.harness.permissions import (
    PermissionDecision,
    PermissionEngine,
    PermissionMode,
    PermissionRule,
    make_engine,
    rules_from_config,
)
from core.harness.tools import default_coding_tools

ALLOW = PermissionDecision.ALLOW
ASK = PermissionDecision.ASK
DENY = PermissionDecision.DENY


def _decide(engine: PermissionEngine, tool: str, **args):
    decision, _reason = engine.evaluate(tool, args)
    return decision


# ---- non-overridable sensitive-path denylist -------------------------------


def test_denylist_blocks_ssh_read_even_in_full_auto():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert _decide(engine, "read_file", file_path="/home/u/.ssh/id_rsa") is DENY


def test_denylist_blocks_env_and_config_and_pem():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert _decide(engine, "read_file", file_path="/home/u/proj/.env") is DENY
    assert _decide(engine, "write_file", file_path="deepcode_config.json") is DENY
    assert _decide(engine, "read_file", file_path="/home/u/proj/server.pem") is DENY


def test_denylist_cannot_be_overridden_by_an_allow_rule():
    engine = PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        rules=[PermissionRule("*", "*", ALLOW)],
        cwd="/home/u/proj",
    )
    # Even a blanket allow rule loses to the denylist.
    assert _decide(engine, "read_file", file_path="/home/u/.aws/credentials") is DENY


def test_denylist_matches_relative_path_via_cwd():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    # ".env" resolves under cwd and is caught.
    assert _decide(engine, "write_file", file_path=".env") is DENY


def test_patch_paths_are_checked_by_central_sensitive_path_protection():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    patch = (
        "*** Begin Patch\n"
        "*** Update File: /home/u/.ssh/config\n"
        "@@\n-old\n+new\n"
        "*** End Patch\n"
    )

    assert _decide(engine, "apply_patch", patch=patch) is DENY


def test_sensitive_path_protection_can_only_be_disabled_centrally():
    engine = PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        cwd="/home/u/proj",
        protect_sensitive_paths=False,
    )

    assert _decide(engine, "write", file_path="/home/u/.ssh/config") is ALLOW


def test_ordinary_workspace_path_is_not_denylisted():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert _decide(engine, "write_file", file_path="src/model.py") is ALLOW


# ---- modes -----------------------------------------------------------------


def test_default_mode_reads_allow_writes_ask():
    engine = PermissionEngine(mode=PermissionMode.DEFAULT, cwd="/w")
    assert _decide(engine, "read_file", file_path="/w/a.py") is ALLOW
    assert _decide(engine, "write_file", file_path="/w/a.py") is ASK
    assert _decide(engine, "execute_bash", command="pytest") is ASK


def test_native_tool_read_only_metadata_drives_default_mode(tmp_path):
    engine = PermissionEngine(mode=PermissionMode.DEFAULT, cwd=str(tmp_path))
    registry = default_coding_tools(tmp_path)

    _wire_tool_permissions(registry, engine)

    assert _decide(engine, "read", file_path="a.py") is ALLOW
    assert _decide(engine, "grep", pattern="needle") is ALLOW
    assert _decide(engine, "web_fetch", url="https://example.com") is ALLOW
    assert _decide(engine, "write", file_path="a.py") is ASK
    assert _decide(engine, "bash", command="python -m unittest") is ASK


def test_plan_mode_denies_mutations_allows_reads():
    engine = PermissionEngine(mode=PermissionMode.PLAN, cwd="/w")
    assert _decide(engine, "grep", pattern="foo") is ALLOW
    assert _decide(engine, "write_file", file_path="/w/a.py") is DENY


def test_enforced_read_only_cannot_be_broadened_by_allow_rule():
    engine = PermissionEngine(
        mode=PermissionMode.PLAN,
        rules=[PermissionRule("write", "*", ALLOW)],
        cwd="/w",
        enforce_read_only=True,
    )

    decision, reason = engine.evaluate("write", {"file_path": "/w/a.py"})

    assert decision is DENY
    assert "cannot be enabled by rules" in reason


def test_legacy_plan_rule_override_remains_compatible():
    engine = PermissionEngine(
        mode=PermissionMode.PLAN,
        rules=[PermissionRule("write", "*", ALLOW)],
        cwd="/w",
    )

    assert _decide(engine, "write", file_path="/w/a.py") is ALLOW


def test_full_auto_allows_mutations_without_ask():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/w")
    assert _decide(engine, "write_file", file_path="/w/a.py") is ALLOW
    assert _decide(engine, "execute_bash", command="pytest") is ALLOW


def test_never_approval_policy_turns_explicit_ask_rule_into_deny():
    engine = PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        rules=[PermissionRule("bash", "git push *", ASK)],
        cwd="/w",
        approval_policy=ApprovalPolicy.NEVER,
    )

    decision, reason = engine.evaluate("bash", {"command": "git push origin main"})

    assert decision is DENY
    assert "approval policy is never" in reason


def test_mcp_prefixed_tools_recognized_as_read_only():
    engine = PermissionEngine(mode=PermissionMode.DEFAULT, cwd="/w")
    assert (
        _decide(engine, "mcp_code-implementation_read_file", file_path="/w/a.py")
        is ALLOW
    )


# ---- two-dimensional wildcard rules, last-match-wins ------------------------


def test_two_dimensional_bash_rule():
    engine = PermissionEngine(
        mode=PermissionMode.DEFAULT,
        rules=rules_from_config({"execute_bash": {"git push *": "ask", "*": "allow"}}),
        cwd="/w",
    )
    assert _decide(engine, "execute_bash", command="git status") is ALLOW
    assert _decide(engine, "execute_bash", command="git push origin main") is ASK


def test_last_match_wins():
    engine = PermissionEngine(
        mode=PermissionMode.DEFAULT,
        rules=[
            PermissionRule("write_file", "*", DENY),
            PermissionRule("write_file", "*", ALLOW),  # later wins
        ],
        cwd="/w",
    )
    assert _decide(engine, "write_file", file_path="/w/a.py") is ALLOW


def test_rule_does_not_override_denylist():
    engine = make_engine(
        "full_auto",
        rules_config={"read_file": {"*": "allow"}},
        cwd="/home/u/proj",
    )
    assert _decide(engine, "read_file", file_path="/home/u/.ssh/config") is DENY


def test_rules_from_config_rejects_bad_action():
    import pytest

    with pytest.raises(ValueError):
        rules_from_config({"write_file": "sometimes"})


def test_shorthand_string_rule():
    engine = PermissionEngine(
        mode=PermissionMode.DEFAULT,
        rules=rules_from_config({"write_file": "allow"}),
        cwd="/w",
    )
    assert _decide(engine, "write_file", file_path="/w/a.py") is ALLOW


# ---- six-mode decision matrix -----------------------------------------------


def test_six_mode_decision_matrix():
    """Pin the whole ladder in one table.

    plan < default < accept_edits < auto < full_auto/bypass — each rung
    relaxes exactly one constraint: plan denies mutations, default asks,
    accept_edits auto-allows file edits only, auto auto-allows mutations but
    screens destructive shell, and full_auto/bypass have no implicit gate.
    """

    probes = [
        ("read_file", {"file_path": "/w/a.py"}),
        ("write", {"file_path": "/w/a.py"}),
        ("execute_bash", {"command": "pytest"}),
        ("execute_bash", {"command": "rm -rf /w/build"}),
    ]
    matrix = {
        PermissionMode.PLAN: (ALLOW, DENY, DENY, DENY),
        PermissionMode.DEFAULT: (ALLOW, ASK, ASK, ASK),
        PermissionMode.ACCEPT_EDITS: (ALLOW, ALLOW, ASK, ASK),
        PermissionMode.AUTO: (ALLOW, ALLOW, ALLOW, ASK),
        PermissionMode.FULL_AUTO: (ALLOW, ALLOW, ALLOW, ALLOW),
        PermissionMode.BYPASS: (ALLOW, ALLOW, ALLOW, ALLOW),
    }

    for mode, expected in matrix.items():
        engine = PermissionEngine(mode=mode, cwd="/w")
        for (tool, args), want in zip(probes, expected, strict=True):
            decision, reason = engine.evaluate(tool, args)
            assert decision is want, (
                f"{mode.value}: {tool} {args} -> {decision.value}, "
                f"expected {want.value} ({reason})"
            )


def test_accept_edits_recognizes_mcp_suffixed_edit_tools():
    engine = PermissionEngine(mode=PermissionMode.ACCEPT_EDITS, cwd="/w")
    assert _decide(engine, "mcp_fs_write", file_path="/w/a.py") is ALLOW
    assert _decide(engine, "mcp_notebook_notebook_edit", cell_id="0") is ALLOW
    # A mutating MCP tool outside the edit set still asks.
    assert _decide(engine, "mcp_github_create_issue", title="hi") is ASK


def test_auto_reason_names_the_destructive_command():
    engine = PermissionEngine(mode=PermissionMode.AUTO, cwd="/w")
    decision, reason = engine.evaluate("execute_bash", {"command": "rm -rf /w/build"})
    assert decision is ASK
    assert "destructive shell command requires confirmation" in reason


def test_auto_destructive_shell_denied_under_never_policy():
    engine = PermissionEngine(
        mode=PermissionMode.AUTO,
        cwd="/w",
        approval_policy=ApprovalPolicy.NEVER,
    )
    decision, reason = engine.evaluate("execute_bash", {"command": "rm -rf /w/build"})
    assert decision is DENY
    assert "approval policy is never" in reason


def test_bypass_downgrades_ask_rule_to_allow():
    engine = PermissionEngine(
        mode=PermissionMode.BYPASS,
        rules=[PermissionRule("bash", "git push *", ASK)],
        cwd="/w",
    )
    decision, reason = engine.evaluate("bash", {"command": "git push origin main"})
    assert decision is ALLOW
    assert "downgraded to allow by bypass mode" in reason


def test_bypass_downgrades_ask_even_under_never_policy():
    """Deliberate precedence: bypass wins over ``never`` (documented).

    ``never`` exists to stop an unattended profile from silently approving an
    ASK; bypass *is* the user's explicit no-questions request, so it applies
    first, at the single choke point before the policy check.
    """

    engine = PermissionEngine(
        mode=PermissionMode.BYPASS,
        rules=[PermissionRule("bash", "git push *", ASK)],
        cwd="/w",
        approval_policy=ApprovalPolicy.NEVER,
    )
    decision, reason = engine.evaluate("bash", {"command": "git push origin main"})
    assert decision is ALLOW
    assert "downgraded to allow by bypass mode" in reason


def test_bypass_still_enforces_deny_rules():
    engine = PermissionEngine(
        mode=PermissionMode.BYPASS,
        rules=[PermissionRule("bash", "git push *", DENY)],
        cwd="/w",
    )
    assert _decide(engine, "bash", command="git push origin main") is DENY


def test_bypass_still_enforces_sensitive_path_denylist():
    engine = PermissionEngine(mode=PermissionMode.BYPASS, cwd="/w")
    assert _decide(engine, "read_file", file_path="/w/.env") is DENY
    assert _decide(engine, "write", file_path="/w/.ssh/config") is DENY


def test_bypass_still_respects_read_only_bound():
    engine = PermissionEngine(
        mode=PermissionMode.BYPASS,
        cwd="/w",
        enforce_read_only=True,
    )
    assert _decide(engine, "write", file_path="/w/a.py") is DENY
    assert _decide(engine, "read_file", file_path="/w/a.py") is ALLOW


def test_bypass_downgrades_mcp_prompt_gate():
    engine = PermissionEngine(mode=PermissionMode.BYPASS, cwd="/w")
    decision, reason = engine.evaluate_tool(
        "mcp_fs_read_file",
        {"file_path": "/w/a.py"},
        approval_mode="prompt",
    )
    assert decision is ALLOW
    assert "downgraded to allow by bypass mode" in reason


def test_default_mode_still_asks_at_mcp_prompt_gate():
    engine = PermissionEngine(mode=PermissionMode.DEFAULT, cwd="/w")
    decision, _reason = engine.evaluate_tool(
        "mcp_fs_read_file",
        {"file_path": "/w/a.py"},
        approval_mode="prompt",
    )
    assert decision is ASK
