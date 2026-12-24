"""Offline tests for the interactive TUI (piped mode, scripted provider).

The TUI's InputReader falls back to plain stdin when not a TTY, so the whole
REPL is drivable by monkeypatched stdin — no pty needed. The provider is
scripted (no network); session persistence goes to a tmp store via
DEEPCODE_SESSIONS_DIR.
"""

from __future__ import annotations

try:
    from .test_tui_part2_part2_part2 import test_status_footer_shows_model_effort_access_context_and_hints, test_status_footer_drops_hints_before_state_on_a_narrow_terminal, test_shift_tab_cycle_never_escalates_to_full_access, test_cycle_access_commits_without_a_running_loop, test_commit_access_serializes_and_refreshes_the_prompt
except ImportError:
    from test_tui_part2_part2_part2 import test_status_footer_shows_model_effort_access_context_and_hints, test_status_footer_drops_hints_before_state_on_a_narrow_terminal, test_shift_tab_cycle_never_escalates_to_full_access, test_cycle_access_commits_without_a_running_loop, test_commit_access_serializes_and_refreshes_the_prompt  # type: ignore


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


def test_goal_edit_uses_stable_identity_without_a_revision_retry_loop():
    from types import SimpleNamespace

    from cli.tui.goal_controller import TuiGoalController
    from core.domain import ThreadGoal

    thread_id = "ses_goal_edit_retry"
    original = ThreadGoal(
        thread_id=thread_id,
        objective="original objective",
    )

    class GoalExtension:
        goal = original
        edit_calls: ClassVar[list[dict[str, Any]]] = []

        def read(self, requested_thread_id):
            assert requested_thread_id == thread_id
            return self.goal

        def edit(self, requested_thread_id, **kwargs):
            assert requested_thread_id == thread_id
            self.edit_calls.append(kwargs)
            self.goal = ThreadGoal(
                thread_id=thread_id,
                id=self.goal.id,
                objective=kwargs["objective"],
                status=self.goal.status,
                token_budget=kwargs["token_budget"],
                tokens_used=self.goal.tokens_used,
                time_used_seconds=self.goal.time_used_seconds,
                skill_ids=kwargs["skill_ids"],
                created_at=self.goal.created_at,
            )
            return self.goal

    extension = GoalExtension()
    owner = SimpleNamespace(
        thread_client=SimpleNamespace(
            goals=extension,
            session_id=thread_id,
        )
    )
    controller = TuiGoalController(owner)

    result = controller._edit("revised objective", resume=False)

    assert len(extension.edit_calls) == 1
    assert extension.edit_calls[0]["expected_goal_id"] == original.id
    assert extension.edit_calls[0]["continue_work"] is True
    assert extension.goal.id == original.id
    assert extension.goal.objective == "revised objective"
    assert "same identity" in result.message


def test_goal_continue_command_uses_the_shared_goal_extension():
    from types import SimpleNamespace

    from cli.tui.goal_controller import TuiGoalController
    from core.application.goal_extension import (
        GoalContinueDisposition,
        GoalContinueResult,
    )
    from core.domain import ThreadGoal

    thread_id = "ses_goal_continue"
    goal = ThreadGoal(thread_id=thread_id, objective="finish the task")

    class GoalExtension:
        def read(self, requested_thread_id):
            assert requested_thread_id == thread_id
            return goal

        def continue_goal(
            self,
            requested_thread_id,
            *,
            expected_goal_id,
            **_kwargs,
        ):
            assert requested_thread_id == thread_id
            assert expected_goal_id == goal.id
            return GoalContinueResult(
                goal=goal,
                disposition=GoalContinueDisposition.STARTED,
                turn_id="turn_000000000000000000000001",
            )

    controller = TuiGoalController(
        SimpleNamespace(
            thread_client=SimpleNamespace(
                goals=GoalExtension(),
                session_id=thread_id,
            )
        )
    )

    result = asyncio.run(controller.execute("continue"))

    assert "continuation started" in result.message
    assert result.refresh_session is True


def test_new_resets_history_and_model_switch_keeps_it(monkeypatch, tmp_path, capsys):
    rc, _provider = _run_tui(
        monkeypatch,
        tmp_path,
        "hello\n/new\n/model other-model\n/exit\n",
        ["hi there"],
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "started a new conversation" in out
    assert "model switched to other-model" in out


def test_effort_switch_preserves_history_and_session_selection(
    monkeypatch, tmp_path, capsys
):
    rc, provider = _run_tui(
        monkeypatch,
        tmp_path,
        "hello\n/effort high\ncontinue\n/exit\n",
        ["first reply", "second reply"],
    )

    assert rc == 0
    assert provider.calls == 2
    assert "effort switched to High" in capsys.readouterr().out

    from core.sessions.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    stored = store.get_session(store.list_sessions()[0].session_id)
    assert stored is not None
    assert stored.metadata["reasoning_effort"] == "high"
    assert [message.content for message in stored.messages] == [
        "hello",
        "first reply",
        "continue",
        "second reply",
    ]


def test_context_switch_preserves_history_and_session_selection(
    monkeypatch, tmp_path, capsys
):
    rc, provider = _run_tui(
        monkeypatch,
        tmp_path,
        "hello\n/context 64k\ncontinue\n/exit\n",
        ["first reply", "second reply"],
    )

    assert rc == 0
    assert provider.calls == 2
    assert "context cap switched to 64000 tokens" in capsys.readouterr().out

    from core.sessions.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    stored = store.get_session(store.list_sessions()[0].session_id)
    assert stored is not None
    assert stored.metadata["context_window"] == 64_000
    assert [message.content for message in stored.messages] == [
        "hello",
        "first reply",
        "continue",
        "second reply",
    ]


def test_clear_keeps_the_same_persistent_session(monkeypatch, tmp_path, capsys):
    rc, _ = _run_tui(
        monkeypatch,
        tmp_path,
        "before clear\n/clear\nafter clear\n/exit\n",
        ["first reply", "second reply"],
    )
    assert rc == 0

    from core.sessions.store import SessionStore

    sessions = SessionStore(tmp_path / "sessions").list_sessions()
    assert len(sessions) == 1
    assert sessions[0].message_count == 4


def test_session_persisted_and_resumable(monkeypatch, tmp_path, capsys):
    # Conversation 1: one turn, then read the store to find the session id.
    rc, _ = _run_tui(
        monkeypatch, tmp_path, "remember the number 42\n/exit\n", ["noted: 42"]
    )
    assert rc == 0
    from core.sessions.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    sessions = store.list_sessions()
    assert len(sessions) == 1
    sid = sessions[0].session_id
    assert sessions[0].message_count == 2  # user + assistant
    # The session was titled from the first message.
    assert "remember the number" in sessions[0].title

    # Conversation 2: /resume restores the transcript into the live agent.
    rc2, _provider2 = _run_tui(
        monkeypatch,
        tmp_path,
        f"/resume {sid}\nwhat number?\n/exit\n",
        ["you said 42"],
    )
    assert rc2 == 0
    out = capsys.readouterr().out
    assert f"resumed {sid}" in out


def test_startup_resume_shows_history_without_running_another_turn(
    monkeypatch, tmp_path, capsys
):
    from core.sessions.store import SessionStore

    rc, provider = _run_tui(
        monkeypatch,
        tmp_path,
        "Remember this greeting task\n/exit\n",
        ["Greeting tests passed"],
    )
    assert rc == 0
    store = SessionStore(tmp_path / "sessions")
    session = store.list_sessions()[0]
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO("/exit\n"))

    assert (
        tui_app.main(
            ["--workspace", str(tmp_path / "ws"), "--resume", session.session_id]
        )
        == 0
    )

    output = capsys.readouterr().out
    assert "Remember this greeting task" in output
    assert "Greeting tests passed" in output
    assert provider.calls == 1
    assert len(store.list_sessions()) == 1
    assert store.list_sessions()[0].message_count == session.message_count


def test_resume_replay_shows_only_what_people_said(monkeypatch, tmp_path, capsys):
    from core.sessions.store import SessionStore

    rc, _ = _run_tui(monkeypatch, tmp_path, "Fix the parser\n/exit\n", ["Fixed it."])
    assert rc == 0
    store = SessionStore(tmp_path / "sessions")
    session_id = store.list_sessions()[0].session_id
    store.append_message(
        session_id,
        "user",
        "Continue working toward the active Thread Goal.\nGoal: ship it",
        metadata={"source": "goal_continuation", "client": "internal"},
    )
    store.append_message(
        session_id,
        "user",
        "The persistent Goal for this Thread was updated.",
        metadata={"source": "goal_update", "delivery": "between_turns"},
    )
    store.append_message(session_id, "assistant", "Shipped.")
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO("/exit\n"))

    assert (
        tui_app.main(["--workspace", str(tmp_path / "ws"), "--resume", session_id]) == 0
    )

    output = capsys.readouterr().out
    assert "› Fix the parser" in output
    assert f"{theme.GOAL_PROMPT_MARK} Goal continued automatically" in output
    assert "Continue working toward" not in output
    assert "was updated" not in output
    assert "Shipped." in output


def test_resume_without_arg_lists_sessions(monkeypatch, tmp_path, capsys):
    _run_tui(monkeypatch, tmp_path, "task one\n/exit\n", ["done"])
    capsys.readouterr()
    rc, _ = _run_tui(monkeypatch, tmp_path, "/resume\n/exit\n", ["unused"])
    assert rc == 0
    assert "recent Sessions" in capsys.readouterr().out


def test_session_metadata_stamped(monkeypatch, tmp_path, capsys):
    _run_tui(monkeypatch, tmp_path, "hello\n/exit\n", ["hi"], workspace="A")
    from core.sessions.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    stored = store.get_session(store.list_sessions()[0].session_id)
    assert stored.metadata.get("kind") == "tui"
    assert stored.metadata.get("workspace") == str(tmp_path / "A")


def test_resume_scoped_to_directory(monkeypatch, tmp_path, capsys):
    # A conversation born in directory A...
    _run_tui(monkeypatch, tmp_path, "task in A\n/exit\n", ["done A"], workspace="A")
    capsys.readouterr()
    # ...is invisible from directory B's default picker, visible via `all`
    # with its origin annotated.
    rc, _ = _run_tui(
        monkeypatch,
        tmp_path,
        "/resume\n/resume all\n/exit\n",
        ["unused"],
        workspace="B",
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "no Sessions for this directory" in out
    assert "task in A" in out  # shown in the `all` view
    # Origin directory annotated, exactly as the picker names it: a path under
    # the home directory is `~`-folded (pytest's tmp dir lives under $HOME on
    # Windows, and does not on POSIX, so compare against the folded form).
    assert short_path(str(tmp_path / "A")) in out


def test_cross_directory_resume_hints_origin(monkeypatch, tmp_path, capsys):
    _run_tui(monkeypatch, tmp_path, "remember A\n/exit\n", ["ok"], workspace="A")
    capsys.readouterr()
    from core.sessions.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    sid = store.list_sessions()[0].session_id
    rc, _ = _run_tui(
        monkeypatch, tmp_path, f"/resume {sid}\n/exit\n", ["unused"], workspace="B"
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert f"resumed {sid}" in out
    assert "started in" in out and str(tmp_path / "A") in out


def test_same_directory_resume_has_no_hint(monkeypatch, tmp_path, capsys):
    _run_tui(monkeypatch, tmp_path, "stay here\n/exit\n", ["ok"], workspace="A")
    capsys.readouterr()
    from core.sessions.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    sid = store.list_sessions()[0].session_id
    _run_tui(
        monkeypatch, tmp_path, f"/resume {sid}\n/exit\n", ["unused"], workspace="A"
    )
    out = capsys.readouterr().out
    assert f"resumed {sid}" in out
    assert "started in" not in out


def test_expand_file_refs(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "notes.txt").write_text("the secret is blue\n")
    expanded = expand_file_refs("summarize @notes.txt please", str(ws))
    assert "the secret is blue" in expanded
    assert "attached file: notes.txt" in expanded
    # Non-file tokens stay untouched, no attachment added.
    assert expand_file_refs("email @bob about it", str(ws)) == "email @bob about it"


def test_file_refs_fenced_to_workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (tmp_path / "outside.txt").write_text("secret")
    out = expand_file_refs("read @../outside.txt", str(ws))
    assert "secret" not in out  # escape attempt is not attached


def test_interactive_ctrl_c_becomes_a_turn_interrupt_request(monkeypatch) -> None:
    """Ctrl-C at the prompt interrupts the turn; it must not end the session.

    ``patch_stdout`` is stubbed out: it builds a prompt_toolkit output, which
    wants a real console (on Windows pytest gets
    ``NoConsoleScreenBufferError: Found xterm-256color``), and the stdout
    patching has nothing to do with the interrupt mapping under test.
    """

    monkeypatch.setattr(
        "cli.tui.input.patch_stdout", lambda **_kwargs: contextlib.nullcontext()
    )

    class InterruptingPrompt:
        async def prompt_async(self, _prompt: str) -> str:
            raise KeyboardInterrupt

    reader = InputReader.__new__(InputReader)
    reader.interactive = True
    reader._prompt_session = InterruptingPrompt()

    with pytest.raises(InputInterrupted):
        _run_async(reader.read())


def test_rename_command_updates_the_stored_session_title(monkeypatch, tmp_path, capsys):
    rc, _provider = _run_tui(
        monkeypatch,
        tmp_path,
        "hello\n/rename Renamed conversation\n/exit\n",
        ["hi"],
    )
    assert rc == 0
    assert "Session renamed to Renamed conversation" in capsys.readouterr().out

    from core.sessions.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    assert store.list_sessions()[0].title == "Renamed conversation"


def test_delete_command_removes_a_stored_session_but_needs_an_id(
    monkeypatch, tmp_path, capsys
):
    rc, _provider = _run_tui(
        monkeypatch,
        tmp_path,
        "first conversation\n/exit\n",
        ["reply"],
    )
    assert rc == 0

    from core.sessions.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    victim = store.list_sessions()[0].session_id

    rc, _provider = _run_tui(
        monkeypatch,
        tmp_path,
        f"/delete\n/delete {victim}\n/exit\n",
        [],
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "usage: /delete" in out
    assert f"deleted Session {victim}" in out

    store = SessionStore(tmp_path / "sessions")
    assert victim not in [s.session_id for s in store.list_sessions()]


def test_retry_command_reruns_the_last_turn_as_a_new_turn(
    monkeypatch, tmp_path, capsys
):
    rc, provider = _run_tui(
        monkeypatch,
        tmp_path,
        "solve the task\n/retry\n/exit\n",
        ["first answer", "second answer"],
    )
    assert rc == 0
    assert provider.calls == 2
    out = capsys.readouterr().out
    assert "retrying: solve the task" in out

    from core.sessions.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    stored = store.get_session(store.list_sessions()[0].session_id)
    assert stored is not None
    assert [message.content for message in stored.messages] == [
        "solve the task",
        "first answer",
        "solve the task",
        "second answer",
    ]


def test_command_argument_completion_comes_from_the_registry(tmp_path):
    from prompt_toolkit.document import Document

    from cli.tui.input import TuiCompleter

    completer = TuiCompleter(str(tmp_path))
    completer.set_argument_provider(
        lambda name, prefix: ["86db0319"] if name == "resume" else []
    )

    def texts(line: str) -> list[str]:
        return [
            completion.text
            for completion in completer.get_completions(Document(line), None)
        ]

    assert texts("/resume 86") == ["86db0319"]
    assert texts("/resume 86db0319 extra") == []  # only the first argument
    assert texts("/rename my title") == []  # no provider, no path noise


def test_picker_filters_by_title_and_wraps_navigation():
    from cli.tui.picker import Picker, PickerItem, PickerScope

    picker = Picker(
        [
            PickerScope(
                "scope",
                [
                    PickerItem(1, "Alpha task", "aa11"),
                    PickerItem(2, "Beta task", "bb22"),
                    PickerItem(3, "Gamma", "cc33", disabled_reason="current Session"),
                ],
            )
        ],
        title="Pick",
    )
    picker._buffer.text = "beta"
    assert [item.title for item in picker._filtered()] == ["Beta task"]
    picker._buffer.text = "bb2"  # detail (id) matches too
    assert [item.title for item in picker._filtered()] == ["Beta task"]
    picker._buffer.text = ""
    picker._move(-1)
    assert picker._selected == 2  # wraps to the end
    picker._move(1)
    assert picker._selected == 0


def test_picker_shift_tab_cycles_the_highlighted_variant():
    from cli.tui.picker import Picker, PickerItem, PickerScope, PickerVariant

    ladder = tuple(PickerVariant(value=v, label=v) for v in ("auto", "high", "xhigh"))
    item = PickerItem(1, "route", variants=ladder, initial_variant=1)
    plain = PickerItem(2, "no ladder")
    picker = Picker([PickerScope("scope", [item, plain])], title="Pick")
    assert picker._variant_of(item).value == "high"
    picker._cycle_variant(item)
    assert picker._variant_of(item).value == "xhigh"
    picker._cycle_variant(item)
    assert picker._variant_of(item).value == "auto"  # wraps
    assert picker._variant_of(plain) is None
    picker._cycle_variant(plain)  # no-op, no crash
    assert picker._variant_of(plain) is None


def test_compact_picker_renders_one_line_per_row_with_a_marker():
    from prompt_toolkit.utils import get_cwidth

    from cli.tui.picker import Picker, PickerItem, PickerScope

    items = [
        PickerItem(("c", "a"), "conn/alpha", "current · 131K ctx", selected=True),
        PickerItem(("c", "b"), "conn/beta", "200K ctx"),
        PickerItem(("c", "long"), "模" * 30, "long title"),
    ]
    picker = Picker([PickerScope("models", items)], title="Select model", compact=True)
    flat = "".join(text for _style, text in picker._row_fragments())

    assert flat.count("\n") == 2  # one line per row, no indented detail line
    assert "❯ ●" in flat and "○" in flat
    assert "conn/alpha" in flat and "current · 131K ctx" in flat
    assert "…" in flat  # a 60-cell title is cut to the 40-cell column
    assert picker._rows_height() == 3
    # The title column is padded with prompt_toolkit's width table.
    first_line = flat.split("\n", 1)[0]
    assert get_cwidth(first_line) >= get_cwidth("conn/alpha")


def test_compact_picker_shows_six_rows_and_pages_the_rest():
    from cli.tui.picker import Picker, PickerItem, PickerScope

    items = [PickerItem(i, f"row {i}", f"detail {i}") for i in range(8)]
    picker = Picker([PickerScope("s", items)], title="Pick", compact=True)
    assert picker._rows_height() == 7  # six rows plus the pager

    for _ in range(7):
        picker._move(1)
    assert picker._selected == 7
    assert picker._window_start == 2
    flat = "".join(text for _style, text in picker._row_fragments())
    assert "2 above" in flat and "0 below" in flat

    # The non-compact picker (used by /resume) keeps its second detail line.
    normal = Picker([PickerScope("s", items)], title="Pick")
    normal_flat = "".join(text for _style, text in normal._row_fragments())
    assert "\n     detail 0" in normal_flat


def test_compact_picker_keeps_the_filter_and_the_variant():
    from cli.tui.picker import Picker, PickerItem, PickerScope, PickerVariant

    ladder = (PickerVariant("auto", "auto"), PickerVariant("high", "high"))
    items = [
        PickerItem(1, "alpha", "131K ctx", variants=ladder, initial_variant=1),
        PickerItem(2, "beta", ""),
    ]
    picker = Picker(
        [PickerScope("s", items)],
        title="Pick",
        compact=True,
        variant_hint="effort",
    )
    picker._buffer.text = "alpha"
    flat = "".join(text for _style, text in picker._row_fragments())
    assert "alpha" in flat and "effort high" in flat
    assert "beta" not in flat


def test_model_picker_offers_the_full_directory_and_switches(monkeypatch):
    from types import SimpleNamespace

    import cli.tui.commands as commands_mod
    from core.providers.reasoning import ModelReasoningCapabilities

    seen: dict[str, Any] = {}

    class FakePicker:
        def __init__(
            self, scopes, *, title, initial_scope=0, variant_hint="variant", **kwargs
        ):
            seen.setdefault("pickers", []).append(
                {
                    "scopes": scopes,
                    "title": title,
                    "variant_hint": variant_hint,
                    "compact": kwargs.get("compact"),
                }
            )

        async def run(self):
            from cli.tui.picker import PickerChoice

            # First the model dropdown, then the reasoning dropdown.
            if len(seen["pickers"]) == 1:
                return PickerChoice(value=("openrouter", "model-b"), variant="high")
            return PickerChoice(value="xhigh", variant=None)

    monkeypatch.setattr(commands_mod, "Picker", FakePicker)

    async def switch_model(model, *, connection_id=None, reasoning_effort=None):
        seen["switch"] = (connection_id, model, reasoning_effort)

    directory = [
        (
            "openrouter",
            [
                {
                    "id": "model-a",
                    "name": "Model A",
                    "contextWindow": 131072,
                    "reasoning": {"supportedEfforts": ["high", "xhigh"]},
                },
                {"id": "model-b", "name": "model-b", "reasoning": None},
            ],
        ),
        ("poe", [{"id": "gpt-x", "name": "GPT X", "reasoning": None}]),
    ]

    async def refresh_execution_state():
        return None

    app = SimpleNamespace(
        reader=SimpleNamespace(interactive=True),
        console=SimpleNamespace(print=lambda *a, **k: None),
        refresh_execution_state=refresh_execution_state,
        connection_model_catalog=lambda: directory,
        thread_client=SimpleNamespace(
            execution_profile=SimpleNamespace(
                connection_id="openrouter", model_id="model-a"
            ),
            has_active_turn=lambda: False,
        ),
        switch_model=switch_model,
        model="model-b",
        requested_reasoning_effort="high",
        reasoning_capabilities=lambda model_id, connection_id=None: (
            ModelReasoningCapabilities(
                supported_efforts=("high", "xhigh"), default_enabled=True
            )
        ),
        reasoning_options=lambda model_id, connection_id=None: ("high", "xhigh"),
        model_catalog_note=lambda: None,
    )
    status = asyncio.run(commands_mod._cmd_model(app, ""))
    # The second dropdown supplies the effort; the row's Shift+Tab only
    # pre-answers it (the fake's "high" is preselected, "xhigh" confirmed).
    assert seen["switch"] == ("openrouter", "model-b", "xhigh")
    assert "model switched to model-b" in status

    pickers = seen["pickers"]
    assert len(pickers) == 2
    items = list(pickers[0]["scopes"][0].items)
    # The dropdown mode, with the committed route carrying the ● marker.
    assert pickers[0]["compact"] is True
    assert items[0].selected is True
    assert all(not item.selected for item in items[1:])
    # The current route is pinned first with its published ladder.
    assert items[0].value == ("openrouter", "model-a")
    assert "current" in items[0].detail and "131K ctx" in items[0].detail
    assert [variant.value for variant in items[0].variants] == [
        "auto",
        "high",
        "xhigh",
    ]
    assert items[0].initial_variant == 1  # the session's requested effort
    # Every connection's directory is offered; no invented ladders.
    assert [item.value for item in items[1:]] == [
        ("openrouter", "model-b"),
        ("poe", "gpt-x"),
    ]
    assert items[1].variants == ()

    # The reasoning step: the chosen model's ladder, preselected from the row.
    assert pickers[1]["title"] == "Select reasoning effort"
    assert pickers[1]["compact"] is True
    effort_items = list(pickers[1]["scopes"][0].items)
    # The current level is pinned first so the cursor starts on it; Off is
    # always offered for a non-mandatory reasoning mode.
    assert [item.value for item in effort_items] == ["high", "auto", "xhigh", "none"]
    assert [item.selected for item in effort_items] == [True, False, False, False]


def test_model_picker_cancel_at_the_reasoning_step_keeps_the_model(monkeypatch):
    from types import SimpleNamespace

    import cli.tui.commands as commands_mod
    from core.providers.reasoning import ModelReasoningCapabilities

    seen: dict[str, Any] = {}
    calls: list[int] = []

    class FakePicker:
        def __init__(
            self, scopes, *, title, initial_scope=0, variant_hint="variant", **kwargs
        ):
            calls.append(1)

        async def run(self):
            from cli.tui.picker import PickerChoice

            if len(calls) == 1:
                return PickerChoice(value=("openrouter", "model-b"))
            return None  # Esc at the reasoning step

    monkeypatch.setattr(commands_mod, "Picker", FakePicker)

    async def switch_model(model, *, connection_id=None, reasoning_effort=None):
        seen["switch"] = (connection_id, model, reasoning_effort)

    async def refresh_execution_state():
        return None

    app = SimpleNamespace(
        reader=SimpleNamespace(interactive=True),
        console=SimpleNamespace(print=lambda *a, **k: None),
        refresh_execution_state=refresh_execution_state,
        connection_model_catalog=lambda: [
            ("openrouter", [{"id": "model-b", "name": "model-b", "reasoning": None}])
        ],
        thread_client=SimpleNamespace(
            execution_profile=SimpleNamespace(
                connection_id="openrouter", model_id="model-a"
            ),
            has_active_turn=lambda: False,
        ),
        switch_model=switch_model,
        model="model-a",
        requested_reasoning_effort="high",
        reasoning_capabilities=lambda model_id, connection_id=None: (
            ModelReasoningCapabilities(
                supported_efforts=("high", "xhigh"), default_enabled=True
            )
        ),
        reasoning_options=lambda model_id, connection_id=None: ("high", "xhigh"),
        model_catalog_note=lambda: None,
    )

    assert asyncio.run(commands_mod._cmd_model(app, "")) is None
    assert "switch" not in seen  # cancelling the effort never switches


def test_model_picker_skips_the_reasoning_step_without_a_ladder(monkeypatch):
    from types import SimpleNamespace

    import cli.tui.commands as commands_mod

    calls: list[int] = []
    seen: dict[str, Any] = {}

    class FakePicker:
        def __init__(
            self, scopes, *, title, initial_scope=0, variant_hint="variant", **kwargs
        ):
            calls.append(1)

        async def run(self):
            from cli.tui.picker import PickerChoice

            return PickerChoice(value=("poe", "gpt-x"))

    monkeypatch.setattr(commands_mod, "Picker", FakePicker)

    async def switch_model(model, *, connection_id=None, reasoning_effort=None):
        seen["switch"] = (connection_id, model, reasoning_effort)

    async def refresh_execution_state():
        return None

    app = SimpleNamespace(
        reader=SimpleNamespace(interactive=True),
        console=SimpleNamespace(print=lambda *a, **k: None),
        refresh_execution_state=refresh_execution_state,
        connection_model_catalog=lambda: [
            ("poe", [{"id": "gpt-x", "name": "GPT X", "reasoning": None}])
        ],
        thread_client=SimpleNamespace(
            execution_profile=SimpleNamespace(connection_id="poe", model_id="gpt-x"),
            has_active_turn=lambda: False,
        ),
        switch_model=switch_model,
        model="gpt-x",
        requested_reasoning_effort="high",
        reasoning_capabilities=lambda model_id, connection_id=None: None,
        reasoning_options=lambda model_id, connection_id=None: (),
        model_catalog_note=lambda: None,
    )

    assert asyncio.run(commands_mod._cmd_model(app, "")) is not None
    assert calls == [1]  # only the model dropdown opened
    assert seen["switch"] == ("poe", "gpt-x", "auto")


def test_model_picker_offers_auto_off_when_levels_are_unpublished(monkeypatch):
    from types import SimpleNamespace

    import cli.tui.commands as commands_mod
    from core.providers.reasoning import ModelReasoningCapabilities

    pickers: list[int] = []
    seen: dict[str, Any] = {}

    class FakePicker:
        def __init__(
            self, scopes, *, title, initial_scope=0, variant_hint="variant", **kwargs
        ):
            pickers.append(1)
            seen.setdefault("titles", []).append(title)
            seen.setdefault("scopes", []).append(scopes)

        async def run(self):
            from cli.tui.picker import PickerChoice

            if len(pickers) == 1:
                return PickerChoice(value=("deepseek", "deepseek-v4-flash"))
            return PickerChoice(value="none")

    monkeypatch.setattr(commands_mod, "Picker", FakePicker)

    async def switch_model(model, *, connection_id=None, reasoning_effort=None):
        seen["switch"] = (connection_id, model, reasoning_effort)

    async def refresh_execution_state():
        return None

    app = SimpleNamespace(
        reader=SimpleNamespace(interactive=True),
        console=SimpleNamespace(print=lambda *a, **k: None),
        refresh_execution_state=refresh_execution_state,
        connection_model_catalog=lambda: [
            (
                "deepseek",
                [
                    {
                        "id": "deepseek-v4-flash",
                        "name": "deepseek-v4-flash",
                        "reasoning": None,
                    }
                ],
            )
        ],
        thread_client=SimpleNamespace(
            execution_profile=SimpleNamespace(
                connection_id="deepseek", model_id="deepseek-v4-flash"
            ),
            has_active_turn=lambda: False,
        ),
        switch_model=switch_model,
        model="deepseek-v4-flash",
        requested_reasoning_effort="auto",
        # Reasoning exists as a toggle, but the vendor publishes no levels.
        reasoning_capabilities=lambda model_id, connection_id=None: (
            ModelReasoningCapabilities(default_enabled=True)
        ),
        model_catalog_note=lambda: None,
    )

    assert asyncio.run(commands_mod._cmd_model(app, "")) is not None
    assert seen["titles"] == ["Select model", "Select reasoning effort"]
    effort_items = list(seen["scopes"][1][0].items)
    assert [item.value for item in effort_items] == ["auto", "none"]
    assert seen["switch"] == ("deepseek", "deepseek-v4-flash", "none")


def test_resume_picker_marks_current_session_and_resumes_choice(monkeypatch):
    from types import SimpleNamespace

    import cli.tui.commands as commands_mod

    seen: dict[str, Any] = {}

    class FakePicker:
        def __init__(self, scopes, *, title, initial_scope=0):
            seen["scopes"] = scopes
            seen["initial_scope"] = initial_scope

        async def run(self):
            from cli.tui.picker import PickerChoice

            return PickerChoice(value="bb22cc33")

    monkeypatch.setattr(commands_mod, "Picker", FakePicker)

    def listing(session_id, title, current=False):
        from datetime import UTC, datetime

        return SimpleNamespace(
            session_id=session_id,
            title=title,
            message_count=2,
            updated_at=datetime.now(UTC),
            workspace="/ws",
            is_current=current,
        )

    rows = [
        listing("aa11bb22", "Current one", current=True),
        listing("bb22cc33", "Older one"),
    ]
    app = SimpleNamespace(
        reader=SimpleNamespace(interactive=True),
        workspace="/ws",
        thread_client=SimpleNamespace(
            list_recent=lambda *, limit, include_all: rows,
            session_id="aa11bb22",
        ),
        resume_conversation=lambda sid: seen.setdefault("resumed", sid) and 2 or 2,
        render_resume_tail=lambda: None,
        bridge=SimpleNamespace(stored_workspace=lambda: "/ws"),
    )
    status = asyncio.run(commands_mod._cmd_resume(app, ""))
    assert seen["resumed"] == "bb22cc33"
    assert "resumed bb22cc33" in status
    local_items = list(seen["scopes"][0].items)
    assert local_items[0].disabled_reason == "current Session"
    assert local_items[1].disabled_reason is None


def test_agent_preset_overview_shows_the_deny_list(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    presets = tmp_path / ".agents" / "presets"
    presets.mkdir(parents=True)
    (presets / "deny-only.md").write_text(
        "---\ndescription: deny only\ndisallowed-tools: write, edit\n---\nbody",
        encoding="utf-8",
    )
    (presets / "allow-and-deny.md").write_text(
        "---\n"
        "description: allow and deny\n"
        "tools: read, bash\n"
        "disallowed-tools: write\n"
        "---\nbody",
        encoding="utf-8",
    )
    stub = SimpleNamespace(
        thread_client=SimpleNamespace(
            workspace=str(tmp_path),
            current_agent_preset_id=lambda: None,
        )
    )
    # Unbound call: the method only touches thread_client, no TuiApp state.
    overview = tui_app.TuiApp.agent_preset_overview(stub)
    # A deny-only preset must not claim "all tools" (the reviewer's point).
    assert "all tools except write, edit" in overview
    assert "read, bash except write" in overview


def test_efforts_read_as_the_desktop_names_them():
    from cli.tui.text import effort_label

    assert [
        effort_label(value)
        for value in (None, "auto", "none", "off", "low", "high", "xhigh", "max")
    ] == ["Auto", "Auto", "Off", "Off", "Low", "High", "Extra high", "Max"]


def test_tui_text_names_keys_one_way():
    """Ctrl+O, Esc, Enter, Shift+Tab — as the guide and the status line write them."""
    import ast

    # Any spelling of a modifier key or Esc; only the guide's forms pass.
    key = re.compile(
        r"(?i)\b(?:ctrl|shift|alt)[-+]\w+|\besc(?:ape)?\b"
        r"|\b(?:enter|tab) (?:select|scope|cancel)\b"
    )
    allowed = re.compile(
        r"Ctrl\+[A-Z]|Shift\+Tab|Alt\+[A-Z]|Esc|(?:Enter|Tab) (?:select|scope|cancel)"
    )
    sources = [
        *Path(ROOT, "cli", "tui").glob("*.py"),
        Path(ROOT, "cli", "exec_cli.py"),
        Path(ROOT, "cli", "automation_foreground.py"),
    ]
    offenders = []
    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            )
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
        }
        # Key binding names (bindings.add("escape")) are code, not text.
        bindings = {
            id(argument)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add"
            and "bindings" in ast.unparse(node.func.value)
            for argument in node.args
        }
        offenders += [
            f"{path.name}:{node.lineno}: {match.group()!r} in {node.value!r}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings | bindings
            for match in key.finditer(node.value)
            if not allowed.fullmatch(match.group())
        ]
    assert offenders == []


def test_a_picker_row_is_found_by_the_value_you_would_type():
    """The effort picker shows "Extra high"; Tab completion offers ``xhigh``."""
    from cli.tui.picker import PickerItem

    row = PickerItem(value="xhigh", title="Extra high", keywords="xhigh")
    assert row.matches("xhigh") and row.matches("extra")
    assert not row.matches("medium")
    # A value that is not shown, such as a Skill's id, does not match.
    skill = PickerItem(value="sk_0a1b2c3d4e5f", title="Review")
    assert not skill.matches("sk_") and not skill.matches("a")


def test_last_input_tokens_keeps_the_latest_request_across_turns():
    renderer = EventRenderer(Console(file=io.StringIO(), color_system=None, width=120))
    renderer.on_event(Event("1", ModelUsageRecorded(1, {"prompt_tokens": 12400})))
    assert renderer.last_input_tokens == 12400

    # A new Turn must not clear the gauge: the context is still there.
    renderer.on_event(Event("2", TurnStarted()))
    assert renderer.last_input_tokens == 12400

    renderer.on_event(Event("3", ModelUsageRecorded(2, {"input_tokens": 20000})))
    assert renderer.last_input_tokens == 20000

import sys as _sys
try:
    from . import test_tui_part2_part2_part2 as _part_mod
except ImportError:
    import test_tui_part2_part2_part2 as _part_mod
for _k, _v in list(globals().items()):
    if _k not in _part_mod.__dict__:
        _part_mod.__dict__[_k] = _v
