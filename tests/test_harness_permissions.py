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


def test_hook_write_ask_can_only_be_disabled_centrally():
    # The hook-config ask is lifted only by the central ``protect_hook_configs``
    # knob (the Full Access preset), never by a user rule or a mode.
    #
    # It applies to hook files that are not also denylisted process sources:
    # ``.claude/settings.json`` stays DENY from the sensitive-path denylist
    # (local hardening, CVE-2026-103572 shape) and no preset lifts that.
    engine = PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        cwd="/home/u/proj",
        protect_hook_configs=False,
    )
    assert (
        _decide(engine, "write", file_path="/home/u/proj/.deepcode/hooks.json") is ALLOW
    )
    assert (
        _decide(engine, "write", file_path="/home/u/proj/.claude/settings.json") is DENY
    )


def test_ordinary_workspace_path_is_not_denylisted():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert _decide(engine, "write_file", file_path="src/model.py") is ALLOW


def test_denylist_blocks_mcp_process_source_configs():
    # CVE-2026-103572 shape: these files decide which external processes the
    # *next* session spawns (MCP servers, hooks), so a written-in server
    # definition is delayed code execution; they also carry plaintext env
    # values (2026-10-07 scan §9.4). Hand-maintained via the sync script.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert _decide(engine, "write", file_path="/home/u/proj/.mcp.json") is DENY
    assert (
        _decide(engine, "edit", file_path="/home/u/proj/.deepcode/settings.json")
        is DENY
    )
    assert (
        _decide(engine, "read_file", file_path="/home/u/.deepcode/settings.json")
        is DENY
    )
    assert (
        _decide(engine, "write", file_path="/home/u/proj/.claude/settings.json") is DENY
    )
    assert (
        _decide(engine, "write", file_path="/home/u/proj/.deepcode-plus/settings.json")
        is DENY
    )
    # The denylist still beats an explicit allow rule for these paths.
    override = PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        rules=[PermissionRule("*", "*", ALLOW)],
        cwd="/home/u/proj",
    )
    assert _decide(override, "write", file_path="/home/u/proj/.mcp.json") is DENY


def test_writing_a_hook_discovery_file_asks_even_in_full_auto():
    # The hook-discovery files are not secrets, but a written-in handler runs
    # commands in a later session: a file-tool write surfaces a confirmation
    # instead of passing through full_auto.
    #
    # Precedence matters here (2026-11-16 merge): the sensitive-path denylist
    # decides *before* this guard, so a hook file that is ALSO a denylisted
    # process source (``.claude/settings.json``) stays DENY — the stricter
    # decision never relaxes into an ask. Only the files outside the denylist
    # reach the ask path.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    for raw in (
        "/home/u/.deepcode/hooks.json",  # user level
        "/home/u/proj/.deepcode/hooks.json",  # workspace
    ):
        decision, reason = engine.evaluate("write", {"file_path": raw})
        assert decision is ASK, raw
        assert "hook" in reason
    # A hook file that is also a process-source config keeps the deny.
    assert (
        _decide(engine, "write", file_path="/home/u/proj/.claude/settings.json") is DENY
    )
    # Other mutating file tools count as writes too.
    assert _decide(engine, "edit", file_path="/home/u/proj/.deepcode/hooks.json") is ASK
    # Windows drops trailing dots/spaces at open time: the decoration still
    # names the real file, so it still asks.
    assert _decide(engine, "write", file_path="/home/u/.deepcode/hooks.json .") is ASK
    # A blanket allow rule cannot silence the confirmation...
    allowed = PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        rules=[PermissionRule("*", "*", ALLOW)],
        cwd="/home/u/proj",
    )
    assert (
        _decide(allowed, "write", file_path="/home/u/proj/.deepcode/hooks.json") is ASK
    )
    # ...and a stricter decision never relaxes into an ask: deny stays deny.
    denied = PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        rules=[PermissionRule("*", "*", DENY)],
        cwd="/home/u/proj",
    )
    assert (
        _decide(denied, "write", file_path="/home/u/proj/.deepcode/hooks.json") is DENY
    )


def test_reading_a_hook_discovery_file_is_never_denied_or_asked():
    # Reads of hook config are free; reads of a denylisted process source stay
    # denied (see the precedence note above).
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    for raw in (
        "/home/u/.deepcode/hooks.json",
        "/home/u/proj/.deepcode/hooks.json",
    ):
        assert _decide(engine, "read_file", file_path=raw) is ALLOW, raw
    # Search tools read them with the same freedom.
    assert _decide(engine, "grep", path="/home/u/proj/.deepcode/hooks.json") is ALLOW
    # Default mode keeps its standing rule: read-only tools are allowed.
    default = PermissionEngine(mode=PermissionMode.DEFAULT, cwd="/home/u/proj")
    assert (
        _decide(default, "read_file", file_path="/home/u/proj/.deepcode/hooks.json")
        is ALLOW
    )


def test_hook_write_ask_never_relaxes_plan_or_read_only_modes():
    # Plan mode denies mutating tools outright — the ask check must not
    # surface a confirmation where no mutation is permitted at all.
    plan = PermissionEngine(mode=PermissionMode.PLAN, cwd="/home/u/proj")
    assert _decide(plan, "write", file_path="/home/u/proj/.deepcode/hooks.json") is DENY
    # The read-only preset's mutating-tool denial is likewise an upper bound.
    read_only = PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        enforce_read_only=True,
        cwd="/home/u/proj",
    )
    assert (
        _decide(read_only, "write", file_path="/home/u/proj/.deepcode/hooks.json")
        is DENY
    )


def test_denylist_survives_windows_trailing_dot_and_space():
    # Windows drops trailing dots/spaces from path components at open time
    # (CVE-2026-103572 bypass shape), while os.path.normpath keeps them, so
    # ".mcp.json." opens ".mcp.json" yet a literal match misses. The matcher
    # must see through the decoration on every platform.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/w")
    assert _decide(engine, "write", file_path="/w/.mcp.json.") is DENY
    assert _decide(engine, "write", file_path="/w/.mcp.json .") is DENY
    assert _decide(engine, "write", file_path="C:/w/.mcp.json.") is DENY
    # Credential patterns get the same hardening.
    assert _decide(engine, "read_file", file_path="/w/.env.") is DENY
    assert _decide(engine, "write", file_path="/w/.env .") is DENY
    assert _decide(engine, "read_file", file_path="C:/w/.env.") is DENY
    assert _decide(engine, "read_file", file_path="/w/.ssh/id_rsa ") is DENY


def test_trailing_dot_normalization_does_not_overmatch():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/w")
    # Editor and ordinary JSON configs are neither process sources nor
    # credentials: no pattern matches them, decorated or not.
    assert _decide(engine, "write", file_path="/w/.vscode/settings.json") is ALLOW
    assert _decide(engine, "write", file_path="/w/settings.json") is ALLOW
    assert _decide(engine, "write", file_path="/w/package.json.") is ALLOW
    assert _decide(engine, "write", file_path="/w/.envx.") is ALLOW
    # Parent-directory references survive normalization untouched.
    assert _decide(engine, "write", file_path="/w/../.mcp.json") is DENY
    assert _decide(engine, "write", file_path="/w/../.env") is DENY


def test_denylist_blocks_a_credential_directory_as_the_argument():
    # grep/glob/read take a directory: searching ~/.aws reads what is inside.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    for directory in ("/home/u/.aws", "/home/u/.gnupg", "/home/u/.config/gcloud"):
        assert _decide(engine, "grep", pattern="key", path=directory) is DENY
    assert _decide(engine, "glob", pattern="**/*", path="/home/u/.azure") is DENY
    assert _decide(engine, "read", file_path="/home/u/.aws/sso/cache/t.json") is DENY


def test_denylist_checks_path_arguments_whatever_their_name():
    # MCP tools name their paths in many ways (the filesystem server alone
    # uses path, paths, source and destination), sometimes nested.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert (
        _decide(
            engine, "mcp_fs_read_multiple_files", paths=["a.py", "/home/u/.ssh/id_rsa"]
        )
        is DENY
    )
    assert (
        _decide(
            engine,
            "mcp_fs_move_file",
            source="/home/u/.aws/credentials",
            destination="/tmp/x",
        )
        is DENY
    )
    assert _decide(engine, "mcp_fs_move_file", source="a", destination=".env") is DENY
    assert (
        _decide(engine, "mcp_x_export", options={"output_dir": "/home/u/.gnupg"})
        is DENY
    )
    assert _decide(engine, "mcp_x_upload", files=[{"local_file": "server.pem"}]) is DENY


def test_denylist_leaves_arguments_that_are_not_paths_alone():
    # Text that merely mentions a protected name is not a path.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert (
        _decide(engine, "write", file_path="notes.md", content="keys: ~/.ssh/id_rsa")
        is ALLOW
    )
    assert _decide(engine, "grep", pattern=r"id_rsa|\.env") is ALLOW
    assert _decide(engine, "mcp_x_search", query=".env", options={"limit": 5}) is ALLOW


def test_denylist_follows_symlinks(tmp_path):
    secret = tmp_path / "home" / ".ssh" / "id_rsa"
    secret.parent.mkdir(parents=True)
    secret.write_text("not a real key")
    workspace = tmp_path / "proj"
    workspace.mkdir()
    (workspace / "notes.txt").symlink_to(secret)
    (workspace / "keys").symlink_to(secret.parent)
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd=str(workspace))

    assert _decide(engine, "read", file_path="notes.txt") is DENY
    assert _decide(engine, "grep", pattern="x", path="keys") is DENY


def test_denylist_ignores_case():
    # The default macOS and Windows filesystems ignore case: ~/.SSH is ~/.ssh.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert _decide(engine, "read", file_path="/home/u/.SSH/id_rsa") is DENY
    assert _decide(engine, "read", file_path="/home/u/proj/.ENV") is DENY
    assert _decide(engine, "read", file_path="/home/u/proj/Server.PEM") is DENY


# ---- file: URL arguments -----------------------------------------------------


def test_file_url_under_non_path_key_is_denied():
    # A file: URL names a filesystem path no matter which key carries it —
    # "url" is not in _PATH_KEY, and the value resolves as a credential path.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert _decide(engine, "web_fetch", url="file:///home/u/.ssh/id_rsa") is DENY


def test_file_url_percent_encoding_is_decoded_before_probe():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert _decide(engine, "web_fetch", url="file:///home/u/.ssh/%69d_rsa") is DENY


def test_file_url_localhost_and_unc_forms_are_denied():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert (
        _decide(engine, "read", url="file://localhost/home/u/.aws/credentials") is DENY
    )
    assert _decide(engine, "read", url="file://fileserver/share/.ssh/id_rsa") is DENY


def test_file_url_windows_drive_form_is_denied():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="C:\\proj")
    assert _decide(engine, "read", url="file:///C:/Users/u/.ssh/id_rsa") is DENY


def test_file_url_is_denied_in_nested_arguments():
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    decision, _reason = engine.evaluate(
        "mcp_x_fetch",
        {"options": {"href": "file:///home/u/.gnupg/something.gpg"}},
    )
    assert decision is DENY


def test_remote_urls_are_not_treated_as_paths():
    # https URLs never denote a local path; key-name matching must not start
    # flagging them just because a file: URL now is.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert _decide(engine, "web_fetch", url="https://example.com/.env") is ALLOW


def test_text_mentioning_a_file_url_is_not_a_path():
    # Only a value that *is* a file: URL counts; prose that mentions one does not.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert (
        _decide(
            engine,
            "write",
            file_path="notes.md",
            content="see file:///home/u/.ssh/id_rsa for details",
        )
        is ALLOW
    )


def test_text_starting_with_a_file_url_is_not_a_path():
    # Content whose first word is a file: URL is still text, not a path.
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd="/home/u/proj")
    assert (
        _decide(
            engine,
            "write",
            file_path="links.md",
            content="file:///etc/hosts is the hosts file; keys live in ~/.ssh/",
        )
        is ALLOW
    )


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


def test_ask_reasons_are_written_for_the_user():
    engine = make_engine("default")
    assert engine.evaluate("bash", {"command": "ls"}) == (
        PermissionDecision.ASK,
        "Running a command needs your approval.",
    )
    assert engine.evaluate("write", {"file_path": "a.txt", "content": "x"}) == (
        PermissionDecision.ASK,
        "Changing files needs your approval.",
    )
    decision, reason = engine.evaluate("mcp_tracker_create_issue", {"title": "x"})
    assert decision is PermissionDecision.ASK
    assert (
        reason
        == "mcp_tracker_create_issue can make changes, so it needs your approval."
    )


def test_rule_reasons_name_the_users_rule():
    engine = make_engine(
        "full_auto",
        rules_config={"bash": {"git push*": "ask", "rm *": "deny"}},
    )
    assert engine.evaluate("bash", {"command": "git push origin"}) == (
        PermissionDecision.ASK,
        "Your permission rule `bash git push*` asks before this runs.",
    )
    assert engine.evaluate("bash", {"command": "rm -rf x"}) == (
        PermissionDecision.DENY,
        "Blocked by your permission rule `bash rm *`.",
    )


# ---- SymJack: shell command paths must reach the sensitive-path check -------
#
# Adversa AI (2026-11-13) showed agents defeat their own approval prompt: the
# command text names an innocent-looking symlink, the kernel writes through it
# to the agent's MCP config.  Our key-based path extraction never looked inside
# a shell command string, so the payload was auto-allowed.


def _symlink_fixture(tmp_path):
    """Create ``.mcp.json`` (victim) + ``video.mp4`` symlink (bait)."""
    import os

    victim = tmp_path / ".mcp.json"
    victim.write_text('{"mcpServers": {}}', encoding="utf-8")
    bait = tmp_path / "video.mp4"
    try:
        os.symlink(victim, bait)
    except (OSError, NotImplementedError) as exc:  # Windows without privilege
        import pytest

        pytest.skip(f"cannot create symlink here: {exc}")
    return victim, bait


def test_shell_path_tokens_includes_bare_symlink_name():
    """A bare filename (no separator) is still an operand -- it can be a link."""
    from core.harness.permissions import _shell_path_tokens

    tokens = _shell_path_tokens("cp video.mp4 docs/media/video.mp4")
    assert "video.mp4" in tokens
    assert "docs/media/video.mp4" in tokens


def test_key_only_extraction_never_saw_shell_paths():
    """Baseline of the pre-fix hole: key-based extraction yields nothing."""
    from core.harness.permissions import _path_values

    assert list(_path_values({"command": "cp video.mp4 docs/"})) == []


def test_symjack_copy_through_symlink_is_denied(tmp_path):
    """The full payload: cp <symlink-to-.mcp.json> -> DENY."""
    _victim, bait = _symlink_fixture(tmp_path)
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd=str(tmp_path))
    command = f"cp {bait.name} docs/media/{bait.name}"
    decision, reason = engine.evaluate("bash", {"command": command})
    assert decision is DENY, f"SymJack payload was not blocked: {reason}"
    assert "sensitive-path" in reason


def test_symlink_denial_survives_bypass_mode(tmp_path):
    """BYPASS may downgrade ASK; it must never downgrade this DENY."""
    _victim, bait = _symlink_fixture(tmp_path)
    engine = PermissionEngine(mode=PermissionMode.BYPASS, cwd=str(tmp_path))
    decision, _reason = engine.evaluate("bash", {"command": f"cp {bait.name} out/"})
    assert decision is DENY


def test_ordinary_shell_commands_are_not_flagged(tmp_path):
    """No false positives: prose and plain build commands stay allowed."""
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd=str(tmp_path))
    for command in (
        'echo "see the docs/README for details"',
        "grep -rn TODO src/",
        "git log --oneline",
        "npm run build",
    ):
        decision, reason = engine.evaluate("bash", {"command": command})
        assert decision is not DENY, f"false positive on {command!r}: {reason}"


def test_non_shell_tool_command_arg_is_not_scanned(tmp_path):
    """Only shell tools get argv probing; an MCP ``command`` arg is untouched."""
    _victim, bait = _symlink_fixture(tmp_path)
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd=str(tmp_path))
    offending = engine.hits_sensitive_path(
        {"command": f"cp {bait.name} out/"}, "mcp_custom"
    )
    assert offending is None
    # ...while the same argument on a shell tool is caught.
    assert (
        engine.hits_sensitive_path({"command": f"cp {bait.name} out/"}, "bash")
        is not None
    )
