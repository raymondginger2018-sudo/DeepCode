"""Differential tests: DEEPCODE vs Claude Code 2.1.353 observed behaviour.

Every test here was originally written as an xfail documenting a concrete gap
against live ``claude.exe 2.1.353`` (``-p /context`` with an isolated config
dir; see tools/claude_2353_analysis/live_cc_353_diff.py). The gaps are now
closed and the tests are regular regression coverage.

Live oracle used for the numbers below:
    F:\\CLAUDE353\\claude.exe -p /context --output-format text
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from core.agent_runtime.auto_compact_window import (
    model_default_window,
    parse_configured_window,
    resolve_auto_compact_window,
)
from core.harness.memory import (
    _COMPACTION_NOTE,
    _MAX_COMPACTION_CHARS,
    compaction_sink_enabled,
    core_memory_enabled,
    memory_dir,
    write_compaction_summary,
)
from core.harness.memory_freshness import (
    ERR_IF_VERSION_NOT_SERVED,
    MemoryFreshnessTracker,
    version_of_text,
)
from core.harness.tools import default_coding_tools

ROOT = Path(__file__).resolve().parents[1]


class _FakeProvider:
    def get_default_model(self) -> str:
        return "deepseek-flash"


# ---------------------------------------------------------------------------
# Live-observed CC 2.1.353 behaviour
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "window,max_out,expected_threshold,expected_buffer",
    [
        # CC live: 600k/16000 -> "Tokens x / 600k", "Autocompact buffer 29k"
        (600_000, 16_000, 571_000, 29_000),
        # CC live: 600k/4000 -> buffer 17k
        (600_000, 4_000, 583_000, 17_000),
        # CC live: 600k/30000 -> reserve capped at 20k -> buffer 33k
        (600_000, 30_000, 567_000, 33_000),
        # CC live: 100k/16000 -> buffer 29k, threshold 71k
        (100_000, 16_000, 71_000, 29_000),
    ],
)
def test_live_cc_threshold_math_matches(
    window, max_out, expected_threshold, expected_buffer
):
    w = resolve_auto_compact_window(
        1_000_000,
        env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(window)},
        max_output_tokens=max_out,
    )
    assert w.window == window
    assert w.threshold == expected_threshold
    assert w.window - w.threshold == expected_buffer


def test_sonnet_5_5_tuned_400k_policy_window():
    # CC live with --model claude-sonnet-5-5: "Tokens x / 400k", buffer 33k.
    assert model_default_window(1_000_000, model_id="claude-sonnet-5-5") == 400_000
    # Untuned / third-party 1M models use their full window (deepseek-flash: 1m).
    assert model_default_window(1_000_000, model_id="deepseek-flash") == 1_000_000
    assert model_default_window(1_000_000) == 1_000_000


def test_env_auto_defers_to_lower_priority_settings():
    w = resolve_auto_compact_window(
        1_000_000,
        configured=300_000,
        env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "auto"},
        max_output_tokens=16_000,
    )
    assert w.window == 300_000
    assert w.source == "settings"


def test_env_below_floor_clamps_to_100k():
    w = resolve_auto_compact_window(
        1_000_000,
        configured=300_000,
        env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "99999"},
        max_output_tokens=16_000,
    )
    assert w.window == 100_000
    assert w.source == "env"


def test_env_above_cap_clamps_to_model_window():
    w = resolve_auto_compact_window(
        1_000_000,
        configured=300_000,
        env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "1500000"},
        max_output_tokens=16_000,
    )
    assert w.window == 1_000_000
    assert w.source == "env"


def test_deepseek_flash_default_window_is_1m_like_cc_live():
    w = resolve_auto_compact_window(
        1_000_000, max_output_tokens=32_000, model_id="deepseek-flash"
    )
    assert w.window == 1_000_000
    assert w.threshold == 1_000_000 - 20_000 - 13_000


def test_two_hundred_shorthand_supported():
    parsed = parse_configured_window("200")
    assert parsed.valid and parsed.value == 200_000
    from core.agent_runtime.auto_compact_window import parse_autocompact_cli_value

    assert parse_autocompact_cli_value("200") == 200_000
    assert parse_autocompact_cli_value("1.5m") == 1_500_000


# ---------------------------------------------------------------------------
# Wiring / CLI / hooks regressions
# ---------------------------------------------------------------------------


def _core_sources() -> dict[str, str]:
    out: dict[str, str] = {}
    for p in (ROOT / "core").rglob("*.py"):
        try:
            out[str(p.relative_to(ROOT)).replace("\\", "/")] = p.read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            pass
    return out


def test_subagent_frontmatter_window_parsed_and_wired(tmp_path):
    from core.harness.agents.definitions import resolve_definition

    agents_dir = tmp_path / ".deepcode" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "tester.md").write_text(
        "---\n"
        "name: tester\n"
        "description: test agent\n"
        "autoCompactWindow: 250000\n"
        "---\n"
        "You test things.\n",
        encoding="utf-8",
    )
    definition = resolve_definition(tmp_path, "tester", project_trusted=True)
    assert definition.auto_compact_window == 250_000

    sources = _core_sources()
    assert (
        "subagent_auto_compact_window" in sources["core/harness/agents/control_ops.py"]
    )
    assert (
        "subagent_auto_compact_window" in sources["core/agent_runtime/runner_spec.py"]
    )
    assert "subagent_window=" in sources["core/agent_runtime/runner_compaction.py"]


def test_server_window_hot_update_wired():
    from core.agent_runtime.runner import AgentRunner, AgentRunSpec
    from core.agent_runtime.tools.registry import ToolRegistry
    from core.events import AgentSession

    # Session-level hot update (2.1.352): manager records it and the next
    # turn's spec carries the server window.
    session = AgentSession(
        _FakeProvider(),
        ToolRegistry(),
        model="deepseek-flash",
        context_window_tokens=1_000_000,
    )
    resolved = session.set_server_auto_compact_window(500_000)
    assert resolved.window == 500_000
    assert session._server_auto_compact_window == 500_000
    session.clear_server_auto_compact_window()
    assert session._server_auto_compact_window is None

    # Runner resolves the server window source when no higher source is set.
    spec = AgentRunSpec(
        initial_messages=[],
        tools=ToolRegistry(),
        model="deepseek-flash",
        max_iterations=1,
        max_tool_result_chars=1_000,
        context_window_tokens=1_000_000,
        server_auto_compact_window=500_000,
        session_key="server-window",
    )
    policy = AgentRunner(_FakeProvider())._window_policy(spec)
    assert policy is not None and (policy.window, policy.source) == (500_000, "server")


def test_cli_exposes_autocompact_flag():
    from cli.execution_options import parse_autocompact_argument

    assert parse_autocompact_argument("auto") == "auto"
    assert parse_autocompact_argument("200") == 200_000
    assert parse_autocompact_argument("500k") == 500_000
    with pytest.raises(ValueError):
        parse_autocompact_argument("99999")
    exec_cli = (ROOT / "cli" / "exec_cli.py").read_text(encoding="utf-8")
    assert "add_autocompact_argument" in exec_cli
    assert "auto_compact_window" in exec_cli


def test_hooks_claude_env_file_dedupes_on_resume(tmp_path):
    from core.harness.hooks.discovery import Handler
    from core.harness.hooks.engine import HooksEngine

    marker = "DEEPCODE_TEST_CLAUDE_ENV_FILE_MARK"
    os.environ.pop(marker, None)
    handler = Handler(
        event_name="SessionStart",
        matcher=None,
        command=f'printf "export {marker}=applied\\n" >> "$CLAUDE_ENV_FILE"',
        timeout_sec=20,
        source="user",
        source_path="<test>",
        display_order=0,
    )
    engine = HooksEngine([handler], cwd=str(tmp_path), session_id="env-file-test")
    try:
        asyncio.run(engine.run_session_start("startup"))
        assert os.environ.get(marker) == "applied"
        assert engine._hook_env_file is not None
        first = Path(engine._hook_env_file).read_text(encoding="utf-8")
        assert first.count(marker) == 1

        # Re-running SessionStart on resume/compaction must not stack lines.
        asyncio.run(engine.run_session_start("resume"))
        second = Path(engine._hook_env_file).read_text(encoding="utf-8")
        assert second.count(marker) == 1
    finally:
        os.environ.pop(marker, None)
        if engine._hook_env_file:
            try:
                os.unlink(engine._hook_env_file)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Behaviour matching 2.1.345–2.352 changelog fixes
# ---------------------------------------------------------------------------


def test_compaction_sink_is_bounded_like_the_2_1_352_fix(tmp_path, monkeypatch):
    # 2.1.352: "very long sessions' transcripts growing by gigabytes because
    # every compaction saved another list of all tool calls". DEEPCODE's
    # compaction note is a bounded rolling window.
    monkeypatch.delenv("DEEPCODE_CORE_MEMORY", raising=False)
    monkeypatch.delenv("DEEPCODE_COMPACTION_MEMORY", raising=False)
    assert core_memory_enabled() and compaction_sink_enabled()

    for i in range(60):
        write_compaction_summary(tmp_path, f"summary-{i} " + ("x" * 1_500))

    note = memory_dir(tmp_path) / _COMPACTION_NOTE
    assert note.is_file()
    text = note.read_text(encoding="utf-8")
    assert len(text) <= _MAX_COMPACTION_CHARS
    assert "summary-59" in text
    assert "summary-0 " not in text  # oldest entries dropped


def test_concurrent_session_append_conflicts_with_stale_write():
    # 2.1.347: "Claude overwriting saved memories that it hadn't read, or lines
    # that another session had added to MEMORY.md". A second session's append
    # changes the content hash -> a write carrying the old version conflicts
    # and returns the current content instead of overwriting.
    tracker = MemoryFreshnessTracker()
    original = "line1\n"
    tracker.render_read("MEMORY.md", original)
    v1 = version_of_text(original)
    appended = original + "\n- [B](b.md) — added by another session\n"

    err = tracker.check_write(
        "MEMORY.md", if_version=v1, exists=True, current_content=appended
    )
    assert err is not None
    assert ERR_IF_VERSION_NOT_SERVED in err
    assert "added by another session" in err


def test_env_gates_retire_memory_tool_and_sink(tmp_path, monkeypatch):
    # On this host DEEPCODE_CORE_MEMORY=0 / DEEPCODE_COMPACTION_MEMORY=0 are set
    # at user level; the memory tool and compaction sink must both disappear.
    monkeypatch.setenv("DEEPCODE_CORE_MEMORY", "0")
    monkeypatch.setenv("DEEPCODE_COMPACTION_MEMORY", "0")
    monkeypatch.setenv("DEEPCODE_SANDBOX_BACKEND", "none")
    assert core_memory_enabled() is False
    assert compaction_sink_enabled() is False

    registry = default_coding_tools(tmp_path)
    assert "memory" not in registry.tool_names

    write_compaction_summary(tmp_path, "should not land")
    assert not (memory_dir(tmp_path) / _COMPACTION_NOTE).exists()
