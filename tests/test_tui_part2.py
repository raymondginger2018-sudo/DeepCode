"""Offline tests for the interactive TUI (piped mode, scripted provider).

The TUI's InputReader falls back to plain stdin when not a TTY, so the whole
REPL is drivable by monkeypatched stdin — no pty needed. The provider is
scripted (no network); session persistence goes to a tmp store via
DEEPCODE_SESSIONS_DIR.
"""

from __future__ import annotations

try:
    from .test_tui_part2_part2 import test_goal_edit_uses_stable_identity_without_a_revision_retry_loop, test_goal_continue_command_uses_the_shared_goal_extension, test_new_resets_history_and_model_switch_keeps_it, test_effort_switch_preserves_history_and_session_selection, test_context_switch_preserves_history_and_session_selection, test_clear_keeps_the_same_persistent_session, test_session_persisted_and_resumable, test_startup_resume_shows_history_without_running_another_turn, test_resume_replay_shows_only_what_people_said, test_resume_without_arg_lists_sessions, test_session_metadata_stamped, test_resume_scoped_to_directory, test_cross_directory_resume_hints_origin, test_same_directory_resume_has_no_hint, test_expand_file_refs, test_file_refs_fenced_to_workspace, test_interactive_ctrl_c_becomes_a_turn_interrupt_request, test_rename_command_updates_the_stored_session_title, test_delete_command_removes_a_stored_session_but_needs_an_id, test_retry_command_reruns_the_last_turn_as_a_new_turn, test_command_argument_completion_comes_from_the_registry, test_picker_filters_by_title_and_wraps_navigation, test_picker_shift_tab_cycles_the_highlighted_variant, test_compact_picker_renders_one_line_per_row_with_a_marker, test_compact_picker_shows_six_rows_and_pages_the_rest, test_compact_picker_keeps_the_filter_and_the_variant, test_model_picker_offers_the_full_directory_and_switches, test_model_picker_cancel_at_the_reasoning_step_keeps_the_model, test_model_picker_skips_the_reasoning_step_without_a_ladder, test_model_picker_offers_auto_off_when_levels_are_unpublished, test_resume_picker_marks_current_session_and_resumes_choice, test_agent_preset_overview_shows_the_deny_list, test_efforts_read_as_the_desktop_names_them, test_tui_text_names_keys_one_way, test_a_picker_row_is_found_by_the_value_you_would_type, test_last_input_tokens_keeps_the_latest_request_across_turns, test_status_footer_shows_model_effort_access_context_and_hints, test_status_footer_drops_hints_before_state_on_a_narrow_terminal, test_shift_tab_cycle_never_escalates_to_full_access, test_cycle_access_commits_without_a_running_loop, test_commit_access_serializes_and_refreshes_the_prompt
except ImportError:
    from test_tui_part2_part2 import test_goal_edit_uses_stable_identity_without_a_revision_retry_loop, test_goal_continue_command_uses_the_shared_goal_extension, test_new_resets_history_and_model_switch_keeps_it, test_effort_switch_preserves_history_and_session_selection, test_context_switch_preserves_history_and_session_selection, test_clear_keeps_the_same_persistent_session, test_session_persisted_and_resumable, test_startup_resume_shows_history_without_running_another_turn, test_resume_replay_shows_only_what_people_said, test_resume_without_arg_lists_sessions, test_session_metadata_stamped, test_resume_scoped_to_directory, test_cross_directory_resume_hints_origin, test_same_directory_resume_has_no_hint, test_expand_file_refs, test_file_refs_fenced_to_workspace, test_interactive_ctrl_c_becomes_a_turn_interrupt_request, test_rename_command_updates_the_stored_session_title, test_delete_command_removes_a_stored_session_but_needs_an_id, test_retry_command_reruns_the_last_turn_as_a_new_turn, test_command_argument_completion_comes_from_the_registry, test_picker_filters_by_title_and_wraps_navigation, test_picker_shift_tab_cycles_the_highlighted_variant, test_compact_picker_renders_one_line_per_row_with_a_marker, test_compact_picker_shows_six_rows_and_pages_the_rest, test_compact_picker_keeps_the_filter_and_the_variant, test_model_picker_offers_the_full_directory_and_switches, test_model_picker_cancel_at_the_reasoning_step_keeps_the_model, test_model_picker_skips_the_reasoning_step_without_a_ladder, test_model_picker_offers_auto_off_when_levels_are_unpublished, test_resume_picker_marks_current_session_and_resumes_choice, test_agent_preset_overview_shows_the_deny_list, test_efforts_read_as_the_desktop_names_them, test_tui_text_names_keys_one_way, test_a_picker_row_is_found_by_the_value_you_would_type, test_last_input_tokens_keeps_the_latest_request_across_turns, test_status_footer_shows_model_effort_access_context_and_hints, test_status_footer_drops_hints_before_state_on_a_narrow_terminal, test_shift_tab_cycle_never_escalates_to_full_access, test_cycle_access_commits_without_a_running_loop, test_commit_access_serializes_and_refreshes_the_prompt  # type: ignore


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
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text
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


def test_status_reports_the_turn_itself_while_the_provider_is_silent():
    """The commonest state has no tool and no reasoning to name.

    A turn spends most of its life waiting for the first token. Reporting
    nothing there left the status line reading "Transcript: normal" for
    ten seconds at a time, which is indistinguishable from a hung UI.
    """
    output = io.StringIO()
    renderer = EventRenderer(Console(file=output, color_system=None, width=100))

    assert "Transcript" in renderer.status_line()

    renderer.on_event(Event("1", TurnStarted()))
    assert "Working" in renderer.status_line()

    renderer.on_event(Event("2", AgentMessageDelta("half an ans", "m1")))
    assert "Responding" in renderer.status_line()

    # A tool outranks both: it is what the user is actually waiting on.
    renderer.on_event(
        Event(
            "3",
            ToolStarted(
                "call-1",
                "bash",
                activity=ToolActivity(ToolActivityKind.RUN, "Run", "pytest -q"),
            ),
        )
    )
    assert "Run" in renderer.status_line()
    renderer.on_event(Event("4", ToolCompleted("call-1", "bash", False, "ok")))

    renderer.on_event(Event("5", TaskComplete("done", "completed")))
    assert "Transcript" in renderer.status_line()


def test_status_settles_when_a_turn_is_interrupted():
    output = io.StringIO()
    renderer = EventRenderer(Console(file=output, color_system=None, width=100))
    renderer.on_event(Event("1", TurnStarted()))
    renderer.on_event(
        Event(
            "2",
            ToolStarted(
                "call-1",
                "bash",
                activity=ToolActivity(ToolActivityKind.RUN, "Run", "sleep 60"),
            ),
        )
    )
    assert "Run" in renderer.status_line()

    # Esc cancels the turn task. No terminal EVENT follows a cancellation —
    # the task that would emit it is the one that was cancelled — so the
    # interrupt path settles the status itself.
    renderer.settle_turn()
    assert "Transcript" in renderer.status_line()

    # And the ordinary path still settles on the kernel's own terminal event.
    renderer.on_event(Event("4", TurnStarted()))
    assert "Working" in renderer.status_line()
    renderer.on_event(Event("5", TaskComplete(None, "completed")))
    assert "Transcript" in renderer.status_line()


def test_status_line_reports_the_newest_tool_and_counts_the_rest():
    output = io.StringIO()
    renderer = EventRenderer(
        Console(file=output, color_system=None, width=120),
        workspace="/repo",
    )

    renderer.on_event(
        Event(
            "1",
            ToolStarted(
                "call-1",
                "grep",
                activity=ToolActivity(ToolActivityKind.SEARCH, "Search", "def resolve"),
            ),
        )
    )
    renderer.on_event(
        Event(
            "2",
            ToolStarted(
                "call-2",
                "read",
                activity=ToolActivity(
                    ToolActivityKind.READ, "Read", "/repo/core/app.py"
                ),
            ),
        )
    )

    status = renderer.status_line()
    assert "Read" in status
    assert "core/app.py" in status
    assert "+1 running" in status


def test_the_prompt_repaints_only_while_something_is_moving(
    monkeypatch, tmp_path
) -> None:
    """An idle TUI must cost nothing.

    prompt_toolkit's own ``refresh_interval`` is a metronome: at animation
    speed it repaints a line that never changes, all day, for ~10% of a
    core. The animation loop asks the renderer instead, and settles with
    one last repaint so the line does not freeze mid-spinner.
    """

    class InteractiveInput(io.StringIO):
        def isatty(self) -> bool:
            return True

    repaints: list[int] = []

    class FakeApp:
        def invalidate(self) -> None:
            repaints.append(1)

    class FakePromptSession:
        def __init__(self, **kwargs: Any) -> None:
            self.app = FakeApp()

    monkeypatch.setattr("sys.stdin", InteractiveInput())
    monkeypatch.setattr("cli.tui.input.PromptSession", FakePromptSession)
    monkeypatch.setattr("cli.tui.input._HISTORY_PATH", tmp_path / "history")

    working = False
    reader = InputReader(
        str(tmp_path),
        status_provider=lambda: [("", "status")],
        activity_probe=lambda: working,
    )

    async def _observe() -> None:
        nonlocal working
        task = asyncio.create_task(reader._animate())
        try:
            await asyncio.sleep(0.4)
            assert repaints == [], "an idle prompt is never repainted"

            working = True
            await asyncio.sleep(0.45)
            during = len(repaints)
            assert during >= 3, f"animation should repaint ~10x/s, saw {during}"

            working = False
            await asyncio.sleep(0.45)
            # Exactly one trailing repaint: the line settles, then stays still.
            assert len(repaints) == during + 1
        finally:
            task.cancel()

    # Driven by hand: an ``async def`` test here is only ever reported as "not
    # natively supported" (no async plugin is installed) instead of exercising
    # anything.
    _run_async(_observe())


def test_banner_draws_the_logo_and_falls_back_on_a_narrow_terminal(
    monkeypatch,
    tmp_path,
):
    """The brand is the logo; a terminal too narrow for it still gets one.

    The art's rows print independently (nothing aligns across them), so the
    only width question is whether the mark fits at all.
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _patch_provider(monkeypatch, _ScriptedProvider(["unused"]))
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DEEPCODE_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    import core.sessions.store as store_mod

    monkeypatch.setattr(store_mod, "_DEFAULT_STORE", None)

    app = tui_app.TuiApp(
        shared_service=False,
        workspace=str(workspace),
        model=None,
        max_iterations=20,
        trust_workspace=True,
    )
    try:
        wide = io.StringIO()
        app.console = Console(file=wide, color_system=None, width=100)
        app._banner()
        rendered = wide.getvalue()
        assert theme.BRAND_ART[0][0] in rendered
        assert "DeepCode" in rendered
        assert theme.BRAND_TAGLINE in rendered

        narrow = io.StringIO()
        app.console = Console(file=narrow, color_system=None, width=12)
        app._banner()
        squeezed = narrow.getvalue()
        assert theme.BRAND_ART[0][0] not in squeezed
        assert theme.BRAND_MARK in squeezed
        assert "DeepCode" in squeezed
    finally:
        app.goal_controller.close()
        asyncio.run(app.thread_client.close())
        if app._session_activity is not None:
            app._session_activity.close()


def test_text_fits_to_terminal_cells_not_characters():
    """A CJK glyph is two columns; ``len`` says one, and the row wraps."""
    wide = "读取文件内容并总结"  # 9 glyphs, 18 cells

    head = text_fitting.fit_head(wide, 10)
    assert cell_len(head) <= 10
    assert head.startswith("读取")

    tail = text_fitting.fit_tail(wide, 10)
    assert cell_len(tail) <= 10
    assert tail.endswith("总结")

    # Something already inside the budget comes back untouched.
    assert text_fitting.fit_head("short", 40) == "short"
    assert text_fitting.fit_tail("short", 40) == "short"


def _wrapped(text: str, width: int) -> list[str]:
    return [line.plain for line in text_fitting.wrap_text(Text(text), width)]


def test_cjk_prose_breaks_between_characters_and_keeps_words_whole():
    """Rich breaks only at spaces, and CJK text has none between words.

    A CJK run jumped whole to the next line, leaving a short one behind, or
    was cut at the edge, splitting an English word inside it ("rel|ic_offer").
    """
    text = "埋点：run_start、death、relic_offer 这些事件都要记录下来，并且在面板里展示出来以便调试。"
    assert _wrapped(text, 30) == [
        "埋点：run_start、death、",  # "relic_offer" would cross the edge
        "relic_offer 这些事件都要记录下",
        "来，并且在面板里展示出来以便调",
        "试。",
    ]
    # Text with spaces wraps at them, as before.
    sentence = "This sentence is long enough that it has to wrap at least once."
    assert _wrapped(sentence, 40) == [
        "This sentence is long enough that it has",
        "to wrap at least once.",
    ]


def test_cjk_punctuation_never_starts_or_ends_a_line_on_the_wrong_side():
    lines = _wrapped("他说：“你好”。然后离开了这个房间，没有再回来。", 12)
    assert lines == ["他说：“你", "好”。然后离", "开了这个房", "间，没有再回", "来。"]
    assert all(cell_len(line) <= 12 for line in lines)


def test_straight_quotes_stay_with_the_text_they_enclose():
    assert _wrapped('然后点击"保存"按钮即可。', 10) == [
        "然后点",
        '击"保存"按',
        "钮即可。",
    ]


def test_leading_spaces_stay_with_the_first_word():
    """An indented line too long for the width keeps its indent."""
    url = "https://example.com/a/very/long/path/that/does/not/fit"
    first, *_ = _wrapped(" " * 12 + url, 40)
    assert first == " " * 12 + url[:28]


def test_a_word_wider_than_the_line_is_cut_at_the_edge():
    assert _wrapped("averyveryverylongidentifier and more", 10) == [
        "averyveryv",
        "erylongide",
        "ntifier",
        "and more",
    ]
    # Every line keeps at least one character, even one wider than the line,
    # and a combining accent stays with the character it marks.
    assert _wrapped("中文", 1) == ["中", "文"]
    assert _wrapped("中\u0301文", 1) == ["中\u0301", "文"]


def test_workspace_paths_shorten_only_when_they_are_paths():
    assert text_fitting.workspace_path("/repo/core/app.py", "/repo") == "core/app.py"
    # Outside the workspace it stays absolute (home-folded), and a value that
    # is not a path — a command, a search pattern — is never touched.
    assert text_fitting.workspace_path("/etc/hosts", "/repo") == "/etc/hosts"
    assert text_fitting.workspace_path("ls -la /repo", "/repo") == "ls -la /repo"
    # A relative argument keeps its shape, minus the "./" tools carry around.
    assert text_fitting.workspace_path("./core/app.py", "/repo") == "core/app.py"
    assert text_fitting.workspace_path("core/app.py", "/repo") == "core/app.py"


def test_sweep_crosses_the_label_then_holds_off_it_for_the_rest_of_the_cycle():
    """dsh's keyframes: travel to the far edge by 90%, then a beat.

    Without the hold the band re-enters the moment it leaves and the label
    strobes; the beat is what makes it read as a sweep.
    """
    width = 12
    starts = [animation.sweep_span(width, t / 20)[0] for t in range(0, 47)]
    assert starts == sorted(starts), "the band never moves backwards mid-cycle"

    # Inside the hold (the last 10% of the cycle) nothing is lit.
    hold = animation.SWEEP_SECONDS * animation.SWEEP_HOLD
    start, end = animation.sweep_span(width, hold + 0.01)
    assert start == end

    # And the next cycle starts over.
    assert animation.sweep_span(width, animation.SWEEP_SECONDS + 0.01)[0] == 0


def test_shimmer_and_spinner_are_pure_functions_that_lose_nothing():
    label = "Thinking"
    for tick in range(0, 60):
        elapsed = tick / 20
        fragments = animation.shimmer(label, elapsed, base_style="a", glare_style="b")
        assert "".join(text for _style, text in fragments) == label
        assert animation.spinner_frame(elapsed) in animation.SPINNER_FRAMES
    # Pure: the same instant renders the same frame, always.
    assert animation.spinner_frame(1.5) == animation.spinner_frame(1.5)
    assert animation.spinner_frame(0.0) == animation.SPINNER_FRAMES[0]


def test_tool_cards_name_paths_the_way_the_user_would_type_them():
    output = io.StringIO()
    renderer = EventRenderer(
        Console(file=output, color_system=None, width=100),
        workspace="/repo",
    )

    renderer.on_event(
        Event(
            "1",
            ToolStarted(
                "call-1",
                "read",
                activity=ToolActivity(
                    ToolActivityKind.READ,
                    "Read",
                    "/repo/core/tui/renderer.py",
                ),
            ),
        )
    )

    rendered = output.getvalue()
    assert "core/tui/renderer.py" in rendered
    assert "/repo/core" not in rendered


def _settled_elbow(
    result: str,
    *,
    mode: TranscriptMode = TranscriptMode.NORMAL,
    kind: ToolActivityKind = ToolActivityKind.RUN,
    width: int = 100,
) -> list[str]:
    from core.events.protocol import summarize_result

    output = io.StringIO()
    renderer = EventRenderer(
        Console(file=output, color_system=None, width=width),
        transcript_mode=mode,
    )
    activity = ToolActivity(kind, kind.value.title(), "subject")
    renderer.on_event(Event("1", ToolStarted("call", "tool", activity=activity)))
    renderer.on_event(
        Event("2", ToolCompleted("call", "tool", False, summarize_result(result)))
    )
    lines = output.getvalue().splitlines()
    elbow = next(index for index, line in enumerate(lines) if "⎿" in line)
    return lines[elbow:]


def test_a_command_result_reads_by_both_ends_on_one_line():
    shown = _settled_elbow(_TEST_RUN)

    assert len(shown) == 1
    assert "test session starts ===== … ===== 360 passed" in shown[0]


def test_a_two_line_command_result_shows_both_lines_side_by_side():
    (elbow,) = _settled_elbow("[exit 1]\nnpm ERR! missing script: test")

    assert "[exit 1] · npm ERR! missing script: test" in elbow


def test_a_result_without_its_card_reads_by_its_first_line():
    output = io.StringIO()
    renderer = EventRenderer(Console(file=output, color_system=None, width=100))
    renderer.on_event(
        Event("1", ToolCompleted("lost", "bash", False, "first\nsecond\nlast"))
    )

    elbow = output.getvalue().splitlines()[-1]
    assert "first" in elbow and "last" not in elbow


def test_other_tools_say_what_came_back_by_their_first_line():
    listing = "\n".join(f"src/file_{index}.py" for index in range(20))
    (elbow,) = _settled_elbow(listing, kind=ToolActivityKind.LIST)

    assert "src/file_0.py" in elbow
    assert "file_19" not in elbow


def test_a_short_first_line_leaves_the_room_to_the_last():
    from cli.tui.renderer import _fit_ends

    shown = _fit_ends(
        "[exit 1]",
        "AssertionError: expected 3, got 4 in test_calculator",
        40,
        skipped=True,
    )
    assert shown.startswith("[exit 1] … AssertionError: expected 3")
    # The short first line takes only what it needs; the rest goes to the last.
    assert 38 <= len(shown) <= 40


def test_a_last_line_the_preview_cut_into_keeps_its_end():
    # Longer than the preview holds, so the preview cuts into the last line.
    shown = _settled_elbow("start\n" + "x" * 600 + " the real end", width=60)

    assert shown[0].rstrip().endswith("the real end")


def test_the_verbose_transcript_shows_what_came_back():
    elbow, *below = _settled_elbow(_TEST_RUN, mode=TranscriptMode.VERBOSE)

    assert "360 passed" in elbow
    assert any("tests/test_0.py" in line for line in below)
    assert any(line.strip() == "…" for line in below)
    assert below[-1].strip() == "===== 360 passed in 1.2s ====="


def test_verbose_wraps_a_long_line_under_the_elbow():
    error = "Error: " + "configuration key not found " * 8
    elbow, *below = _settled_elbow(error, mode=TranscriptMode.VERBOSE, width=60)

    assert len(below) >= 2
    assert all(line.startswith("   ") for line in below)
    assert "".join(line.strip() for line in below).count("configuration") == 8


def test_verbose_output_wraps_cjk_without_splitting_words():
    output = (
        "先看一下这个函数里面的处理逻辑handle_relic_offer然后再决定怎么修改它的返回值。"
    )
    elbow, *below = _settled_elbow(output, mode=TranscriptMode.VERBOSE, width=40)

    assert len(below) >= 2
    assert any("handle_relic_offer" in line for line in below)
    assert not any(line.strip().startswith("。") for line in below)


def test_verbose_survives_a_terminal_a_few_columns_wide():
    shown = _settled_elbow(_TEST_RUN, mode=TranscriptMode.VERBOSE, width=5)

    assert shown


def test_a_line_cut_at_both_ends_carries_one_mark_between_them():
    from cli.tui.renderer import _fit_ends
    from core.events.protocol import summarize_result

    head, _, tail = summarize_result("x" * 500).split("\n")
    shown = _fit_ends(head, tail, 40, skipped=True)

    assert shown.count("…") == 1


def test_elbow_names_its_card_only_while_calls_overlap():
    output = io.StringIO()
    renderer = EventRenderer(
        Console(file=output, color_system=None, width=100),
        workspace="/repo",
    )

    def start(call_id: str, subject: str) -> None:
        renderer.on_event(
            Event(
                call_id,
                ToolStarted(
                    call_id,
                    "read",
                    activity=ToolActivity(ToolActivityKind.READ, "Read", subject),
                ),
            )
        )

    # One call at a time: the elbow sits under its own card, so repeating
    # the subject would be noise.
    start("solo", "/repo/a.py")
    renderer.on_event(Event("2", ToolCompleted("solo", "read", False, "ok")))
    solo_elbow = output.getvalue().splitlines()[-1]
    assert "a.py" not in solo_elbow

    # Two in flight settle out of order, so each elbow has to say which.
    start("first", "/repo/first.py")
    start("second", "/repo/second.py")
    renderer.on_event(Event("3", ToolCompleted("second", "read", False, "ok")))
    renderer.on_event(Event("4", ToolCompleted("first", "read", False, "ok")))
    elbows = output.getvalue().splitlines()[-2:]
    assert "second.py" in elbows[0]
    assert "first.py" in elbows[1]


def test_plan_card_draws_the_checklist_once_per_change():
    output = io.StringIO()
    renderer = EventRenderer(Console(file=output, color_system=None, width=100))
    plan = PlanUpdated(
        plan=(
            PlanStep("survey the workspace", PlanStepStatus.COMPLETED),
            PlanStep("read the largest file", PlanStepStatus.IN_PROGRESS),
            PlanStep("summarise it", PlanStepStatus.PENDING),
        )
    )

    renderer.on_event(Event("1", plan))
    renderer.on_event(Event("2", plan))  # unchanged: nothing new to say

    rendered = output.getvalue()
    assert rendered.count("survey the workspace") == 1
    assert "1/3" in rendered
    assert "read the largest file" in rendered
    assert "summarise it" in rendered


def test_clearing_a_plan_resets_the_tui_signature():
    output = io.StringIO()
    renderer = EventRenderer(Console(file=output, color_system=None, width=100))
    plan = PlanUpdated(
        plan=(PlanStep("resurvey the workspace", PlanStepStatus.IN_PROGRESS),)
    )

    renderer.on_event(Event("1", plan))
    renderer.on_event(Event("2", PlanUpdated(plan=())))
    renderer.on_event(Event("3", plan))

    # After a clear, the same checklist must be shown again rather than being
    # mistaken for an unchanged revision.
    assert output.getvalue().count("resurvey the workspace") == 2


def test_plan_card_replaces_the_generic_card_for_the_plan_tool():
    """dsh's rule: a keyed tool view REPLACES the generic row.

    The kernel emits ToolStarted(update_plan) → PlanUpdated →
    ToolCompleted(update_plan). Rendering all three would announce the same
    act three times.
    """
    output = io.StringIO()
    renderer = EventRenderer(Console(file=output, color_system=None, width=100))

    renderer.on_event(
        Event(
            "1",
            ToolStarted(
                "plan-1",
                "update_plan",
                activity=ToolActivity(ToolActivityKind.PLAN, "Update plan", ""),
            ),
        )
    )
    renderer.on_event(
        Event(
            "2",
            PlanUpdated(plan=(PlanStep("read the repo", PlanStepStatus.IN_PROGRESS),)),
        )
    )
    renderer.on_event(
        Event("3", ToolCompleted("plan-1", "update_plan", False, "☐ read the repo"))
    )

    rendered = output.getvalue()
    assert "Update plan" not in rendered
    assert rendered.count("read the repo") == 1
    assert "Plan" in rendered


def test_a_failed_plan_call_still_reports_itself():
    output = io.StringIO()
    renderer = EventRenderer(Console(file=output, color_system=None, width=100))

    renderer.on_event(
        Event(
            "1",
            ToolStarted(
                "plan-1",
                "update_plan",
                activity=ToolActivity(ToolActivityKind.PLAN, "Update plan", ""),
            ),
        )
    )
    # No PlanUpdated: the kernel only projects one on success.
    renderer.on_event(
        Event(
            "2",
            ToolCompleted("plan-1", "update_plan", True, "two steps are in_progress"),
        )
    )

    rendered = output.getvalue()
    assert "update_plan failed" in rendered
    assert "two steps are in_progress" in rendered


def test_turn_footer_reports_usage_and_stays_silent_without_it():
    def run(with_usage: bool) -> str:
        output = io.StringIO()
        renderer = EventRenderer(Console(file=output, color_system=None, width=100))
        renderer.on_event(Event("1", TurnStarted()))
        if with_usage:
            renderer.on_event(
                Event(
                    "2",
                    ModelUsageRecorded(
                        1, {"prompt_tokens": 12480, "completion_tokens": 842}
                    ),
                )
            )
        renderer.on_event(Event("3", TaskComplete("done", "completed")))
        return output.getvalue()

    settled = run(True)
    assert "12.5k in" in settled
    assert "842 out" in settled
    # A stopwatch reading alone is not worth a line.
    assert run(False).strip() == ""


def test_summary_mode_suppresses_stream_but_keeps_final_answer():
    output = io.StringIO()
    renderer = EventRenderer(
        Console(file=output, color_system=None, width=120),
        transcript_mode=TranscriptMode.SUMMARY,
    )

    renderer.on_event(Event("1", AgentMessageDelta("final answer", "message-1")))
    renderer.on_event(
        Event(
            "2",
            AgentMessageCompleted(
                "message-1",
                "final answer",
            ),
        ),
    )
    renderer.on_event(Event("3", AgentMessage("final answer", "message-1")))

    assert output.getvalue().count("final answer") == 1


def test_interactive_input_accepts_status_and_transcript_callbacks(
    monkeypatch,
    tmp_path,
):
    captured: dict[str, Any] = {}

    class InteractiveInput(io.StringIO):
        def isatty(self) -> bool:
            return True

    class FakePromptSession:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    monkeypatch.setattr("sys.stdin", InteractiveInput())
    monkeypatch.setattr("cli.tui.input.PromptSession", FakePromptSession)
    monkeypatch.setattr("cli.tui.input._HISTORY_PATH", tmp_path / "history")

    def status_provider() -> str:
        return "Thinking"

    def toggle() -> str:
        return "verbose"

    reader = InputReader(
        str(tmp_path),
        status_provider=status_provider,
        toggle_transcript=toggle,
    )

    assert reader.interactive is True
    assert captured["bottom_toolbar"] is status_provider
    # No metronome: prompt_toolkit's refresh_interval repaints at a fixed
    # rate whether or not anything moves, and at animation speed that cost
    # ~10% of a core on an idle TUI. Repaints are driven by the activity
    # probe instead (see `_animate`).
    assert "refresh_interval" not in captured
    # `bottom-toolbar` ships as a solid reversed bar; the TUI is borderless.
    assert "noreverse" in captured["style"].style_rules[0][1]


def test_skill_command_is_one_turn_only_and_persists_invocation_metadata(
    monkeypatch,
    tmp_path,
    capsys,
):
    workspace = tmp_path / "ws"
    skill = workspace / ".deepcode" / "skills" / "review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\n"
        "name: review\n"
        "description: Review a change\n"
        "---\n"
        "Inspect concrete evidence.\n",
        encoding="utf-8",
    )

    rc, provider = _run_tui(
        monkeypatch,
        tmp_path,
        "/skill missing\n/skills\n/skill review\nrun review\n/exit\n",
        ["review complete"],
    )

    assert rc == 0
    assert provider.calls == 1
    output = capsys.readouterr().out
    assert "Skill error:" in output
    assert "selected review for the next Turn" in output
    assert "Skill review (explicit)" in output

    from core.sessions.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    stored = store.get_session(store.list_sessions()[0].session_id)
    assert stored is not None
    invocation = stored.messages[0].metadata["skillInvocations"][0]
    assert invocation["name"] == "review"
    assert invocation["invocation"] == "explicit"


def test_skills_command_prints_catalog_warnings(monkeypatch, tmp_path, capsys):
    skill = tmp_path / "ws" / ".agents" / "skills" / "commit"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\n"
        "name: commit\n"
        "description: Commit the change\n"
        "allowed-tools: Bash(git status:*), Read\n"
        "---\n"
        "Commit with a clear message.\n",
        encoding="utf-8",
    )

    rc, _provider = _run_tui(monkeypatch, tmp_path, "/skills\n/exit\n", [])

    assert rc == 0
    output = capsys.readouterr().out
    assert "commit" in output
    assert "warning:" in output
    assert "argument patterns are not enforced" in output


def _configure_fake_goal_provider(monkeypatch, tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    (home / "deepcode_config.json").write_text(
        json.dumps(
            {
                "agents": {
                    "defaults": {
                        "connection": "legacy",
                        "model": "fake-model",
                    }
                },
                "providers": {
                    "profiles": {
                        "legacy": {
                            "template": "openai",
                            "manualModels": ["fake-model"],
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )


def test_goal_command_uses_shared_goal_ledger_and_selected_skill(
    monkeypatch,
    tmp_path,
    capsys,
):
    from core.domain import ThreadGoalStatus
    from core.sessions import SessionStore, ThreadGoalStore

    workspace = tmp_path / "ws"
    skill = workspace / ".deepcode" / "skills" / "review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\n"
        "name: review\n"
        "description: Review the result\n"
        "---\n"
        "Inspect concrete evidence before declaring completion.\n",
        encoding="utf-8",
    )
    _configure_fake_goal_provider(monkeypatch, tmp_path)

    rc, provider = _run_tui(
        monkeypatch,
        tmp_path,
        "/skill review\n/goal inspect and finish the work\n/goal wait\n/exit\n",
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(id="goal-read", name="get_goal", arguments={})
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="goal-complete",
                        name="update_goal",
                        arguments={
                            "status": "complete",
                            "reason": "The requested work is complete.",
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
            "goal work complete",
        ],
    )

    assert rc == 0
    assert provider.calls == 3
    output = capsys.readouterr().out
    assert "Goal complete" in output
    assert "The requested work is complete." in output
    # The card's title is the identity a reader gets (dsh's rule); the wire
    # name only reaches the transcript through that humanised label.
    assert "Get Goal" in output
    assert "Update Goal" in output

    store = SessionStore(tmp_path / "sessions")
    summary = store.list_sessions()[0]
    goal = ThreadGoalStore(store).read(summary.session_id)
    assert goal is not None
    assert goal.status is ThreadGoalStatus.COMPLETE
    assert goal.skill_ids
    stored = store.get_session(summary.session_id)
    assert stored is not None
    invocations = stored.messages[0].metadata["skillInvocations"]
    assert invocations[0]["name"] == "review"


def test_goal_command_renders_tools_from_an_automatic_continuation(
    monkeypatch,
    tmp_path,
    capsys,
):
    _configure_fake_goal_provider(monkeypatch, tmp_path)

    rc, provider = _run_tui(
        monkeypatch,
        tmp_path,
        "/goal finish across turns\n/goal wait\n/exit\n",
        [
            "The first Turn gathered evidence; more work remains.",
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="goal-complete-on-continuation",
                        name="update_goal",
                        arguments={
                            "status": "complete",
                            "reason": "The continuation finished the work.",
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
            "The Goal is complete.",
        ],
    )

    assert rc == 0
    assert provider.calls == 3
    output = capsys.readouterr().out
    assert "Update Goal" in output
    assert "The continuation finished the work." in output


def test_goal_edit_and_steer_remain_available_while_work_runs_in_background(
    monkeypatch,
    tmp_path,
    capsys,
):
    from core.domain import ThreadGoalStatus
    from core.sessions import SessionStore, ThreadGoalStore

    from types import SimpleNamespace

    provider_started = threading.Event()
    allow_reply = threading.Event()
    reply_timed_out = threading.Event()
    steer_input = "Keep the public API compatible."
    inputs = iter(
        (
            "/goal preserve the current behavior",
            steer_input,
            "/goal edit preserve the behavior and public API",
            "/goal pause",
            "/goal wait",
            "/exit",
        )
    )

    async def hold_first_reply() -> None:
        provider_started.set()
        if not await asyncio.to_thread(allow_reply.wait, 15):
            reply_timed_out.set()
            raise TimeoutError("TUI did not reach /goal wait after pausing the Goal")

    async def prompt_async(_message: Any, **_kwargs: Any) -> str:
        line = next(inputs)
        if line == steer_input:
            assert await asyncio.to_thread(provider_started.wait, 15), (
                "Goal did not reach the scripted provider"
            )
        elif line == "/goal wait":
            # The interactive REPL has processed /goal pause before prompting again.
            allow_reply.set()
        return line

    monkeypatch.setattr(
        "cli.tui.input.PromptSession",
        lambda **_kwargs: SimpleNamespace(
            prompt_async=prompt_async, app=SimpleNamespace(invalidate=lambda: None)
        ),
    )
    # ``patch_stdout`` builds a prompt_toolkit output, which wants a real
    # console (on Windows pytest gets ``NoConsoleScreenBufferError``); the
    # goal/steer routing under test does not depend on stdout patching.
    monkeypatch.setattr(
        "cli.tui.input.patch_stdout", lambda **_kwargs: contextlib.nullcontext()
    )
    _configure_fake_goal_provider(monkeypatch, tmp_path)
    try:
        rc, _provider = _run_tui(
            monkeypatch,
            tmp_path,
            _Terminal(),
            ["work remains"],
            before_first_reply=hold_first_reply,
        )
    finally:
        allow_reply.set()

    assert not reply_timed_out.is_set()
    assert rc == 0
    output = capsys.readouterr().out
    assert "Steered the active Turn" in output or "Queued — runs after" in output
    assert "Goal saved with the same identity" in output
    store = SessionStore(tmp_path / "sessions")
    goal = ThreadGoalStore(store).read(store.list_sessions()[0].session_id)
    assert goal is not None
    assert goal.status is ThreadGoalStatus.PAUSED
    assert goal.objective == "preserve the behavior and public API"

import sys as _sys
try:
    from . import test_tui_part2_part2 as _part_mod
except ImportError:
    import test_tui_part2_part2 as _part_mod
for _k, _v in list(globals().items()):
    if _k not in _part_mod.__dict__:
        _part_mod.__dict__[_k] = _v
