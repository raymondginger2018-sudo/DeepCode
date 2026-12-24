"""``deepcode exec`` keeps progress on stderr and the answer on stdout (P0-2)."""

from __future__ import annotations

import io
from types import SimpleNamespace

from cli.exec_cli import _emit_human, _final_message_text, _write_last_message
from cli.transcript import TranscriptMode
from core.events.protocol import AgentMessage, AgentMessagePhase, TaskComplete, ToolStarted


def _event(msg):
    return SimpleNamespace(msg=msg)


def test_final_answer_goes_to_stdout_only():
    out, err = io.StringIO(), io.StringIO()
    text = _emit_human(
        _event(AgentMessage(text="the answer")),
        TranscriptMode.NORMAL,
        out=out,
        err=err,
    )
    assert text == "the answer"
    assert out.getvalue() == "the answer\n"
    assert err.getvalue() == ""


def test_commentary_and_progress_go_to_stderr():
    out, err = io.StringIO(), io.StringIO()
    commentary = AgentMessage(text="looking around", phase=AgentMessagePhase.COMMENTARY)
    assert _emit_human(_event(commentary), TranscriptMode.NORMAL, out=out, err=err) is None
    _emit_human(
        _event(ToolStarted(call_id="c1", name="read")),
        TranscriptMode.NORMAL,
        out=out,
        err=err,
    )
    _emit_human(
        _event(TaskComplete(final_text=None, stop_reason="end_turn")),
        TranscriptMode.NORMAL,
        out=out,
        err=err,
    )

    assert out.getvalue() == ""
    assert "looking around" in err.getvalue()
    assert "→ read" in err.getvalue()
    assert "done" in err.getvalue()


def test_summary_mode_still_keeps_the_answer_on_stdout():
    out, err = io.StringIO(), io.StringIO()
    _emit_human(
        _event(AgentMessage(text="answer")),
        TranscriptMode.SUMMARY,
        out=out,
        err=err,
    )
    assert out.getvalue() == "answer\n"


def test_final_message_helper_ignores_commentary():
    assert _final_message_text(_event(AgentMessage(text="x"))) == "x"
    assert (
        _final_message_text(
            _event(AgentMessage(text="x", phase=AgentMessagePhase.COMMENTARY))
        )
        is None
    )
    assert _final_message_text(_event(ToolStarted(call_id="c1", name="read"))) is None


def test_last_message_file_is_written_with_one_trailing_newline(tmp_path):
    target = tmp_path / "nested" / "answer.txt"
    _write_last_message(str(target), "answer")
    assert target.read_text(encoding="utf-8") == "answer\n"

    _write_last_message(str(target), "answer\n")
    assert target.read_text(encoding="utf-8") == "answer\n"
