"""Tests for the §8 landing: IPC, deferred cleanup, typed handover, protocol hygiene."""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.extension_api import (
    DEEPCODE_PROTOCOL_VERSION,
    EOS_MARKER,
    HEADER_PREFIX,
    NO_REBOOT_MARKER,
    STATELESS_CAPABILITY,
    STATELESS_MCP_VERSION,
    Accepted,
    Active,
    AsyncTelemetrySink,
    ClaimRecoveryExhausted,
    ClaimRecoveryPolicy,
    CleanupAction,
    CleanupEntry,
    CleanupError,
    CleanupExecutor,
    CleanupScript,
    Closed,
    ControlChannelError,
    ControlClient,
    ControlEndpoint,
    ControlMessage,
    ControlServer,
    DeferredCleanupQueue,
    Draining,
    HandoverController,
    HandoverOutcome,
    HandoverReason,
    HandoverStage,
    HandoverTransitionError,
    LegacyConnected,
    LegacyMessageAdapter,
    LifecycleEvent,
    Methods,
    ProtocolError,
    ProtocolHeaders,
    Reclaiming,
    RetryPolicy,
    SingleInstanceGuard,
    bearer_token,
    extract_method,
    extract_session_id,
    is_reserved_header,
    is_signal_method,
    is_streaming_method,
    negotiate_protocol,
    sanitize_for_message,
    sanitize_header_value,
    validate_headers,
    validate_session_id,
)


# ---------------------------------------------------------------------------
# Single-instance control channel
# ---------------------------------------------------------------------------


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_control_server_client_roundtrip_and_errors():
    def handler(message: ControlMessage):
        if message.kind == "boom":
            raise ControlChannelError("remote_boom", detail="handled failure")
        return {"echo": message.kind, "value": message.payload.get("value")}

    server = ControlServer(handler)
    endpoint = server.start()
    try:
        assert endpoint.host == "127.0.0.1" and endpoint.port > 0
        client = ControlClient(endpoint)
        reply = client.send_once(ControlMessage(kind="ping", payload={"value": 7}))
        assert reply is not None
        assert reply.kind == "reply"
        assert reply.payload == {"echo": "ping", "value": 7}
        with pytest.raises(ControlChannelError) as exc:
            client.send_once(ControlMessage(kind="boom"))
        assert exc.value.code == "remote_boom"
        with pytest.raises(ControlChannelError) as exc:
            client.send_once(ControlMessage(kind="x" * 70000))
        assert exc.value.code == "message_too_large"
    finally:
        server.stop()


def test_control_channel_loopback_only_and_bounded_retry():
    with pytest.raises(ControlChannelError) as exc:
        ControlEndpoint(host="10.0.0.1", port=1234)
    assert exc.value.code == "non_loopback_host"
    with pytest.raises(ControlChannelError) as exc:
        ControlEndpoint(port=70000)
    assert exc.value.code == "invalid_port"
    with pytest.raises(ValueError):
        RetryPolicy(max_attempts=0)

    client = ControlClient(ControlEndpoint(port=_closed_port()), timeout_s=0.2)
    policy = RetryPolicy(first_wait_s=0.0, max_attempts=3, interval_s=0.01, max_elapsed_s=5.0)
    attempts: list[float] = []
    with pytest.raises(ControlChannelError) as exc:
        client.wait_and_send(
            ControlMessage(kind="ping"), policy=policy,
            sleep=lambda seconds: attempts.append(seconds),
        )
    err = exc.value
    assert err.code == "wait_timeout" and err.attempts == 3
    assert err.address.startswith("127.0.0.1:")
    assert len(attempts) == 2  # slept between the 3 tries, never after the last
    assert err.to_dict()["hint"]


def test_single_instance_guard(tmp_path):
    guard1 = SingleInstanceGuard(tmp_path, name="deepcode-test")
    guard2 = SingleInstanceGuard(tmp_path, name="deepcode-test")
    assert guard1.acquire() is True
    assert guard1.held and guard1.owner_pid() == os.getpid()
    assert guard2.acquire() is False
    guard1.release()
    assert not guard1.held
    assert guard2.acquire() is True
    guard2.release()
    assert not guard2.path.exists()


# ---------------------------------------------------------------------------
# Deferred cleanup scripts (EOSMARKER format)
# ---------------------------------------------------------------------------


def test_cleanup_script_render_parse_roundtrip_and_validation():
    script = CleanupScript(
        entries=(
            CleanupEntry(CleanupAction.DELETE, r"C:\tmp\a.bin"),
            CleanupEntry(CleanupAction.RMDIR, r"C:\tmp\dir"),
        ),
        extra_headers=("# job: unit-test",),
    )
    text = script.render()
    assert text.startswith(HEADER_PREFIX + "\n")
    assert NO_REBOOT_MARKER in text
    assert text.rstrip("\n").endswith(EOS_MARKER)
    parsed = CleanupScript.parse(text)
    assert parsed == script
    assert parsed.entries[0].action is CleanupAction.DELETE

    with pytest.raises(CleanupError):
        CleanupScript.parse(text.replace(EOS_MARKER + "\n", ""))
    with pytest.raises(CleanupError):
        CleanupScript.parse(text + "delete\tC:\\evil\n")
    with pytest.raises(CleanupError):
        CleanupEntry(CleanupAction.DELETE, "bad\npath")
    with pytest.raises(CleanupError):
        CleanupEntry(CleanupAction.DELETE, " bad-path")
    with pytest.raises(CleanupError):
        CleanupScript.parse("# something-else\nEOSMARKER\n")


def test_cleanup_executor_dry_run_and_real_run(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("bye", encoding="utf-8")
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    script = CleanupScript(entries=(
        CleanupEntry(CleanupAction.DELETE, str(victim)),
        CleanupEntry(CleanupAction.RMDIR, str(empty_dir)),
    ))
    executor = CleanupExecutor(workdir=tmp_path)

    dry = executor.execute(script, dry_run=True)
    assert dry.executed is False and dry.returncode is None
    assert victim.exists() and empty_dir.exists()
    assert dry.argv[0] == sys.executable

    real = executor.execute(script)
    assert real.executed is True
    assert real.returncode == 0, real.detail
    assert not victim.exists() and not empty_dir.exists()
    assert real.remaining == ()


def test_cleanup_executor_wraps_custom_runner_and_queue(tmp_path):
    victim = tmp_path / "queued.txt"
    victim.write_text("x", encoding="utf-8")
    calls: list[list[str]] = []

    class Result:
        returncode = 0

    def runner(argv):
        calls.append(list(argv))
        return Result()

    queue = DeferredCleanupQueue()
    queue.delete(victim)
    queue.delete(victim)  # deduplicated
    queue.rmdir(tmp_path)
    assert len(queue) == 2
    preview = queue.to_script().render()
    assert preview.count("\n") >= 5 and preview.count(EOS_MARKER) == 1

    executor = CleanupExecutor(runner=runner)
    receipt = queue.flush(executor, dry_run=True)
    assert receipt.executed is False and len(calls) == 0 and len(queue) == 2
    receipt = queue.flush(executor)
    assert receipt.executed is True and receipt.returncode == 0
    assert len(calls) == 1 and calls[0][0] == sys.executable
    assert len(queue) == 0


# ---------------------------------------------------------------------------
# Typed MCP handover
# ---------------------------------------------------------------------------


def _triples(history):
    return [(e.stage, e.reason, e.outcome) for e in history]


def test_handover_open_rotate_drain_and_transitions():
    events: list[LifecycleEvent] = []
    ctl = HandoverController(account_id="acct-1", telemetry=events.append)
    assert isinstance(ctl.state, Closed)
    assert isinstance(ctl.open("c1"), Active)
    assert ctl.state.connection_id == "c1"
    assert _triples(ctl.history) == [
        (HandoverStage.CANDIDATE, HandoverReason.NEGOTIATED, HandoverOutcome.READY),
        (HandoverStage.CANDIDATE, HandoverReason.READY, HandoverOutcome.ACCEPTED),
        (HandoverStage.ACTIVATION, HandoverReason.READY, HandoverOutcome.ACCEPTED),
        (HandoverStage.ACTIVATION, HandoverReason.READY, HandoverOutcome.ACTIVATED),
    ]

    state = ctl.rotate("c2")
    assert isinstance(state, Draining)
    assert state.active_connection_id == "c2" and state.draining_connection_id == "c1"
    assert state.to_dict()["draining_connection_id"] == "c1"
    assert ctl.history[-1].stage is HandoverStage.DRAIN
    assert ctl.history[-1].detail == "draining c1"
    assert isinstance(ctl.complete_drain(), Active)
    assert ctl.state.connection_id == "c2"
    assert len(events) == len(ctl.history)

    with pytest.raises(HandoverTransitionError) as exc:
        ctl.reconnect("c3")
    assert "reclaiming" in str(exc.value)
    with pytest.raises(ValueError):
        ctl.rotate("c2")
    with pytest.raises(ValueError):
        Active("")

    sub_events: list[LifecycleEvent] = []
    sub = ctl.subscribe(sub_events.append)
    ctl.close()
    assert isinstance(ctl.state, Closed)
    assert len(sub_events) == 2
    sub.deregister()
    ctl.close()  # idempotent
    assert len(sub_events) == 2


def test_handover_legacy_reclaim_reconnect_and_claim_budget():
    clock = {"now": 0.0}
    policy = ClaimRecoveryPolicy(max_attempts=2, max_elapsed_s=10.0)
    ctl = HandoverController(claim_policy=policy, clock=lambda: clock["now"])
    assert isinstance(ctl.open_legacy("legacy-1"), LegacyConnected)
    assert ctl.history[0].reason is HandoverReason.LEGACY

    state = ctl.reclaim(remaining_sessions=3)
    assert isinstance(state, Reclaiming)
    assert state.remaining_sessions == 3 and ctl.snapshot()["claim_attempts"] == 1
    ctl.reconnect_failed(HandoverReason.APPLICATION_UNRESPONSIVE)
    assert isinstance(ctl.state, Reclaiming)
    assert ctl.history[-1].outcome is HandoverOutcome.FAILED
    ctl.reclaim(remaining_sessions=2)
    assert ctl.snapshot()["claim_attempts"] == 2
    ctl.reconnect_failed()
    with pytest.raises(ClaimRecoveryExhausted) as exc:
        ctl.reclaim(remaining_sessions=1)
    assert exc.value.attempts == 3 and exc.value.policy.max_attempts == 2

    # Successful reconnect resets the claim episode and activates the new id.
    assert isinstance(ctl.reconnect("fresh-1"), Active)
    assert ctl.claim_policy.allow(1, 0.0)
    with pytest.raises(HandoverTransitionError):
        ctl.reconnect_failed()

    # Elapsed-time budget is enforced independently of attempt count.
    clock2 = {"now": 0.0}
    ctl2 = HandoverController(
        claim_policy=ClaimRecoveryPolicy(max_attempts=5, max_elapsed_s=10.0),
        clock=lambda: clock2["now"],
    )
    ctl2.open("a")
    clock2["now"] = 100.0
    ctl2.reclaim()
    ctl2.reconnect_failed()
    clock2["now"] = 111.0
    with pytest.raises(ClaimRecoveryExhausted):
        ctl2.reclaim()
    assert ctl2.fail(HandoverReason.UNKNOWN) == Closed()
    assert ctl2.snapshot()["state"]["kind"] == "closed"


def test_handover_async_telemetry_sink_delivery_and_drops():
    delivered: list[LifecycleEvent] = []
    sink = AsyncTelemetrySink(delivered.append, max_queue=64)
    ctl = HandoverController(telemetry=sink)
    ctl.open("c1")
    ctl.rotate("c2")
    ctl.complete_drain()
    ctl.close()
    assert sink.flush(timeout=2.0) is True
    assert len(delivered) == len(ctl.history)
    stats = sink.stats()
    assert stats["delivered"] == len(ctl.history)
    assert stats["dropped"] == 0 and stats["failed"] == 0
    sink.close()
    sink.close()  # idempotent
    sink.record(LifecycleEvent(HandoverStage.DRAIN, HandoverReason.READY, HandoverOutcome.READY))
    assert sink.stats()["dropped"] == 1

    entered = threading.Event()
    release = threading.Event()

    def blocking_sink(_event):
        entered.set()
        release.wait(1.0)

    slow = AsyncTelemetrySink(blocking_sink, max_queue=1)
    event = LifecycleEvent(HandoverStage.CANDIDATE, HandoverReason.READY, HandoverOutcome.READY)
    slow.record(event)
    assert entered.wait(1.0)
    slow.record(event)
    slow.record(event)  # queue full → dropped, record() returns immediately
    assert slow.stats()["dropped"] == 1
    release.set()
    assert slow.flush(timeout=2.0) is True
    assert slow.stats()["delivered"] == 2
    slow.close()


def test_legacy_message_adapter_roundtrip_and_errors():
    legacy = LegacyMessageAdapter.to_legacy(
        7, Methods.INITIALIZE, {"deepcode_session_id": "sess_01", "protocol_version": "1"}
    )
    assert legacy["jsonrpc"] == "2.0" and legacy["id"] == 7
    modern = LegacyMessageAdapter.to_modern(legacy)
    assert modern["method"] == "initialize"
    assert modern["session_id"] == "sess_01"
    with pytest.raises(ProtocolError) as exc:
        LegacyMessageAdapter.to_modern({"jsonrpc": "1.0", "method": "x"})
    assert exc.value.code == "invalid_jsonrpc"
    with pytest.raises(ProtocolError):
        LegacyMessageAdapter.to_modern({"jsonrpc": "2.0", "method": "x", "params": []})
    with pytest.raises(ProtocolError):
        LegacyMessageAdapter.to_legacy(1, "")


# ---------------------------------------------------------------------------
# Protocol hygiene
# ---------------------------------------------------------------------------


def test_protocol_constants_and_header_validation():
    assert STATELESS_CAPABILITY == "mcp-2026-07-28"
    assert STATELESS_MCP_VERSION == "2026-07-28"
    assert DEEPCODE_PROTOCOL_VERSION == "2025-11-05"
    assert is_reserved_header(ProtocolHeaders.MCP_SESSION_ID.lower())
    assert is_reserved_header(ProtocolHeaders.ACTIVATION_TOKEN)
    headers = validate_headers({
        ProtocolHeaders.MCP_PROTOCOL_VERSION: "2026-07-28",
        "X-Trace-Id": "abc-123",
    })
    assert headers["X-Trace-Id"] == "abc-123"
    with pytest.raises(ProtocolError) as exc:
        validate_headers({ProtocolHeaders.ACTIVATION_TOKEN: "spoof"})
    assert exc.value.code == "reserved_header"
    with pytest.raises(ProtocolError) as exc:
        validate_headers({"X-Bad": "line1\r\nX-Injected: yes"})
    assert exc.value.code == "unsafe_header_value"
    with pytest.raises(ProtocolError):
        validate_headers({"Bad Header": "x"})
    assert validate_headers({ProtocolHeaders.ACTIVATION_TOKEN: "ok"}, allow_reserved=True)
    assert sanitize_header_value("a\x00b\r\nc") == "abc"
    assert sanitize_for_message("  token\n  ") == "token"
    assert bearer_token("abc") == "Bearer abc"
    with pytest.raises(ProtocolError):
        bearer_token("abc\r\nX: 1")


def test_protocol_session_ids_methods_and_negotiation():
    assert validate_session_id("Abc_123-XYZ") == "Abc_123-XYZ"
    for bad in ("", "has space", "a" * 129, "中文", "semi;colon"):
        with pytest.raises(ProtocolError) as exc:
            validate_session_id(bad)
        assert exc.value.code == "invalid_session_id"
    assert extract_session_id({"session_id": "ok_1"}) == "ok_1"
    assert extract_session_id(json.dumps({"sessionId": "ok_2"})) == "ok_2"
    assert extract_session_id("not json") is None
    assert extract_session_id({"session_id": "bad id"}) is None

    assert Methods.SESSION_READY.value == "session/ready"
    assert is_streaming_method("tools/message")
    assert is_streaming_method(Methods.MESSAGE.value)
    assert not is_streaming_method(Methods.PING.value)
    assert is_signal_method(Methods.SIGNAL_CANCEL.value)
    assert extract_method({"method": "signal/pause"}) == "signal/pause"
    assert extract_method('{"method": "ping"}') == "ping"

    modern = negotiate_protocol(STATELESS_MCP_VERSION)
    assert modern.selected == STATELESS_MCP_VERSION and not modern.legacy
    legacy = negotiate_protocol(DEEPCODE_PROTOCOL_VERSION)
    assert legacy.selected == DEEPCODE_PROTOCOL_VERSION and legacy.legacy
    assert legacy.reason == "legacy"
    fallback = negotiate_protocol("mcp-1999-01-01")
    assert fallback.legacy and fallback.reason == "unsupported_fallback"
    assert fallback.selected == DEEPCODE_PROTOCOL_VERSION
    with pytest.raises(ProtocolError) as exc:
        negotiate_protocol("mcp-1999-01-01", allow_legacy=False)
    assert exc.value.code == "unsupported_version"
    default = negotiate_protocol(None)
    assert default.reason == "default" and not default.legacy
    assert default.to_dict()["supported"] == [STATELESS_MCP_VERSION, DEEPCODE_PROTOCOL_VERSION]
