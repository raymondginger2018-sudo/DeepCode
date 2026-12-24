"""Tests for C3 external-command hooks — engine, discovery, exit-code protocol.

Hooks are exercised as REAL subprocesses (``sh -lc`` commands that echo JSON or
exit with a code), so we test the true execution path, not a mock of it.
"""

from __future__ import annotations

try:
    from .test_hooks import (
        _block,
        _context,
        _deny,
        _emitter,
        _engine,
        _handler,
    )
except ImportError:
    from test_hooks import (
        _block,
        _context,
        _deny,
        _emitter,
        _engine,
        _handler,
    )

import asyncio
import json
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
import pytest
from core.harness.hooks.discovery import Handler, discover_hooks  # noqa: E402
from core.harness.hooks.engine import HooksEngine  # noqa: E402
from core.harness.hooks.events import (  # noqa: E402
    matches_matcher,
    validate_matcher,
)


def test_equal_priority_keeps_declaration_order(tmp_path):
    # Backward compatibility: every handler at the default priority ⇒ byte-for-byte
    # the old declaration-order behaviour.
    eng = _engine(
        [
            _handler(
                "PreToolUse",
                _emitter(tmp_path, "block_first.py", _block("first")),
                matcher="*",
                order=0,
            ),
            _handler(
                "PreToolUse",
                _emitter(tmp_path, "block_second.py", _block("second")),
                matcher="*",
                order=1,
            ),
        ],
        cwd=str(tmp_path),
    )
    res = asyncio.run(eng.run_pre_tool_use("Bash", {}))
    assert res.block_reason == "first"


def test_priority_orders_additional_context(tmp_path):
    eng = _engine(
        [
            _handler(
                "PostToolUse",
                _emitter(tmp_path, "ctx_low.py", _context("low")),
                matcher="*",
                order=0,
            ),
            _handler(
                "PostToolUse",
                _emitter(tmp_path, "ctx_high.py", _context("high")),
                matcher="*",
                order=1,
                priority=5,
            ),
        ],
        cwd=str(tmp_path),
    )
    res = asyncio.run(eng.run_post_tool_use("Bash", {}, "output"))
    assert res.additional_contexts == ["high", "low"]


def test_priority_picks_the_deny_reason_on_the_permission_path(tmp_path):
    eng = _engine(
        [
            _handler(
                "PermissionRequest",
                _emitter(tmp_path, "deny_low.py", _deny("low")),
                matcher="*",
                order=0,
            ),
            _handler(
                "PermissionRequest",
                _emitter(tmp_path, "deny_high.py", _deny("high")),
                matcher="*",
                order=1,
                priority=9,
            ),
        ],
        cwd=str(tmp_path),
    )
    res = asyncio.run(eng.run_permission_request("Bash", {}))
    assert res.decision == "deny"
    assert res.message == "high"


def test_discovery_parses_priority(tmp_path):
    (tmp_path / ".deepcode").mkdir()
    (tmp_path / ".deepcode" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": "echo a"}]},
                        {
                            "hooks": [
                                {"type": "command", "command": "echo b", "priority": 7}
                            ]
                        },
                    ]
                }
            }
        )
    )
    result = discover_hooks(
        str(tmp_path),
        home=str(tmp_path / "nonexistent_home"),
        project_trusted=True,
    )
    assert result.warnings == []
    assert [h.priority for h in result.handlers] == [0, 7]


def test_discovery_priority_defaults_to_zero_on_junk(tmp_path):
    # Mirrors how `timeout` is coerced: junk falls back to the default silently
    # rather than dropping an otherwise-runnable handler.
    (tmp_path / ".deepcode").mkdir()
    (tmp_path / ".deepcode" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "echo a",
                                    "priority": "high",
                                }
                            ]
                        }
                    ]
                }
            }
        )
    )
    result = discover_hooks(
        str(tmp_path),
        home=str(tmp_path / "nonexistent_home"),
        project_trusted=True,
    )
    assert [h.priority for h in result.handlers] == [0]


def test_discovery_blocks_project_hooks_when_project_untrusted(tmp_path):
    # Project config is workspace-supplied code, user config is the operator's own
    # machine: only the former is gated. Blocked handlers stay discoverable so a
    # caller can show what the workspace is asking for.
    (tmp_path / ".deepcode").mkdir()
    (tmp_path / ".deepcode" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": "echo p"}]}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    (home / ".deepcode").mkdir(parents=True)
    (home / ".deepcode" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": "echo u"}]}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    result = discover_hooks(str(tmp_path), home=str(home))

    assert [(h.command, h.source, h.blocked) for h in result.handlers] == [
        ("echo u", "user", False),
        ("echo p", "project", True),
    ]
    assert any("blocked" in warning for warning in result.warnings)

    engine, _warnings = HooksEngine.discover(str(tmp_path), "sess", home=str(home))
    assert engine is not None
    assert engine.has_event("PreToolUse")
    assert not any(h.blocked for h in engine._handlers)


def test_discovery_is_dormant_when_every_handler_is_blocked(tmp_path):
    # A project with only untrusted hooks must cost exactly what no hooks cost.
    (tmp_path / ".deepcode").mkdir()
    (tmp_path / ".deepcode" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": "echo p"}]}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    engine, warnings = HooksEngine.discover(
        str(tmp_path), "sess", home=str(tmp_path / "nonexistent_home")
    )

    assert engine is None
    assert any("blocked" in warning for warning in warnings)


def test_discovery_reads_user_claude_settings_hooks(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": "echo claude"}]}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()

    result = discover_hooks(str(workspace), home=str(home))

    assert [(h.command, h.source) for h in result.handlers] == [("echo claude", "user")]


def test_discovery_reads_trusted_project_local_settings(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / ".claude").mkdir(parents=True)
    (workspace / ".claude" / "settings.local.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [{"hooks": [{"type": "command", "command": "echo local"}]}]
                }
            }
        ),
        encoding="utf-8",
    )

    untrusted = discover_hooks(
        str(workspace), home=str(tmp_path / "home"), project_trusted=False
    )
    assert untrusted.handlers[0].blocked is True

    trusted = discover_hooks(
        str(workspace), home=str(tmp_path / "home"), project_trusted=True
    )
    assert trusted.handlers[0].command == "echo local"
    assert trusted.handlers[0].blocked is False


def test_disable_all_hooks_in_user_settings_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "disableAllHooks": True,
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": "echo nope"}]}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    result = discover_hooks(str(tmp_path), home=str(home))

    assert result.handlers == []
    assert any("disableAllHooks" in warning for warning in result.warnings)


def test_project_disable_all_hooks_needs_trust(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / ".claude").mkdir(parents=True)
    (workspace / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "disableAllHooks": True,
                "hooks": {
                    "Stop": [{"hooks": [{"type": "command", "command": "echo x"}]}]
                },
            }
        ),
        encoding="utf-8",
    )

    untrusted = discover_hooks(
        str(workspace), home=str(tmp_path / "home"), project_trusted=False
    )
    # An untrusted project cannot switch safety hooks off.
    assert len(untrusted.handlers) == 1
    assert untrusted.handlers[0].blocked is True

    trusted = discover_hooks(
        str(workspace), home=str(tmp_path / "home"), project_trusted=True
    )
    assert trusted.handlers == []


def test_notification_event_matches_type_and_injects_context(tmp_path):
    (tmp_path / ".deepcode").mkdir()
    (tmp_path / ".deepcode" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Notification": [
                        {
                            "matcher": "permission_prompt",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": (
                                        "printf '%s' '{\"hookSpecificOutput\":"
                                        '{"additionalContext":"notified"}}\''
                                    ),
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    result = discover_hooks(
        str(tmp_path), home=str(tmp_path / "home"), project_trusted=True
    )
    engine = HooksEngine(result.handlers, str(tmp_path), "sess")

    out = asyncio.run(
        engine.run_notification("need approval", notification_type="permission_prompt")
    )
    assert out.additional_contexts == ["notified"]

    idle = asyncio.run(engine.run_notification("idle", notification_type="idle_prompt"))
    assert idle.additional_contexts == []


def test_pre_tool_use_ask_is_a_decision_not_a_failure():
    from core.harness.hooks.execution import CommandResult, parse_handler_output

    decision = parse_handler_output(
        "PreToolUse",
        CommandResult(
            0,
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "permissionDecision": "ask",
                        "permissionDecisionReason": "model is unsure",
                    }
                }
            ),
            "",
            None,
            0,
        ),
    )

    assert decision.status == "completed"
    assert decision.ask is True
    assert decision.ask_reason == "model is unsure"
    assert decision.block is False


def test_prompt_hook_runs_through_the_session_model_runner(tmp_path):
    handler = Handler(
        event_name="PreToolUse",
        matcher="Bash",
        command="",
        timeout_sec=5,
        source="user",
        source_path="/tmp/settings.json",
        display_order=0,
        handler_type="prompt",
        prompt="Judge this tool call: $ARGUMENTS",
    )
    engine = HooksEngine([handler], str(tmp_path), "sess")
    seen: list[str] = []

    async def runner(_handler, payload_json):
        from core.harness.hooks.execution import CommandResult

        seen.append(payload_json)
        return CommandResult(
            0,
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "permissionDecision": "ask",
                        "permissionDecisionReason": "prompt hook",
                    }
                }
            ),
            "",
            None,
            0,
        )

    engine.set_prompt_runner(runner)
    out = asyncio.run(engine.run_pre_tool_use("Bash", {"command": "ls"}))

    assert out.ask is True and out.ask_reason == "prompt hook"
    assert "Judge this tool call" not in seen[0]  # the runner receives payload only
    assert '"tool_name": "Bash"' in seen[0]


def test_prompt_hook_without_runner_fails_closed_without_blocking(tmp_path):
    handler = Handler(
        event_name="PreToolUse",
        matcher="Bash",
        command="",
        timeout_sec=5,
        source="user",
        source_path="/tmp/settings.json",
        display_order=0,
        handler_type="prompt",
        prompt="judge",
    )
    engine = HooksEngine([handler], str(tmp_path), "sess")

    out = asyncio.run(engine.run_pre_tool_use("Bash", {"command": "ls"}))

    assert out.block is False and out.ask is False


def test_builtin_role_guard_blocks_restricted_subagent_without_external_hook():
    # No external hook handlers configured; HooksEngine still enforces the
    # conservative role guard for restricted sub-agent roles.
    eng = HooksEngine([], tempfile.gettempdir(), session_id="sess-role")
    eng.set_agent_context("agent-1", "subagent", "bounty-finder")
    assert eng.has_event("PreToolUse") is True
    denied = asyncio.run(eng.run_pre_tool_use("bash", {"command": "kill 1234"}))
    assert denied.block is True
    assert "[role_guard:kill_process]" in (denied.block_reason or "")
    allowed = asyncio.run(
        eng.run_pre_tool_use(
            "bash", {"command": "curl -sS https://example.com/robots.txt"}
        )
    )
    assert allowed.block is False
    # Ordinary coding sub-agents are not governed by role_guard.
    plain = HooksEngine([], tempfile.gettempdir(), session_id="sess-plain")
    plain.set_agent_context("agent-2", "subagent", "coder")
    assert plain.has_event("PreToolUse") is False
