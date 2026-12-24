"""Offline tests for the interactive TUI (piped mode, scripted provider).

The TUI's InputReader falls back to plain stdin when not a TTY, so the whole
REPL is drivable by monkeypatched stdin — no pty needed. The provider is
scripted (no network); session persistence goes to a tmp store via
DEEPCODE_SESSIONS_DIR.
"""

from __future__ import annotations

try:
    from .test_tui_part2 import test_status_reports_the_turn_itself_while_the_provider_is_silent, test_status_settles_when_a_turn_is_interrupted, test_status_line_reports_the_newest_tool_and_counts_the_rest, test_the_prompt_repaints_only_while_something_is_moving, test_banner_draws_the_logo_and_falls_back_on_a_narrow_terminal, test_text_fits_to_terminal_cells_not_characters, _wrapped, test_cjk_prose_breaks_between_characters_and_keeps_words_whole, test_cjk_punctuation_never_starts_or_ends_a_line_on_the_wrong_side, test_straight_quotes_stay_with_the_text_they_enclose, test_leading_spaces_stay_with_the_first_word, test_a_word_wider_than_the_line_is_cut_at_the_edge, test_workspace_paths_shorten_only_when_they_are_paths, test_sweep_crosses_the_label_then_holds_off_it_for_the_rest_of_the_cycle, test_shimmer_and_spinner_are_pure_functions_that_lose_nothing, test_tool_cards_name_paths_the_way_the_user_would_type_them, _settled_elbow, test_a_command_result_reads_by_both_ends_on_one_line, test_a_two_line_command_result_shows_both_lines_side_by_side, test_a_result_without_its_card_reads_by_its_first_line, test_other_tools_say_what_came_back_by_their_first_line, test_a_short_first_line_leaves_the_room_to_the_last, test_a_last_line_the_preview_cut_into_keeps_its_end, test_the_verbose_transcript_shows_what_came_back, test_verbose_wraps_a_long_line_under_the_elbow, test_verbose_output_wraps_cjk_without_splitting_words, test_verbose_survives_a_terminal_a_few_columns_wide, test_a_line_cut_at_both_ends_carries_one_mark_between_them, test_elbow_names_its_card_only_while_calls_overlap, test_plan_card_draws_the_checklist_once_per_change, test_clearing_a_plan_resets_the_tui_signature, test_plan_card_replaces_the_generic_card_for_the_plan_tool, test_a_failed_plan_call_still_reports_itself, test_turn_footer_reports_usage_and_stays_silent_without_it, test_summary_mode_suppresses_stream_but_keeps_final_answer, test_interactive_input_accepts_status_and_transcript_callbacks, test_skill_command_is_one_turn_only_and_persists_invocation_metadata, test_skills_command_prints_catalog_warnings, _configure_fake_goal_provider, test_goal_command_uses_shared_goal_ledger_and_selected_skill, test_goal_command_renders_tools_from_an_automatic_continuation, test_goal_edit_and_steer_remain_available_while_work_runs_in_background, test_goal_edit_uses_stable_identity_without_a_revision_retry_loop, test_goal_continue_command_uses_the_shared_goal_extension, test_new_resets_history_and_model_switch_keeps_it, test_effort_switch_preserves_history_and_session_selection, test_context_switch_preserves_history_and_session_selection, test_clear_keeps_the_same_persistent_session, test_session_persisted_and_resumable, test_startup_resume_shows_history_without_running_another_turn, test_resume_replay_shows_only_what_people_said, test_resume_without_arg_lists_sessions, test_session_metadata_stamped, test_resume_scoped_to_directory, test_cross_directory_resume_hints_origin, test_same_directory_resume_has_no_hint, test_expand_file_refs, test_file_refs_fenced_to_workspace, test_interactive_ctrl_c_becomes_a_turn_interrupt_request, test_rename_command_updates_the_stored_session_title, test_delete_command_removes_a_stored_session_but_needs_an_id, test_retry_command_reruns_the_last_turn_as_a_new_turn, test_command_argument_completion_comes_from_the_registry, test_picker_filters_by_title_and_wraps_navigation, test_picker_shift_tab_cycles_the_highlighted_variant, test_compact_picker_renders_one_line_per_row_with_a_marker, test_compact_picker_shows_six_rows_and_pages_the_rest, test_compact_picker_keeps_the_filter_and_the_variant, test_model_picker_offers_the_full_directory_and_switches, test_model_picker_cancel_at_the_reasoning_step_keeps_the_model, test_model_picker_skips_the_reasoning_step_without_a_ladder, test_model_picker_offers_auto_off_when_levels_are_unpublished, test_resume_picker_marks_current_session_and_resumes_choice, test_agent_preset_overview_shows_the_deny_list, test_efforts_read_as_the_desktop_names_them, test_tui_text_names_keys_one_way, test_a_picker_row_is_found_by_the_value_you_would_type, test_last_input_tokens_keeps_the_latest_request_across_turns, test_status_footer_shows_model_effort_access_context_and_hints, test_status_footer_drops_hints_before_state_on_a_narrow_terminal, test_shift_tab_cycle_never_escalates_to_full_access, test_cycle_access_commits_without_a_running_loop, test_commit_access_serializes_and_refreshes_the_prompt
except ImportError:
    from test_tui_part2 import test_status_reports_the_turn_itself_while_the_provider_is_silent, test_status_settles_when_a_turn_is_interrupted, test_status_line_reports_the_newest_tool_and_counts_the_rest, test_the_prompt_repaints_only_while_something_is_moving, test_banner_draws_the_logo_and_falls_back_on_a_narrow_terminal, test_text_fits_to_terminal_cells_not_characters, _wrapped, test_cjk_prose_breaks_between_characters_and_keeps_words_whole, test_cjk_punctuation_never_starts_or_ends_a_line_on_the_wrong_side, test_straight_quotes_stay_with_the_text_they_enclose, test_leading_spaces_stay_with_the_first_word, test_a_word_wider_than_the_line_is_cut_at_the_edge, test_workspace_paths_shorten_only_when_they_are_paths, test_sweep_crosses_the_label_then_holds_off_it_for_the_rest_of_the_cycle, test_shimmer_and_spinner_are_pure_functions_that_lose_nothing, test_tool_cards_name_paths_the_way_the_user_would_type_them, _settled_elbow, test_a_command_result_reads_by_both_ends_on_one_line, test_a_two_line_command_result_shows_both_lines_side_by_side, test_a_result_without_its_card_reads_by_its_first_line, test_other_tools_say_what_came_back_by_their_first_line, test_a_short_first_line_leaves_the_room_to_the_last, test_a_last_line_the_preview_cut_into_keeps_its_end, test_the_verbose_transcript_shows_what_came_back, test_verbose_wraps_a_long_line_under_the_elbow, test_verbose_output_wraps_cjk_without_splitting_words, test_verbose_survives_a_terminal_a_few_columns_wide, test_a_line_cut_at_both_ends_carries_one_mark_between_them, test_elbow_names_its_card_only_while_calls_overlap, test_plan_card_draws_the_checklist_once_per_change, test_clearing_a_plan_resets_the_tui_signature, test_plan_card_replaces_the_generic_card_for_the_plan_tool, test_a_failed_plan_call_still_reports_itself, test_turn_footer_reports_usage_and_stays_silent_without_it, test_summary_mode_suppresses_stream_but_keeps_final_answer, test_interactive_input_accepts_status_and_transcript_callbacks, test_skill_command_is_one_turn_only_and_persists_invocation_metadata, test_skills_command_prints_catalog_warnings, _configure_fake_goal_provider, test_goal_command_uses_shared_goal_ledger_and_selected_skill, test_goal_command_renders_tools_from_an_automatic_continuation, test_goal_edit_and_steer_remain_available_while_work_runs_in_background, test_goal_edit_uses_stable_identity_without_a_revision_retry_loop, test_goal_continue_command_uses_the_shared_goal_extension, test_new_resets_history_and_model_switch_keeps_it, test_effort_switch_preserves_history_and_session_selection, test_context_switch_preserves_history_and_session_selection, test_clear_keeps_the_same_persistent_session, test_session_persisted_and_resumable, test_startup_resume_shows_history_without_running_another_turn, test_resume_replay_shows_only_what_people_said, test_resume_without_arg_lists_sessions, test_session_metadata_stamped, test_resume_scoped_to_directory, test_cross_directory_resume_hints_origin, test_same_directory_resume_has_no_hint, test_expand_file_refs, test_file_refs_fenced_to_workspace, test_interactive_ctrl_c_becomes_a_turn_interrupt_request, test_rename_command_updates_the_stored_session_title, test_delete_command_removes_a_stored_session_but_needs_an_id, test_retry_command_reruns_the_last_turn_as_a_new_turn, test_command_argument_completion_comes_from_the_registry, test_picker_filters_by_title_and_wraps_navigation, test_picker_shift_tab_cycles_the_highlighted_variant, test_compact_picker_renders_one_line_per_row_with_a_marker, test_compact_picker_shows_six_rows_and_pages_the_rest, test_compact_picker_keeps_the_filter_and_the_variant, test_model_picker_offers_the_full_directory_and_switches, test_model_picker_cancel_at_the_reasoning_step_keeps_the_model, test_model_picker_skips_the_reasoning_step_without_a_ladder, test_model_picker_offers_auto_off_when_levels_are_unpublished, test_resume_picker_marks_current_session_and_resumes_choice, test_agent_preset_overview_shows_the_deny_list, test_efforts_read_as_the_desktop_names_them, test_tui_text_names_keys_one_way, test_a_picker_row_is_found_by_the_value_you_would_type, test_last_input_tokens_keeps_the_latest_request_across_turns, test_status_footer_shows_model_effort_access_context_and_hints, test_status_footer_drops_hints_before_state_on_a_narrow_terminal, test_shift_tab_cycle_never_escalates_to_full_access, test_cycle_access_commits_without_a_running_loop, test_commit_access_serializes_and_refreshes_the_prompt  # type: ignore


import asyncio
import contextlib
import io
import json
import re
import sys
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, ClassVar

import pytest

pytestmark = pytest.mark.usefixtures("shared_cli_service")
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cli.tui.app as tui_app
from cli.execution_options import parse_context_window
from cli.transcript import TranscriptMode
from cli.tui import animation, theme
from cli.tui import text as text_fitting
from cli.tui.input import InputInterrupted, InputReader, expand_file_refs
from cli.tui.renderer import EventRenderer
from cli.tui.text import short_path
from core import agent_setup
from core.events import (
    AgentMessage,
    AgentMessageCompleted,
    AgentMessageDelta,
    AgentReasoningCompleted,
    AgentReasoningDelta,
    AgentReasoningStarted,
    Event,
    ModelUsageRecorded,
    PlanStep,
    PlanStepStatus,
    PlanUpdated,
    TaskComplete,
    ToolActivity,
    ToolActivityKind,
    ToolCompleted,
    ToolStarted,
    TurnStarted,
)
from core.providers.base import LLMResponse, ToolCallRequest
from core.reasoning import ReasoningAvailability, ReasoningChannel


class _ScriptedProvider:
    def __init__(
        self,
        replies: list[Any],
        *,
        before_first_reply: Callable[[], Awaitable[None]] | None = None,
    ):
        self.replies = list(replies)
        self.calls = 0
        self.before_first_reply = before_first_reply

    def get_default_model(self):
        return "fake-model"

    async def chat_with_retry(self, **kwargs: Any):
        i = min(self.calls, len(self.replies) - 1)
        self.calls += 1
        if self.calls == 1 and self.before_first_reply is not None:
            await self.before_first_reply()
        reply = self.replies[i]
        if isinstance(reply, LLMResponse):
            return reply
        return LLMResponse(content=reply, finish_reason="stop")


class _Profile:
    model = "fake-model"


def test_context_window_parser_accepts_human_units_and_auto() -> None:
    assert parse_context_window("32k") == 32_000
    assert parse_context_window("1.5M") == 1_500_000
    assert parse_context_window("auto") is None
    with pytest.raises(ValueError, match="between"):
        parse_context_window("2k")


def _patch_provider(monkeypatch, provider):
    monkeypatch.setattr(
        agent_setup, "get_workflow_provider", lambda **kw: (provider, _Profile())
    )
    monkeypatch.setattr(
        agent_setup,
        "get_runtime",
        lambda: type("R", (), {"config": type("C", (), {"security": None})()})(),
    )


def _run_async(coro: Any) -> Any:
    """Drive one coroutine inside a synchronous test.

    These tests used to be ``async def`` + ``@pytest.mark.asyncio``, but no
    async plugin is installed (``pytest-asyncio`` is neither declared nor a
    dependency) and the marker is not registered, so pytest only ever reported
    them as "async def functions are not natively supported" — the behaviour
    they describe was never actually exercised. The rest of this file already
    drives coroutines with ``asyncio.run``; do the same here.
    """

    return asyncio.run(coro)


def _run_tui(
    monkeypatch,
    tmp_path,
    stdin: str | io.StringIO,
    replies: list[Any],
    workspace: str = "ws",
    before_first_reply: Callable[[], Awaitable[None]] | None = None,
) -> tuple[int, Any]:
    (tmp_path / workspace).mkdir(parents=True, exist_ok=True)
    provider = _ScriptedProvider(
        replies,
        before_first_reply=before_first_reply,
    )
    _patch_provider(monkeypatch, provider)
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DEEPCODE_SESSIONS_DIR", str(tmp_path / "sessions"))
    # Fresh default store per test (the singleton caches the env root).
    import core.sessions.store as store_mod

    monkeypatch.setattr(store_mod, "_DEFAULT_STORE", None)
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(stdin) if isinstance(stdin, str) else stdin
    )
    rc = tui_app.main(["--workspace", str(tmp_path / workspace), "--trust"])
    return rc, provider


def test_multi_turn_conversation(monkeypatch, tmp_path, capsys):
    rc, provider = _run_tui(
        monkeypatch,
        tmp_path,
        "first task\nsecond task\n/exit\n",
        ["reply one", "reply two"],
    )
    assert rc == 0
    assert provider.calls == 2
    out = capsys.readouterr().out
    assert "reply one" in out and "reply two" in out


def test_noninteractive_tui_requires_trust_without_creating_a_session(
    monkeypatch,
    tmp_path,
    capsys,
):
    from core.sessions import SessionStore

    workspace = tmp_path / "untrusted"
    workspace.mkdir()
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DEEPCODE_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr("sys.stdin", io.StringIO("/exit\n"))

    assert tui_app.main(["--workspace", str(workspace)]) == 1

    assert SessionStore(tmp_path / "sessions").list_sessions() == []
    assert "--trust" in capsys.readouterr().err


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _service_trust_state(workspace: Path) -> str:
    from app_server.blocking_client import BlockingServiceClient
    from app_server.service_state import ServiceFiles
    from core.persistence.database import default_database_path

    rpc = BlockingServiceClient(ServiceFiles(default_database_path()))
    try:
        return rpc.call("project/add", {"path": str(workspace)})["project"][
            "trustState"
        ]
    finally:
        rpc.close()


@pytest.mark.parametrize(("answer", "trusted"), [("yes", True), ("no", False)])
def test_service_tui_asks_before_trusting_a_folder_in_a_terminal(
    monkeypatch, tmp_path, capsys, answer, trusted
):
    """The in-process TUI asked; the shared-service one only said "untrusted"."""
    from core.sessions import SessionStore

    workspace = tmp_path / "untrusted"
    workspace.mkdir()
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DEEPCODE_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr("sys.stdin", _Terminal(f"{answer}\n"))
    monkeypatch.setattr(tui_app, "_silence_console_logging", lambda: None)
    opened: list[dict] = []

    class _App:
        def __init__(self, **kwargs):
            opened.append(kwargs)

        async def repl(self):
            return 0

    monkeypatch.setattr(tui_app, "TuiApp", _App)

    assert tui_app.main(["--workspace", str(workspace)]) == (0 if trusted else 1)

    err = capsys.readouterr().err
    assert "Trust this folder?" in err and str(workspace.resolve()) in err
    assert len(opened) == (1 if trusted else 0)
    assert _service_trust_state(workspace) == ("trusted" if trusted else "untrusted")
    assert SessionStore(tmp_path / "sessions").list_sessions() == []


def test_slash_help_lists_registry(monkeypatch, tmp_path, capsys):
    rc, _ = _run_tui(monkeypatch, tmp_path, "/help\n/exit\n", ["unused"])
    assert rc == 0
    out = capsys.readouterr().out
    for name in (
        "/new",
        "/resume",
        "/model",
        "/effort",
        "/permissions",
        "/transcript",
        "/skills",
        "/skill",
        "/plugins",
        "/mcp",
        "/goal",
        "/clear",
        "/exit",
    ):
        assert name in out


def test_tui_lists_plugin_and_its_mcp_without_a_model_turn(
    monkeypatch,
    tmp_path,
    capsys,
):
    from core.plugins.registry import LocalPluginRegistry
    from core.plugins.resolver import resolve_plugin

    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (plugin_root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": (
                    "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
                ),
                "name": "review-tools",
            }
        ),
        encoding="utf-8",
    )
    (plugin_root / "mcp.json").write_text(
        json.dumps(
            {
                "$schema": ("https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"),
                "mcpServers": {
                    "context": {
                        "type": "streamable-http",
                        "url": "http://127.0.0.1:8765/mcp",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    LocalPluginRegistry(tmp_path / "home" / "plugins" / "registry.json").add(
        resolve_plugin(plugin_root)
    )

    rc, provider = _run_tui(
        monkeypatch,
        tmp_path,
        "/plugins\n/mcp\n/exit\n",
        ["unused"],
    )

    assert rc == 0
    assert provider.calls == 0
    output = capsys.readouterr().out
    assert "review-tools" in output
    assert "mcp:ready" in output
    assert "plugin" in output
    assert "review-tools/context" in output


def test_tui_adds_presets_and_really_probes_without_a_model_turn(
    monkeypatch,
    tmp_path,
    capsys,
):
    home = tmp_path / "home"
    fixture = Path(__file__).parent / "fixtures" / "mcp_runtime_server.py"
    home.mkdir()
    (home / "deepcode_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "fixture": {
                        "type": "stdio",
                        "command": sys.executable,
                        "args": [str(fixture)],
                        "enabled": False,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    rc, provider = _run_tui(
        monkeypatch,
        tmp_path,
        "/mcp presets\n/mcp add context7\n/mcp test fixture\n/mcp\n/exit\n",
        ["unused"],
    )

    assert rc == 0
    assert provider.calls == 0
    output = capsys.readouterr().out
    assert "Bundled MCP presets" in output
    assert "notion" in output
    assert "added MCP preset context7 in disabled state" in output
    assert "MCP test passed for fixture: 3 tools, 1 resources, 1 prompts" in output
    assert "tested" in output


# -- /mcp status view ----------------------------------------------------------


def _mcp_server(**overrides):
    from types import SimpleNamespace

    values = {
        "id": "srv",
        "name": "ctx",
        "plugin_id": None,
        "transport": "stdio",
        "command": None,
        "url": None,
        "enabled": True,
        "configuration_state": "configured",
        "configuration_message": "",
        "auth_state": "not_required",
        "runtime_state": "stopped",
        "runtime_message": "",
        "tool_count": 0,
        "resource_count": 0,
        "prompt_count": 0,
        "missing_env_keys": (),
        "source": "user",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_mcp_rows_maps_states_to_icons_and_details():
    from types import SimpleNamespace

    from cli.tui.mcp_view import mcp_rows

    rows = {
        row.name: row
        for row in mcp_rows(
            SimpleNamespace(
                servers=[
                    _mcp_server(
                        name="ready",
                        runtime_state="connected",
                        tool_count=3,
                        prompt_count=1,
                        resource_count=1,
                    ),
                    _mcp_server(name="tested", runtime_state="tested", tool_count=1),
                    _mcp_server(name="starting", runtime_state="connecting"),
                    _mcp_server(name="stopped"),
                    _mcp_server(name="deferred", runtime_state="deferred"),
                    _mcp_server(name="off", configuration_state="disabled"),
                    _mcp_server(
                        name="bad",
                        configuration_state="invalid",
                        configuration_message="bad args",
                    ),
                    _mcp_server(
                        name="creds",
                        configuration_state="missing_credentials",
                        configuration_message="missing TOKEN",
                        missing_env_keys=("TOKEN",),
                    ),
                    _mcp_server(
                        name="down",
                        runtime_state="failed",
                        runtime_message="refused",
                    ),
                ]
            )
        )
    }
    assert rows["ready"].status == "ready"
    assert rows["ready"].detail == "Ready (3 tools, 1 prompt, 1 resource)"
    assert rows["tested"].detail == "Test passed (1 tool)"
    assert (rows["starting"].status, rows["starting"].detail) == (
        "starting",
        "Connecting…",
    )
    assert (rows["stopped"].status, rows["stopped"].detail) == (
        "idle",
        "Not connected",
    )
    assert rows["deferred"].detail == "On demand"
    assert rows["off"].status == "disabled"
    assert rows["bad"].status == "failed" and rows["bad"].error == "bad args"
    assert rows["creds"].status == "failed" and "TOKEN" in rows["creds"].error
    assert rows["down"].status == "failed" and rows["down"].error == "refused"


def test_mcp_rows_prefers_configuration_failures_and_offers_login():
    from types import SimpleNamespace

    from cli.tui.mcp_view import mcp_rows

    rows = {
        row.name: row
        for row in mcp_rows(
            SimpleNamespace(
                servers=[
                    _mcp_server(name="ctx", auth_state="login_required"),
                    _mcp_server(name="authing", auth_state="authorizing"),
                    _mcp_server(
                        name="conflict",
                        configuration_state="invalid",
                        configuration_message="bad",
                        runtime_state="connected",
                    ),
                ]
            )
        )
    }
    assert rows["ctx"].status == "login"
    assert rows["ctx"].hint == "run /mcp login ctx"
    assert rows["authing"].status == "starting"
    assert rows["conflict"].status == "failed"  # config beats runtime
    assert mcp_rows(SimpleNamespace(servers=[])) == []


def test_mcp_status_view_moves_clamps_and_opens_details():
    from cli.tui.mcp_view import McpRow, McpStatusView

    view = McpStatusView(
        [
            McpRow("alpha", "ready", "Ready (2 tools)"),
            McpRow("beta", "failed", "Failed", error="refused"),
        ]
    )
    view._move(-1)
    assert view._selected == 0  # clamps, never wraps
    view._move(99)
    assert view._selected == 1

    view._enter()
    assert view._mode == "detail"
    body = "".join(text for _style, text in view._body_fragments())
    assert "beta" in body and "refused" in body

    assert view._back() is True and view._mode == "list"
    assert view._back() is False

    header = "".join(text for _style, text in view._header_fragments())
    assert "Manage MCP servers" in header
    assert "1 ready" in header and "1 failed" in header

    empty = McpStatusView([])
    empty._enter()
    assert empty._mode == "list"
    empty_body = "".join(text for _style, text in empty._body_fragments())
    assert "No MCP servers configured" in empty_body


def test_mcp_status_view_tests_a_connection_and_reloads():
    from cli.tui.mcp_view import McpRow, McpStatusView

    original = [
        McpRow("ctx", "failed", "Failed", error="refused"),
        McpRow("other", "idle", "Not connected"),
    ]
    updated = [
        McpRow("ctx", "ready", "Test passed (3 tools)"),
        McpRow("other", "idle", "Not connected"),
    ]
    calls: list[tuple] = []

    async def tester(name):
        calls.append(("test", name))
        return "ctx: connected — 3 tools"

    async def reloader():
        calls.append(("reload",))
        return updated

    view = McpStatusView(original, tester=tester, reloader=reloader)
    view._selected = 1  # the selection follows the server that was tested
    asyncio.run(view._test("ctx"))

    assert calls == [("test", "ctx"), ("reload",)]
    assert [row.status for row in view._rows] == ["ready", "idle"]
    assert view._selected == 0
    assert view._testing is None
    assert "connected" in view._notice
    hint = "".join(text for _style, text in view._hint_fragments())
    assert "ctx: connected" in hint and "t test" in hint


def test_mcp_status_view_reports_a_failed_test_and_ignores_reentry():
    from cli.tui.mcp_view import McpRow, McpStatusView

    async def tester(name):
        raise RuntimeError("boom")

    async def reloader():
        return [McpRow("ctx", "failed", "Failed", error="boom")]

    view = McpStatusView(
        [McpRow("ctx", "idle", "Not connected")],
        tester=tester,
        reloader=reloader,
    )
    asyncio.run(view._test("ctx"))

    assert "failed" in view._notice and "boom" in view._notice
    assert view._rows[0].status == "failed"
    hint_style = view._hint_fragments()[0][0]
    assert hint_style == theme.MCP_ERROR_STYLE_PTK

    # A second probe while one is running is ignored.
    view._testing = "ctx"
    asyncio.run(view._test("ctx"))
    assert view._testing == "ctx"


def test_probe_mcp_server_reports_counts_or_the_error():
    from types import SimpleNamespace

    import cli.tui.app as app_mod

    def build(result):
        app = object.__new__(app_mod.TuiApp)
        app.thread_client = SimpleNamespace(
            project=SimpleNamespace(id="p"),
            mcp=SimpleNamespace(probe=lambda name, project_id=None: result),
        )
        return app

    ok = SimpleNamespace(
        ok=True, tool_count=3, resource_count=1, prompt_count=2, error=None
    )
    assert asyncio.run(app_mod.TuiApp._probe_mcp_server(build(ok), "ctx")) == (
        "ctx: connected — 3 tools, 1 resources, 2 prompts"
    )

    failed = SimpleNamespace(
        ok=False, tool_count=0, resource_count=0, prompt_count=0, error="refused"
    )
    assert asyncio.run(app_mod.TuiApp._probe_mcp_server(build(failed), "ctx")) == (
        "ctx: refused"
    )


def test_mcp_command_opens_the_status_view_only_when_interactive():
    from types import SimpleNamespace

    import cli.tui.app as app_mod

    calls: list[str] = []

    async def fake_show():
        calls.append("view")

    app = object.__new__(app_mod.TuiApp)
    app.thread_client = SimpleNamespace(project=SimpleNamespace(id="p"))
    app.list_mcp_servers = lambda: "TEXT"
    app.show_mcp_status = fake_show

    app.reader = SimpleNamespace(interactive=False)
    assert asyncio.run(app_mod.TuiApp.manage_mcp(app, "")) == "TEXT"
    assert asyncio.run(app_mod.TuiApp.manage_mcp(app, "list")) == "TEXT"
    assert calls == []

    app.reader.interactive = True
    assert asyncio.run(app_mod.TuiApp.manage_mcp(app, "")) is None
    assert asyncio.run(app_mod.TuiApp.manage_mcp(app, "list")) is None
    assert calls == ["view", "view"]


def test_show_mcp_status_reports_inventory_errors(monkeypatch):
    from types import SimpleNamespace

    import cli.tui.app as app_mod

    built: list[int] = []

    class BoomView:
        def __init__(self, *_args, **_kwargs):
            built.append(1)

    monkeypatch.setattr(app_mod.mcp_view, "McpStatusView", BoomView)

    def broken(project_id):
        raise ValueError("boom")

    app = object.__new__(app_mod.TuiApp)
    app.thread_client = SimpleNamespace(
        project=SimpleNamespace(id="p"),
        mcp=SimpleNamespace(list=broken),
    )

    assert asyncio.run(app_mod.TuiApp.show_mcp_status(app)) == "MCP error: boom"
    assert built == []


def test_show_mcp_status_builds_rows_and_runs_the_view(monkeypatch):
    from types import SimpleNamespace

    import cli.tui.app as app_mod

    seen: dict[str, object] = {}

    class FakeView:
        def __init__(self, rows, **kwargs):
            seen["rows"] = rows
            seen["kwargs"] = kwargs

        async def run(self):
            seen["ran"] = True

    monkeypatch.setattr(app_mod.mcp_view, "McpStatusView", FakeView)

    app = object.__new__(app_mod.TuiApp)
    app.thread_client = SimpleNamespace(
        project=SimpleNamespace(id="p"),
        mcp=SimpleNamespace(
            list=lambda project_id: SimpleNamespace(
                servers=[_mcp_server(name="ctx", runtime_state="connected")]
            )
        ),
    )

    assert asyncio.run(app_mod.TuiApp.show_mcp_status(app)) is None
    assert [row.name for row in seen["rows"]] == ["ctx"]
    assert seen["ran"] is True
    # The view can probe and reload through the app (lessweb's reconnect).
    assert callable(seen["kwargs"]["tester"])
    assert callable(seen["kwargs"]["reloader"])


def test_unknown_command_hints(monkeypatch, tmp_path, capsys):
    rc, _ = _run_tui(monkeypatch, tmp_path, "/nope\n/exit\n", ["unused"])
    assert rc == 0
    assert "unknown command" in capsys.readouterr().out


def test_cli_permissions_are_session_scoped_and_full_access_is_confirmed(
    monkeypatch,
    tmp_path,
    capsys,
):
    rc, _ = _run_tui(
        monkeypatch,
        tmp_path,
        (
            "/permissions\n"
            "/permissions read-only\n"
            "/permissions full-access\n"
            "no\n"
            "/permissions\n"
            "/permissions full-access\n"
            "yes\n"
            "/permissions\n"
            "/permissions inherit\n"
            "/permissions unsafe\n"
            "/exit\n"
        ),
        ["unused"],
    )

    assert rc == 0
    out = capsys.readouterr().out
    assert "New Turns: inherit · effective: default (ask)" in out
    assert "New Turns: read only" in out
    assert "Full access was not enabled." in out
    assert "New Turns: full access" in out
    assert "New submissions use this access" in out
    assert "usage: /permissions [ask|read-only|full-access|inherit]" in out


def test_cli_renderer_marks_a_nonzero_command_as_failed():
    output = io.StringIO()
    renderer = EventRenderer(
        Console(file=output, color_system=None, width=120),
    )

    renderer.on_event(
        Event(
            "1",
            ToolCompleted(
                "bash-failed",
                "bash",
                True,
                "[exit 2]\nruff failed",
            ),
        )
    )

    rendered = output.getvalue()
    assert "bash failed" in rendered
    assert "[exit 2]" in rendered


def _reasoning_events() -> list[Event]:
    return [
        Event("1", AgentReasoningStarted("reasoning-1", effort="high")),
        Event(
            "2",
            AgentReasoningDelta(
                "reasoning-1",
                ReasoningChannel.SUMMARY,
                "Checked inputs.\nAdditional summary detail.",
            ),
        ),
        Event(
            "3",
            AgentReasoningDelta(
                "reasoning-1",
                ReasoningChannel.PROVIDER_TRACE,
                "Provider trace detail.",
            ),
        ),
        Event(
            "4",
            AgentReasoningCompleted(
                "reasoning-1",
                summary_text="Checked inputs.\nAdditional summary detail.",
                trace_text="Provider trace detail.",
                availability=ReasoningAvailability.AVAILABLE,
                effort="high",
                duration_ms=2200,
            ),
        ),
    ]


@pytest.mark.parametrize(
    ("mode", "included", "excluded"),
    [
        (
            TranscriptMode.NORMAL,
            ("Thought for 2s", "Checked inputs."),
            ("Additional summary detail.", "Provider trace detail."),
        ),
        (
            TranscriptMode.VERBOSE,
            (
                "Thought for 2s",
                "Additional summary detail.",
                "Provider trace detail.",
            ),
            (),
        ),
        (
            TranscriptMode.SUMMARY,
            (),
            ("Thought for 2s", "Checked inputs.", "Provider trace detail."),
        ),
    ],
)
def test_cli_reasoning_respects_transcript_mode(mode, included, excluded):
    output = io.StringIO()
    renderer = EventRenderer(
        Console(file=output, color_system=None, width=120),
        transcript_mode=mode,
    )

    for event in _reasoning_events():
        renderer.on_event(event)

    rendered = output.getvalue()
    for text in included:
        assert text in rendered
    for text in excluded:
        assert text not in rendered


def test_verbose_reasoning_is_indented_under_its_card():
    """The full reasoning reads as the card's body, not as stray prose."""
    output = io.StringIO()
    renderer = EventRenderer(
        Console(file=output, color_system=None, width=40),
        transcript_mode=TranscriptMode.VERBOSE,
    )
    thought = (
        "先读取 main.js，确认 relic_offer 在哪里触发，再决定埋点的位置。\n\n"
        "- 检查 death 事件"
    )
    renderer.on_event(Event("1", AgentReasoningStarted("r1", effort="high")))
    renderer.on_event(
        Event("2", AgentReasoningDelta("r1", ReasoningChannel.SUMMARY, thought))
    )
    renderer.on_event(
        Event(
            "3",
            AgentReasoningCompleted(
                "r1",
                summary_text=thought,
                trace_text="",
                availability=ReasoningAvailability.AVAILABLE,
                effort="high",
                duration_ms=2200,
            ),
        )
    )

    lines = [line.rstrip() for line in output.getvalue().splitlines()]
    card = next(i for i, line in enumerate(lines) if "Thought for 2s" in line)
    assert lines[card + 1 :] == [
        "  先读取 main.js，确认 relic_offer 在哪",
        "  里触发，再决定埋点的位置。",
        "",
        "   • 检查 death 事件",
    ]


def test_the_reasoning_preview_wraps_under_its_card_and_keeps_words():
    output = io.StringIO()
    renderer = EventRenderer(Console(file=output, color_system=None, width=40))
    thought = "**先读取** main.js，确认 `relic_offer` 在哪里触发，再决定埋点的位置。"
    renderer.on_event(Event("1", AgentReasoningStarted("r1", effort="high")))
    renderer.on_event(
        Event("2", AgentReasoningDelta("r1", ReasoningChannel.SUMMARY, thought))
    )
    renderer.on_event(
        Event(
            "3",
            AgentReasoningCompleted(
                "r1",
                summary_text=thought,
                trace_text="",
                availability=ReasoningAvailability.AVAILABLE,
                effort="high",
                duration_ms=2200,
            ),
        )
    )

    lines = [line.rstrip() for line in output.getvalue().splitlines()]
    card = next(i for i, line in enumerate(lines) if "Thought for 2s" in line)
    assert lines[card + 1 :] == [
        "  先读取 main.js，确认 relic_offer 在哪",
        "  里触发，再决定埋点的位置。",
    ]


def test_a_summary_line_drops_markdown_marks_but_keeps_identifiers():
    from cli.tui.renderer import _clean_line

    assert _clean_line("## **Plan**: check `relic_offer` and _why_") == (
        "Plan: check relic_offer and why"
    )
    for text in ("self._cache", "os._exit(1)", "*args / **kwargs", "a * b"):
        assert _clean_line(text) == text
    assert _clean_line("open `__init__.py` and `*.py`") == "open __init__.py and *.py"
    # Chinese has no spaces around bold; marks around a code span go too.
    assert _clean_line("这是**重点**内容") == "这是重点内容"
    assert _clean_line("**`relic_offer`** 在哪里触发") == "relic_offer 在哪里触发"
    # A rule is not a line of thought.
    assert [_clean_line(rule) for rule in ("***", "- - -", "___")] == ["", "", ""]


def test_a_summary_line_is_cleaned_in_linear_time():
    """The status line cleans the newest reasoning line on every repaint."""
    from time import perf_counter

    from cli.tui.renderer import _clean_line

    started = perf_counter()
    for text in (" _x" * 7000, " *x" * 7000, " **x" * 5000, "`" * 4000):
        _clean_line(text)
    assert perf_counter() - started < 0.5


def test_cli_status_line_tracks_live_reasoning_without_printing_deltas():
    output = io.StringIO()
    renderer = EventRenderer(Console(file=output, color_system=None, width=120))
    events = _reasoning_events()

    renderer.on_event(events[0])
    renderer.on_event(events[1])

    status = renderer.status_line()
    assert "Thinking" in status
    assert "High" in status
    # A RUNNING block is summarised by its newest line, dsh's live Think row.
    # Pinning the first line froze this detail on the opening sentence for the
    # whole turn, which read as a hung UI.
    assert "Additional summary detail." in status
    assert "Checked inputs." not in status
    assert output.getvalue() == ""


def test_cli_status_fragments_animate_while_work_runs_and_settle_when_idle():
    """The status line is the TUI's only animated surface.

    Motion is a pure function of elapsed time (spinner phase + dsh's glare
    sweep), so a repaint mid-turn must produce fragments that differ from
    the still, single-fragment idle line — and never print anything.
    """
    output = io.StringIO()
    renderer = EventRenderer(Console(file=output, color_system=None, width=120))

    idle = renderer.status_fragments()
    assert len(idle) == 1
    assert "Transcript" in idle[0][1]

    renderer.on_event(Event("1", AgentReasoningStarted("reasoning-1", effort="high")))
    running = renderer.status_fragments()

    assert running[0][1].strip() in animation.SPINNER_FRAMES
    assert "".join(text for _style, text in running[1:]).startswith("Thinking")
    assert output.getvalue() == ""


































_TEST_RUN = "\n".join(
    ["===== test session starts ====="]
    + [f"tests/test_{index}.py ......" for index in range(60)]
    + ["===== 360 passed in 1.2s ====="]
)










































































# --- directory scoping (P2-L5c: central storage, per-directory view) --------




















































# -- status gauge and Shift+Tab ------------------------------------------------

import sys as _sys
for _mname, _mod in list(_sys.modules.items()):
    if _mname == __name__ or _mname.startswith(__name__ + "_part"):
        for _k, _v in list(globals().items()):
            if _k not in _mod.__dict__:
                _mod.__dict__[_k] = _v
