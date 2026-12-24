"""Closed-loop test for the Feishu approval bridge with a mock RPC client.

Covers the full decision path without touching a real DeepCode service or a
real Feishu tenant:

* ``approval.requested`` push  -> prompt card sent
* allowlisted card click       -> ``approval/respond`` approved_session
* unlisted card click          -> ignored (no respond)
* unanswered prompt            -> ``timeout_action`` decision on timeout
                                 (default fail-closed ``denied``)
* card-send failure            -> fail-closed ``denied`` (no hang)
* startup sweep                -> missed pending approval re-prompted
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

# The bridge lazy-imports lark_oapi's im.v1 package inside the to_thread worker
# on first card send; that cold import costs ~3.6s on this machine, far beyond
# settle()'s window. Warm it here so tests measure bridge logic, not import
# latency (production warms it in _start_feishu before connecting).
import lark_oapi.api.im.v1  # noqa: F401
import pytest

from app_server.errors import RpcError
from integrations.feishu_approver.bridge import (
    DECISION_APPROVE_SESSION,
    DECISION_DENY,
    ApprovalBridge,
)
from integrations.feishu_approver.config import BridgeSettings

ME = "ou_me"
OTHER = "ou_stranger"


def make_bridge(
    *, timeout_seconds: int = 0, timeout_action: str = "deny"
) -> tuple[ApprovalBridge, FakeRpc]:
    """Build a bridge wired to a FakeRpc and a fake Feishu sender.

    The FakeRpc is created here (not inside ``factory``) so the test and the
    bridge share one instance: sweep fixtures and ``responded`` must be visible
    to both sides.
    """
    settings = BridgeSettings(
        app_id="cli_test",
        app_secret="secret",
        open_ids=(ME,),
        timeout_seconds=timeout_seconds,
        timeout_action=timeout_action,
        chat_ids=(),
        database_path=None,
    )
    rpc = FakeRpc(lambda _: None)

    def factory(files, notify):
        rpc.notify = notify
        return rpc

    bridge = ApprovalBridge(settings, client_factory=factory)
    bridge._lark_client = FakeFeishu()
    # Bypass the real Feishu long connection; tests drive clicks directly.
    bridge._start_feishu = lambda: None  # type: ignore[method-assign]
    return bridge, rpc


def approval_view(approval_id: str, *, status: str = "pending") -> dict:
    return {
        "id": approval_id,
        "threadId": "thr_1",
        "turnId": "turn_1",
        "status": status,
        "request": {
            # Real core payloads are camelCase (see ApprovalService.request);
            # the old snake_case fixture masked the card's toolName bug.
            "toolName": "bash",
            "arguments": {"command": "ls"},
            "reason": "test",
        },
    }


def notify_frame(approval: dict) -> dict:
    return {
        "method": "approval.requested",
        "params": {"threadId": approval["threadId"], "payload": {"approval": approval}},
    }


def card_event(approval_id: str, *, open_id: str = ME, action: str = "approve_session"):
    """Fabricate the lark P2CardActionTrigger shape the handler reads."""
    return SimpleNamespace(
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id=open_id),
            action=SimpleNamespace(
                value={"approval_id": approval_id, "action": action}
            ),
        )
    )


class FakeRpc:
    """Records requests and lets tests drive the notify callback."""

    def __init__(self, notify):
        self.notify = notify
        self.calls: list[tuple[str, dict]] = []
        self.responded: list[dict] = []
        self.fail_request = False
        self.sweep_threads: list[dict] = []
        self.sweep_turns: dict[str, list[dict]] = {}
        self.sweep_snapshots: dict[str, dict] = {}

    async def connect(self, initialize, *, start=False):
        return {"serviceInfo": {"instance": "test"}}

    async def request(self, method, params):
        self.calls.append((method, params))
        if self.fail_request:
            raise RuntimeError("fake rpc failure")
        if method == "approval/respond":
            self.responded.append(params)
            return {
                "approval": {"id": params["approvalId"], "status": params["decision"]}
            }
        if method == "thread/list":
            return {"threads": self.sweep_threads}
        if method == "turn/list":
            return {"turns": self.sweep_turns.get(params.get("threadId"), [])}
        if method == "turn/read":
            return self.sweep_snapshots.get(params.get("turnId"), {"approvals": []})
        return {}

    async def close(self):
        return None


class FakeFeishu:
    """Stands in for lark.Client.im.v1.message.create/patch."""

    def __init__(self):
        self.created: list[dict] = []
        self.patched: list[dict] = []
        self.fail_create = False

        self._im_v1_message = SimpleNamespace(create=self.create, patch=self.patch)

    @property
    def im(self):  # matches the real client's attribute chain
        return SimpleNamespace(v1=SimpleNamespace(message=self._im_v1_message))

    def create(self, request):
        # The bridge builds a real CreateMessageRequest; we only need the body.
        if self.fail_create:
            return SimpleNamespace(success=lambda: False, code=1, msg="boom")
        self.created.append(request)
        return SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="ok",
            data=SimpleNamespace(message_id=f"om_{len(self.created)}"),
        )

    def patch(self, request):
        self.patched.append(request)
        return SimpleNamespace(success=lambda: True, code=0, msg="ok")


async def settle(bridge: ApprovalBridge, *, rounds: int = 50):
    """Let scheduled coroutines and to_thread card sends finish."""
    for _ in range(rounds):
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_push_then_click_approves():
    bridge, rpc = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    view = approval_view("apr_1")
    bridge._on_notify(notify_frame(view))
    await settle(bridge)

    assert "apr_1" in bridge._pending
    assert len(bridge._lark_client.created) == 1

    toast = bridge._on_card_action(card_event("apr_1", action="approve_session"))
    await settle(bridge)

    assert rpc.responded == [
        {
            "approvalId": "apr_1",
            "decision": DECISION_APPROVE_SESSION,
            "message": "feishu:approve_session",
        }
    ]
    assert "apr_1" not in bridge._pending
    assert toast.toast.type == "success"
    # The prompt card was patched to a resolved card.
    assert len(bridge._lark_client.patched) == 1


@pytest.mark.asyncio
async def test_unlisted_click_is_ignored():
    bridge, rpc = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_notify(notify_frame(approval_view("apr_2")))
    await settle(bridge)

    toast = bridge._on_card_action(card_event("apr_2", open_id=OTHER))
    await settle(bridge)

    assert rpc.responded == []
    assert "apr_2" in bridge._pending  # still awaiting an authorized decision
    assert toast.toast.type == "error"


@pytest.mark.asyncio
async def test_double_click_second_is_ignored():
    bridge, rpc = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_notify(notify_frame(approval_view("apr_3")))
    await settle(bridge)

    first = bridge._on_card_action(card_event("apr_3", action="approve_once"))
    second = bridge._on_card_action(card_event("apr_3", action="deny"))
    await settle(bridge)

    assert first.toast.type == "success"
    assert second.toast.type == "warning"
    decisions = [c["decision"] for c in rpc.responded]
    assert decisions == ["approved_once"]


@pytest.mark.asyncio
async def test_timeout_denies():
    bridge, rpc = make_bridge(timeout_seconds=1)
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_notify(notify_frame(approval_view("apr_4")))
    await settle(bridge)
    assert "apr_4" in bridge._pending

    # Let the 1s timer fire.
    await asyncio.sleep(1.2)
    await settle(bridge)

    assert rpc.responded == [
        {"approvalId": "apr_4", "decision": DECISION_DENY, "message": "timeout"}
    ]
    assert "apr_4" not in bridge._pending


@pytest.mark.asyncio
async def test_timeout_approves_session_when_configured():
    """timeout_action=approve_session auto-allows instead of denying."""
    bridge, rpc = make_bridge(timeout_seconds=1, timeout_action="approve_session")
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_notify(notify_frame(approval_view("apr_6")))
    await settle(bridge)
    assert "apr_6" in bridge._pending

    # Let the 1s timer fire.
    await asyncio.sleep(1.2)
    await settle(bridge)

    assert rpc.responded == [
        {
            "approvalId": "apr_6",
            "decision": DECISION_APPROVE_SESSION,
            "message": "timeout",
        }
    ]
    assert "apr_6" not in bridge._pending


@pytest.mark.asyncio
async def test_no_timeout_when_click_wins_race():
    bridge, rpc = make_bridge(timeout_seconds=1)
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_notify(notify_frame(approval_view("apr_5")))
    await settle(bridge)
    bridge._on_card_action(card_event("apr_5", action="approve_once"))
    await settle(bridge)

    # Wait past the timeout window; the cancelled timer must not deny.
    await asyncio.sleep(1.2)
    await settle(bridge)

    assert [c["decision"] for c in rpc.responded] == ["approved_once"]


@pytest.mark.asyncio
async def test_card_send_failure_denies():
    bridge, rpc = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()
    bridge._lark_client.fail_create = True

    bridge._on_notify(notify_frame(approval_view("apr_6")))
    await settle(bridge)

    assert rpc.responded == [
        {
            "approvalId": "apr_6",
            "decision": DECISION_DENY,
            "message": "card delivery failed",
        }
    ]
    assert "apr_6" not in bridge._pending


@pytest.mark.asyncio
async def test_sweep_recovers_missed_pending():
    bridge, rpc = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    missed = approval_view("apr_7")
    rpc.sweep_threads = [{"id": "thr_1", "status": "waiting"}]
    rpc.sweep_turns = {"thr_1": [{"id": "turn_1"}]}
    rpc.sweep_snapshots = {"turn_1": {"approvals": [missed]}}

    await bridge._sweep_pending()
    await settle(bridge)

    assert "apr_7" in bridge._pending
    assert len(bridge._lark_client.created) == 1


@pytest.mark.asyncio
async def test_prompt_card_is_sent_to_every_configured_open_id():
    settings = BridgeSettings(
        app_id="cli_test",
        app_secret="secret",
        open_ids=(ME, OTHER),
        timeout_seconds=0,
        timeout_action="deny",
        chat_ids=(),
        database_path=None,
    )
    rpc = FakeRpc(lambda _: None)
    bridge = ApprovalBridge(
        settings, client_factory=lambda files, notify: rpc
    )
    bridge._lark_client = FakeFeishu()
    bridge._start_feishu = lambda: None  # type: ignore[method-assign]
    sent: list[tuple[str, str]] = []

    def create(receive_id_type, body):
        sent.append((receive_id_type, body["receive_id"]))
        return f"om_{len(sent)}"

    bridge._create_message = create  # type: ignore[method-assign]
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_notify(notify_frame(approval_view("apr_multi")))
    await settle(bridge)

    assert sent == [("open_id", ME), ("open_id", OTHER)]
    assert bridge._pending["apr_multi"]["messageIds"] == ["om_1", "om_2"]


@pytest.mark.asyncio
async def test_connect_rpc_failure_clears_rpc_and_closes_candidate():
    class FailingRpc:
        def __init__(self):
            self.closed = False

        async def connect(self, initialize, *, start=False):
            raise RuntimeError("connect failed")

        async def close(self):
            self.closed = True

    failing = FailingRpc()
    settings = BridgeSettings(
        app_id="cli_test",
        app_secret="secret",
        open_ids=(ME,),
        timeout_seconds=0,
        timeout_action="deny",
        chat_ids=(),
        database_path=None,
    )
    bridge = ApprovalBridge(settings, client_factory=lambda files, notify: failing)
    with pytest.raises(RuntimeError, match="connect failed"):
        await bridge._connect_rpc()
    assert bridge._rpc is None
    assert failing.closed is True

    healthy = SequenceRpc()
    bridge._client_factory = lambda files, notify: healthy
    await bridge._connect_rpc()
    assert bridge._rpc is healthy


# --------------------------------------------------- RPC self-healing (NOT_CONNECTED)


class SequenceRpc:
    """Fake client handing out scripted responses; one instance per connect.

    The factory hands out ``clients[0]`` on first connect, ``clients[1]`` on
    the next, last repeating — so ``len(handed)`` proves how many reconnects
    happened. Each entry in ``script`` is either an exception to raise or a
    dict to return; an empty script returns a healthy ``{"threads": []}``.
    """

    def __init__(self, script=()):
        self.script = list(script)
        self.calls: list[tuple[str, dict]] = []
        self.connects = 0
        self.closed = asyncio.Event()

    async def connect(self, initialize, *, start=False):
        self.connects += 1
        return {"serviceInfo": {"instance": f"seq-{self.connects}"}}

    async def request(self, method, params):
        self.calls.append((method, params))
        # Yield before answering so concurrent _rpc_request callers genuinely
        # interleave; without this the first caller finishes its whole
        # reconnect synchronously and the second never sees the dead client.
        await asyncio.sleep(0)
        if not self.script:
            return {"threads": []}
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self):
        self.closed.set()


def make_sequence_bridge(*clients: SequenceRpc) -> tuple[ApprovalBridge, list]:
    """Bridge whose factory hands out ``clients`` in order (last repeats)."""
    settings = BridgeSettings(
        app_id="cli_test",
        app_secret="secret",
        open_ids=(ME,),
        timeout_seconds=0,
        timeout_action="deny",
        chat_ids=(),
        database_path=None,
    )
    handed: list[SequenceRpc] = []

    def factory(files, notify):
        client = clients[len(handed)] if len(handed) < len(clients) else clients[-1]
        handed.append(client)
        return client

    bridge = ApprovalBridge(settings, client_factory=factory)
    bridge._lark_client = FakeFeishu()
    bridge._start_feishu = lambda: None  # type: ignore[method-assign]
    return bridge, handed


@pytest.mark.asyncio
async def test_rpc_request_reconnects_on_not_connected():
    """NOT_CONNECTED (request provably unsent) rebuilds the connection and retries once."""
    dead = SequenceRpc(
        [RpcError(-32000, "Service connection closed", stable_code="NOT_CONNECTED")]
    )
    healthy = SequenceRpc()
    bridge, handed = make_sequence_bridge(dead, healthy)
    await bridge._connect_rpc()

    result = await bridge._rpc_request(
        "turn/enqueue", {"threadId": "thr_1", "prompt": "hi"}
    )

    assert result == {"threads": []}  # healthy client answered
    assert len(handed) == 2  # exactly one reconnect
    # The dead connection saw only the failed attempt — the retry never
    # landed on it. The fresh connection saw the post-reconnect sweep
    # (thread/list) plus the retried original request.
    assert dead.calls == [("turn/enqueue", {"threadId": "thr_1", "prompt": "hi"})]
    assert ("turn/enqueue", {"threadId": "thr_1", "prompt": "hi"}) in healthy.calls


@pytest.mark.asyncio
async def test_rpc_request_does_not_retry_result_unknown():
    """RESULT_UNKNOWN (request may have been sent) propagates — no blind retry."""
    unknown = SequenceRpc(
        [RpcError(-32000, "Result unknown", stable_code="RESULT_UNKNOWN")]
    )
    healthy = SequenceRpc()
    bridge, handed = make_sequence_bridge(unknown, healthy)
    await bridge._connect_rpc()

    with pytest.raises(RpcError) as excinfo:
        await bridge._rpc_request("turn/enqueue", {"threadId": "thr_1", "prompt": "hi"})

    assert excinfo.value.stable_code == "RESULT_UNKNOWN"
    assert len(handed) == 1  # no reconnect: the request may have landed


@pytest.mark.asyncio
async def test_concurrent_not_connected_triggers_single_rebuild():
    """Two concurrent failures on one dead connection share a single reconnect."""
    not_connected = RpcError(
        -32000, "Service connection closed", stable_code="NOT_CONNECTED"
    )
    dead = SequenceRpc([not_connected, not_connected])
    healthy = SequenceRpc()
    bridge, handed = make_sequence_bridge(dead, healthy)
    await bridge._connect_rpc()

    results = await asyncio.gather(
        bridge._rpc_request("thread/list", {"limit": 1}),
        bridge._rpc_request("thread/list", {"limit": 2}),
    )

    assert results == [{"threads": []}, {"threads": []}]
    assert len(handed) == 2  # initial + exactly one rebuild for both waiters
    assert dead.connects == 1  # the dead instance was never reused
