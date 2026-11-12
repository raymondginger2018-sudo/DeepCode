"""Tests for the lark-oapi CARD-frame monkey-patch in the Feishu bridge.

lark-oapi <=1.7.5 silently drops MessageType.CARD frames in
``_handle_data_frame`` (line 362-363), so mobile card clicks time out
with error 200340 ("出错了，请稍后重试").  The bridge patches this by
routing CARD frames through ``_do_without_validation`` exactly like
EVENT frames.

Covers:
* CARD frame -> handler invoked, response written back
* EVENT frame -> delegates to the original implementation
* handler exception -> 500 response, no crash
"""

from __future__ import annotations

import asyncio
import json


from integrations.feishu_approver.bridge import _patch_lark_card_frames


class FakeHeader:
    def __init__(self, key: str, value: str):
        self.key = key
        self.value = value


class FakeHeaders:
    """Mimics protobuf RepeatedCompositeFieldContainer for Frame.headers."""

    def __init__(self, headers: list[FakeHeader] | None = None):
        self._headers: list[FakeHeader] = headers or []

    def add(self) -> FakeHeader:
        h = FakeHeader("", "")
        self._headers.append(h)
        return h

    def __iter__(self):
        return iter(self._headers)


class FakeFrame:
    def __init__(self, headers: FakeHeaders, payload: bytes = b""):
        self.headers = headers
        self.payload = payload

    def SerializeToString(self) -> bytes:
        """Stub — the patch writes the serialized frame back to the socket."""
        return self.payload


def make_frame(msg_type: str, payload: dict | None = None) -> FakeFrame:
    """Build a Frame-like object with the SDK's standard headers."""
    headers = FakeHeaders(
        [
            FakeHeader("type", msg_type),
            FakeHeader("message_id", "msg_1"),
            FakeHeader("trace_id", "trace_1"),
            FakeHeader("sum", "1"),
            FakeHeader("seq", "0"),
        ]
    )
    return FakeFrame(headers, json.dumps(payload or {}).encode())


class FakeEventHandler:
    def __init__(self, result=None, raise_exc: bool = False):
        self._result = result
        self._raise = raise_exc
        self.called = False
        self.pl: bytes | None = None

    def _do_without_validation(self, pl: bytes):
        self.called = True
        self.pl = pl
        if self._raise:
            raise RuntimeError("handler exploded")
        return self._result


class FakeWsClient:
    """Minimal stand-in for lark.ws.Client with the internals the patch uses."""

    def __init__(self, handler: FakeEventHandler | None = None):
        self._event_handler = handler or FakeEventHandler()
        self._written: list[bytes] = []
        self._original_called = False
        # The "original" _handle_data_frame; the patch wraps this.
        self._handle_data_frame = self._orig_handle

    async def _orig_handle(self, frame):
        self._original_called = True

    async def _write_message(self, data: bytes):
        self._written.append(data)

    def _combine(self, msg_id, sum_, seq, bs):
        return bs  # single-frame payloads pass through


# ---------------------------------------------------------------- CARD frame


def test_card_frame_routes_to_handler():
    """A CARD frame must invoke the event handler and write a response."""
    handler = FakeEventHandler(result={"toast": {"type": "success"}})
    ws = FakeWsClient(handler)
    _patch_lark_card_frames(ws)

    frame = make_frame("card", {"event_type": "card.action.trigger"})
    asyncio.run(ws._handle_data_frame(frame))

    assert handler.called, "handler must be invoked for CARD frames"
    assert ws._written, "a response frame must be written back"
    assert not ws._original_called, "CARD frames must not go to the original"


def test_card_frame_response_contains_handler_result():
    """The response payload must base64-encode the handler's return value."""
    import base64

    handler = FakeEventHandler(result={"toast": {"type": "success", "content": "ok"}})
    ws = FakeWsClient(handler)
    _patch_lark_card_frames(ws)

    frame = make_frame("card")
    asyncio.run(ws._handle_data_frame(frame))

    # The SDK marshals Response as JSON with base64-encoded data.
    raw = json.loads(ws._written[0].decode())
    data = json.loads(base64.b64decode(raw["data"]))
    assert data["toast"]["content"] == "ok"


def test_card_frame_no_result_still_responds():
    """Even if the handler returns None, a response frame is sent."""
    handler = FakeEventHandler(result=None)
    ws = FakeWsClient(handler)
    _patch_lark_card_frames(ws)

    frame = make_frame("card")
    asyncio.run(ws._handle_data_frame(frame))

    assert handler.called
    assert ws._written, "response must be written even when handler returns None"


def test_card_frame_handler_exception_returns_500():
    """A handler exception must produce a 500 response, not crash."""
    handler = FakeEventHandler(raise_exc=True)
    ws = FakeWsClient(handler)
    _patch_lark_card_frames(ws)

    frame = make_frame("card")
    asyncio.run(ws._handle_data_frame(frame))  # must not raise

    raw = json.loads(ws._written[0].decode())
    assert raw["code"] == 500


# ---------------------------------------------------------------- EVENT frame


def test_event_frame_delegates_to_original():
    """An EVENT frame must go to the original _handle_data_frame."""
    ws = FakeWsClient()
    _patch_lark_card_frames(ws)

    frame = make_frame("event", {"event_type": "im.message.receive_v1"})
    asyncio.run(ws._handle_data_frame(frame))

    assert ws._original_called, "EVENT frames must delegate to the original"
    assert not ws._event_handler.called, "patch must not intercept EVENT frames"


def test_unknown_frame_type_delegates_to_original():
    """A non-card, non-event frame type must still delegate."""
    ws = FakeWsClient()
    _patch_lark_card_frames(ws)

    frame = make_frame("ping")
    asyncio.run(ws._handle_data_frame(frame))

    assert ws._original_called


# ---------------------------------------------------------------- multi-frame


def test_card_frame_multi_frame_combine():
    """A CARD frame with sum>1 must go through _combine."""
    handler = FakeEventHandler(result={"ok": True})
    ws = FakeWsClient(handler)
    _patch_lark_card_frames(ws)

    frame = make_frame("card")
    # Override sum/seq headers to simulate a multi-frame message
    for h in frame.headers._headers:
        if h.key == "sum":
            h.value = "2"
        if h.key == "seq":
            h.value = "0"

    asyncio.run(ws._handle_data_frame(frame))

    assert handler.called, "handler must be invoked after combine"
    assert ws._written


# ---------------------------------------------------------------- idempotent


def test_patch_is_idempotent():
    """Applying the patch twice must not break anything."""
    handler = FakeEventHandler(result={"ok": True})
    ws = FakeWsClient(handler)
    _patch_lark_card_frames(ws)
    _patch_lark_card_frames(ws)  # second application wraps the first

    frame = make_frame("card")
    asyncio.run(ws._handle_data_frame(frame))

    assert handler.called
    assert ws._written
