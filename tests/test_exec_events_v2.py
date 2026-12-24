"""The v2 exec event contract: thread/turn/item lifecycle + usage (P1-5)."""

from __future__ import annotations

from types import SimpleNamespace

from cli.exec_contract import ExecEventProjection
from core.events.protocol import (
    AgentMessage,
    AgentMessageDelta,
    AgentMessagePhase,
    ErrorEvent,
    ModelUsageRecorded,
    TaskComplete,
    ToolCompleted,
    ToolStarted,
)


def _event(msg):
    return SimpleNamespace(msg=msg)


def _types(payloads):
    return [payload["type"] for payload in payloads]


def test_start_has_thread_then_turn():
    projection = ExecEventProjection(thread_id="thr_x", turn_id="turn_x")
    payloads = projection.start()
    assert _types(payloads) == ["thread.started", "turn.started"]
    assert all(p["threadId"] == "thr_x" for p in payloads)
    assert all(p["turnId"] == "turn_x" for p in payloads)


def test_tool_started_and_completed_share_one_item_id():
    projection = ExecEventProjection(thread_id="t", turn_id="u")
    started = projection.project(_event(ToolStarted(call_id="c1", name="read")))
    completed = projection.project(
        _event(ToolCompleted(call_id="c1", name="read", is_error=False))
    )

    item_id = started[0]["item"]["id"]
    assert completed[0]["item"]["id"] == item_id
    assert completed[0]["item"]["status"] == "completed"


def test_denied_tool_is_reported_as_denied():
    projection = ExecEventProjection(thread_id="t", turn_id="u")
    projection.project(_event(ToolStarted(call_id="c1", name="bash")))
    payload = projection.project(
        _event(ToolCompleted(call_id="c1", name="bash", is_error=True, denied=True))
    )
    assert payload[0]["item"]["status"] == "denied"


def test_message_delta_then_final_completes_the_same_item():
    projection = ExecEventProjection(thread_id="t", turn_id="u")
    first = projection.project(
        _event(AgentMessageDelta(delta="hel", message_id="m1"))
    )
    final = projection.project(
        _event(AgentMessage(text="hello", message_id="m1"))
    )

    assert _types(first) == ["item.started", "item.updated"]
    item_id = first[0]["item"]["id"]
    assert final[0]["item"]["id"] == item_id
    assert final[0]["item"]["text"] == "hello"
    assert final[0]["item"]["phase"] == AgentMessagePhase.FINAL_ANSWER.value


def test_turn_completed_sums_usage_and_closes_open_items():
    projection = ExecEventProjection(thread_id="t", turn_id="u")
    projection.project(_event(ToolStarted(call_id="c1", name="read")))
    projection.project(
        _event(ModelUsageRecorded(response_ordinal=1, usage={"prompt_tokens": 10, "completion_tokens": 2}))
    )
    projection.project(
        _event(ModelUsageRecorded(response_ordinal=2, usage={"prompt_tokens": 5, "completion_tokens": 3}))
    )

    payloads = projection.project(
        _event(TaskComplete(final_text="done", stop_reason="completed"))
    )

    assert _types(payloads) == ["item.completed", "turn.completed"]
    assert payloads[0]["item"]["status"] == "cancelled"
    assert payloads[1]["usage"] == {"prompt_tokens": 15, "completion_tokens": 5}
    assert payloads[1]["finalText"] == "done"
    assert projection.finish() == []  # exactly one terminal event


def test_error_carries_will_retry_false():
    projection = ExecEventProjection(thread_id="t", turn_id="u")
    payload = projection.project(_event(ErrorEvent(message="boom")))
    assert payload[0]["type"] == "error"
    assert payload[0]["willRetry"] is False


def test_failure_closes_the_turn_once():
    projection = ExecEventProjection(thread_id="t", turn_id="u")
    payloads = projection.failure("crashed")
    assert _types(payloads) == ["turn.failed"]
    assert payloads[0]["error"]["message"] == "crashed"
    assert projection.failure("again") == []
