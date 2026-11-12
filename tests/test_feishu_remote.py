"""Tests for the phone -> DeepCode remote-control channel.

Covers the RemoteController command loop against fake RPC/send callables and
the bridge glue that feeds it (``_on_message`` dispatch plus the
``_rpc_request``/``_send_message`` seams) without a real app_server or a real
Feishu tenant:

* plain text        -> ``turn/start`` (``turn/enqueue`` when busy) + running card
* ``新任务 …``      -> fresh ``thread/start`` then the first turn
* ``中断``/``停止`` -> ``turn/interrupt`` on the active turn (or stop button)
* ``会话``          -> list recent threads
* ``恢复会话 <ID>`` -> switch back to an old thread (persisted)
* ``状态``/``帮助`` -> plain-text replies
* live events       -> throttled in-place patches of the running card
* settled tracked turn -> same card patched to the report; untracked silent
* session state     -> ``state_file`` JSON persists {projectId, threadId}
* bridge glue       -> allowlist gate, non-text/malformed drop, adapter shape
"""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

# The bridge lazy-imports lark_oapi's im.v1 package inside the to_thread
# worker on first send; warm it here so tests measure bridge logic, not import
# latency (same trick as test_feishu_approver).
import lark_oapi.api.im.v1  # noqa: F401
import pytest

from integrations.feishu_approver.bridge import ApprovalBridge
from integrations.feishu_approver.config import BridgeSettings
from integrations.feishu_approver.remote import (
    COMMAND_HELP,
    COMMAND_INTERRUPT,
    COMMAND_NEW,
    COMMAND_PROMPT,
    COMMAND_RESUME,
    COMMAND_SESSIONS,
    COMMAND_STATUS,
    RemoteController,
    parse_command,
)

ME = "ou_me"
OTHER = "ou_stranger"
CHAT = "oc_room"
WORKSPACE = "C:/work/feishu-remote-test"


def make_settings() -> BridgeSettings:
    return BridgeSettings(
        app_id="cli_test",
        app_secret="secret",
        open_ids=(ME,),
        timeout_seconds=0,
        chat_ids=(),
        database_path=None,
        remote_workspace=WORKSPACE,
    )


# --------------------------------------------------------------- test doubles


class FakeRpc:
    """Records app_server RPC calls and serves canned snapshots.

    Doubles as the NativeRpcClient seam (``connect``/``request``/``close``) so
    the bridge's ``client_factory`` can return it directly.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.projects: list[dict] = []
        self.threads: list[dict] = []
        self.fail = False
        self.fail_turn_start = False
        self.interrupt_accepted = True
        self.turn_read: dict = {}

    async def connect(self, initialize, *, start: bool = False) -> dict:
        return {"serviceInfo": {"instance": "test"}}

    async def request(self, method: str, params: dict) -> dict:
        self.calls.append((method, dict(params)))
        if self.fail:
            raise RuntimeError("rpc down")
        if method == "project/list":
            return {"projects": self.projects}
        if method == "project/add":
            return {"project": {"id": "proj_added"}}
        if method == "thread/list":
            return {"threads": self.threads}
        if method == "thread/start":
            return {"thread": {"id": "thr_1"}}
        if method == "turn/start":
            if self.fail_turn_start:
                raise RuntimeError("thread busy")
            return {"turn": {"id": "turn_1", "prompt": params.get("prompt", "")}}
        if method == "turn/enqueue":
            return {"turn": {"id": "turn_q", "prompt": params.get("prompt", "")}}
        if method == "turn/interrupt":
            return {"accepted": self.interrupt_accepted}
        if method == "turn/read":
            return self.turn_read or {"turn": {}, "items": []}
        return {}

    async def close(self) -> None:
        return None

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]


class FakeSend:
    """Records RemoteController sends; returns a fake message id."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str, str]] = []
        self.fail_interactive = False

    async def send(
        self, receive_id_type: str, receive_id: str, msg_type: str, content: str
    ) -> str:
        if msg_type == "interactive" and self.fail_interactive:
            raise RuntimeError("interactive send boom")
        self.sent.append((receive_id_type, receive_id, msg_type, content))
        return f"om_{len(self.sent)}"

    def texts(self) -> list[str]:
        return [
            json.loads(content)["text"]
            for _t, _r, msg_type, content in self.sent
            if msg_type == "text"
        ]


class FakePatch:
    """Records card patches (RemoteController's PatchFn seam)."""

    def __init__(self) -> None:
        self.patched: list[tuple[str, dict]] = []
        self.fail = False

    async def patch(self, message_id: str, card: dict) -> None:
        if self.fail:
            raise RuntimeError("patch boom")
        self.patched.append((message_id, card))


class FakeFeishu:
    """Stands in for lark.Client.im.v1.message.create/patch."""

    def __init__(self) -> None:
        self.created: list = []
        self.patched: list = []
        self.fail_create = False
        self.fail_patch = False
        self._im_v1_message = SimpleNamespace(create=self.create, patch=self.patch)

    @property
    def im(self):  # matches the real client's attribute chain
        return SimpleNamespace(v1=SimpleNamespace(message=self._im_v1_message))

    def create(self, request):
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
        if self.fail_patch:
            return SimpleNamespace(success=lambda: False, code=1, msg="boom")
        self.patched.append(request)
        return SimpleNamespace(success=lambda: True, code=0, msg="ok")


def make_controller(
    *, state_file=None, patch_fn=None
) -> tuple[RemoteController, FakeRpc, FakeSend]:
    rpc = FakeRpc()
    sender = FakeSend()
    controller = RemoteController(
        make_settings(),
        request=rpc.request,
        send=sender.send,
        patch=patch_fn,
        state_file=state_file,
    )
    return controller, rpc, sender


def make_bridge() -> tuple[ApprovalBridge, FakeRpc, FakeFeishu]:
    """A bridge wired to fakes; ``_start_feishu`` is stubbed out."""
    rpc = FakeRpc()

    def factory(files, notify):
        return rpc

    bridge = ApprovalBridge(make_settings(), client_factory=factory)
    bridge._lark_client = FakeFeishu()
    bridge._start_feishu = lambda: None  # type: ignore[method-assign]
    return bridge, rpc, bridge._lark_client


def message_event(
    text: str,
    *,
    open_id: str = ME,
    chat_id: str = CHAT,
    message_type: str = "text",
    content: str | None = None,
) -> SimpleNamespace:
    """Fabricate the lark P2ImMessageReceiveV1 shape ``_on_message`` reads."""
    if content is None:
        content = json.dumps({"text": text}, ensure_ascii=False)
    return SimpleNamespace(
        event=SimpleNamespace(
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id=open_id)),
            message=SimpleNamespace(
                message_type=message_type, content=content, chat_id=chat_id
            ),
        )
    )


def card_event(value: dict, *, open_id: str = ME) -> SimpleNamespace:
    """Fabricate the lark P2CardActionTrigger shape ``_on_card_action`` reads."""
    return SimpleNamespace(
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id=open_id),
            action=SimpleNamespace(value=value),
        )
    )


async def settle(rounds: int = 50) -> None:
    """Let scheduled coroutines and to_thread sends finish."""
    for _ in range(rounds):
        await asyncio.sleep(0.01)


def feishu_texts(feishu: FakeFeishu) -> list[str]:
    out = []
    for request in feishu.created:
        body = request.request_body
        if body.msg_type == "text":
            out.append(json.loads(body.content)["text"])
    return out


def feishu_cards(feishu: FakeFeishu) -> list[str]:
    return [
        request.request_body.content
        for request in feishu.created
        if request.request_body.msg_type == "interactive"
    ]


def sent_cards(sender: FakeSend) -> list[str]:
    return [
        content
        for _t, _r, msg_type, content in sender.sent
        if msg_type == "interactive"
    ]


# ----------------------------------------------------------------- parse_command


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("跑测试", (COMMAND_PROMPT, "跑测试")),
        ("  跑测试  ", (COMMAND_PROMPT, "跑测试")),
        ("新任务 修 bug", (COMMAND_NEW, "修 bug")),
        ("/new 修 bug", (COMMAND_NEW, "修 bug")),
        ("中断", (COMMAND_INTERRUPT, "")),
        ("停止", (COMMAND_INTERRUPT, "")),
        ("状态", (COMMAND_STATUS, "")),
        ("会话", (COMMAND_SESSIONS, "")),
        ("/sessions", (COMMAND_SESSIONS, "")),
        ("恢复会话 thr_9", (COMMAND_RESUME, "thr_9")),
        ("/resume thr_9", (COMMAND_RESUME, "thr_9")),
        ("帮助", (COMMAND_HELP, "")),
        ("", (COMMAND_HELP, "")),
    ],
)
def test_parse_command_mapping(text, expected):
    assert parse_command(text) == expected


# ------------------------------------------------------ RemoteController: prompts


@pytest.mark.asyncio
async def test_prompt_starts_turn_and_sends_running_card():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    assert rpc.methods() == [
        "project/list",
        "project/add",
        "thread/start",
        "turn/start",
    ]
    method, params = rpc.calls[-1]
    assert method == "turn/start"
    assert params["threadId"] == "thr_1"
    assert params["prompt"] == "跑测试"
    # messageId is mandatory (KEYED_METHODS: turn/start keyed by messageId);
    # omitting it made every phone submission fail with
    # "messageId must be a string".
    assert isinstance(params.get("messageId"), str) and params["messageId"]
    # The ack is an interactive "执行中" running card (one card per turn; it
    # is patched into the final report on settle), sent to the issuing chat.
    receive_id_type, receive_id, msg_type, content = sender.sent[-1]
    assert (receive_id_type, receive_id) == ("chat_id", CHAT)
    assert msg_type == "interactive"
    assert "DeepCode 执行中" in content
    assert "跑测试" in content


@pytest.mark.asyncio
async def test_prompt_reuses_existing_project():
    controller, rpc, sender = make_controller()
    rpc.projects = [
        {
            "id": "proj_9",
            "canonicalPath": os.path.normcase(os.path.normpath(WORKSPACE)),
        }
    ]
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    assert rpc.methods() == ["project/list", "thread/start", "turn/start"]
    assert rpc.calls[1][1]["projectId"] == "proj_9"


@pytest.mark.asyncio
async def test_busy_thread_falls_back_to_enqueue():
    controller, rpc, sender = make_controller()
    rpc.fail_turn_start = True
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="再跑一个")

    assert rpc.methods()[-2:] == ["turn/start", "turn/enqueue"]
    # one user submission -> one messageId; the enqueue fallback reuses the
    # id of the failed turn/start so a retry cannot double-run the prompt
    start_params = rpc.calls[-2][1]
    enqueue_params = rpc.calls[-1][1]
    assert enqueue_params["messageId"] == start_params["messageId"]
    cards = sent_cards(sender)
    assert len(cards) == 1
    assert "DeepCode 执行中" in cards[0]
    assert "turn_q" in cards[0]  # the stop button carries the queued turn id


@pytest.mark.asyncio
async def test_each_submission_gets_a_fresh_message_id():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="再跑一个")

    ids = [
        params["messageId"] for method, params in rpc.calls if method == "turn/start"
    ]
    assert len(ids) == 2
    assert len(set(ids)) == 2


@pytest.mark.asyncio
async def test_running_card_send_failure_falls_back_to_text():
    controller, rpc, sender = make_controller()
    sender.fail_interactive = True
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    assert "🚀 已开始执行" in sender.texts()[-1]
    assert "跑测试" in sender.texts()[-1]


# ------------------------------------------------- RemoteController: new/interrupt


@pytest.mark.asyncio
async def test_new_task_starts_thread_then_runs():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="新任务 修 bug")

    assert rpc.methods() == [
        "project/list",
        "project/add",
        "thread/start",
        "turn/start",
    ]
    assert rpc.calls[2][1]["title"] == "修 bug"
    assert rpc.calls[3][1]["prompt"] == "修 bug"
    assert "DeepCode 执行中" in sent_cards(sender)[-1]


@pytest.mark.asyncio
async def test_new_task_without_argument_asks_for_prompt():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="新任务")

    assert rpc.methods() == ["project/list", "project/add", "thread/start"]
    assert "🆕 新会话已就绪，请发送任务描述。" in sender.texts()[-1]


@pytest.mark.asyncio
async def test_interrupt_active_turn():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="中断")

    assert rpc.calls[-1] == (
        "turn/interrupt",
        {"threadId": "thr_1", "turnId": "turn_1"},
    )
    assert "⏹ 已请求中断。" in sender.texts()[-1]


@pytest.mark.asyncio
async def test_interrupt_without_active_task():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="中断")

    assert rpc.methods() == []
    assert "当前没有正在执行的任务。" in sender.texts()[-1]


@pytest.mark.asyncio
async def test_interrupt_not_accepted_is_reported():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")
    rpc.interrupt_accepted = False
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="中断")

    assert "中断未被接受" in sender.texts()[-1]


@pytest.mark.asyncio
async def test_interrupt_turn_by_explicit_id():
    """The stop button passes its turn_id; only tracked turns are interruptible."""
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    await controller.interrupt_turn("turn_1")
    assert rpc.calls[-1] == (
        "turn/interrupt",
        {"threadId": "thr_1", "turnId": "turn_1"},
    )

    await controller.interrupt_turn("turn_ghost")
    assert "当前没有正在执行的任务。" in sender.texts()[-1]
    assert rpc.methods().count("turn/interrupt") == 1


# ------------------------------------------------- RemoteController: live progress


@pytest.mark.asyncio
async def test_live_delta_patches_running_card_throttled():
    patcher = FakePatch()
    controller, rpc, sender = make_controller(patch_fn=patcher.patch)
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")
    assert "turn_1" in controller._live

    maybe = controller.handle_live_event(
        "item.delta",
        {"turnId": "turn_1", "itemId": "item_1", "channel": "text", "delta": "你好"},
    )
    assert maybe is not None  # first event is due (last_patch starts at 0)
    await maybe
    assert len(patcher.patched) == 1
    message_id, card = patcher.patched[0]
    assert message_id == "om_1"  # the running card sent at submission
    assert "你好" in json.dumps(card, ensure_ascii=False)

    # throttled: a second delta inside LIVE_PATCH_INTERVAL must not patch
    assert (
        controller.handle_live_event(
            "item.delta",
            {
                "turnId": "turn_1",
                "itemId": "item_1",
                "channel": "text",
                "delta": "世界",
            },
        )
        is None
    )
    assert len(patcher.patched) == 1


@pytest.mark.asyncio
async def test_live_event_ignores_non_text_channel_and_untracked_turn():
    patcher = FakePatch()
    controller, rpc, sender = make_controller(patch_fn=patcher.patch)
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    assert (
        controller.handle_live_event(
            "item.delta",
            {"turnId": "turn_1", "channel": "reasoning", "delta": "思考"},
        )
        is None
    )
    assert (
        controller.handle_live_event(
            "item.delta",
            {"turnId": "turn_other", "channel": "text", "delta": "x"},
        )
        is None
    )
    assert patcher.patched == []


@pytest.mark.asyncio
async def test_item_created_shows_activity_line_and_counts():
    patcher = FakePatch()
    controller, rpc, sender = make_controller(patch_fn=patcher.patch)
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    maybe = controller.handle_live_event(
        "item.created",
        {
            "turnId": "turn_1",
            "itemId": "tool_1",
            "payload": {
                "item": {
                    "id": "tool_1",
                    "kind": "command_execution",
                    "status": "in_progress",
                    "summary": "pytest -q",
                }
            },
        },
    )
    assert maybe is not None
    await maybe
    _message_id, card = patcher.patched[-1]
    flat = json.dumps(card, ensure_ascii=False)
    assert "pytest -q" in flat
    assert "command_execution×1" in flat

    # a later update of the same item refreshes the line but does not double-count
    maybe = controller.handle_live_event(
        "item.updated",
        {
            "turnId": "turn_1",
            "itemId": "tool_1",
            "payload": {
                "item": {
                    "id": "tool_1",
                    "kind": "command_execution",
                    "status": "completed",
                    "summary": "pytest -q (passed)",
                }
            },
        },
    )
    with controller._live_lock:
        controller._live["turn_1"].last_patch = 0.0  # force the next flush due
    if maybe is None:  # throttled before the reset — rebuild the coroutine
        maybe = controller.handle_live_event(
            "item.updated",
            {
                "turnId": "turn_1",
                "itemId": "tool_1",
                "payload": {
                    "item": {
                        "id": "tool_1",
                        "kind": "command_execution",
                        "status": "completed",
                        "summary": "pytest -q (passed)",
                    }
                },
            },
        )
    assert maybe is not None
    await maybe
    _message_id, card = patcher.patched[-1]
    flat = json.dumps(card, ensure_ascii=False)
    assert "pytest -q (passed)" in flat
    assert "command_execution×1" in flat  # still one: same item id


@pytest.mark.asyncio
async def test_settle_patches_running_card_in_place():
    patcher = FakePatch()
    controller, rpc, sender = make_controller(patch_fn=patcher.patch)
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")
    rpc.turn_read = {
        "turn": {"id": "turn_1", "status": "completed", "stopReason": "end_turn"},
        "items": [
            {
                "kind": "assistant_message",
                "payload": {
                    "text": "全部完成",
                    "phase": "final_answer",
                    "streaming": False,
                },
            }
        ],
    }

    await controller.handle_turn_event(
        {
            "payload": {
                "turn": {"id": "turn_1", "prompt": "跑测试", "status": "completed"}
            }
        }
    )

    assert len(patcher.patched) == 1
    message_id, card = patcher.patched[0]
    assert message_id == "om_1"
    assert "DeepCode 任务完成" in json.dumps(card, ensure_ascii=False)
    # one card per turn: the report did not arrive as a second interactive send
    assert (
        sent_cards(sender) == [sent_cards(sender)[0]] and len(sent_cards(sender)) == 1
    )
    assert controller._live == {}


@pytest.mark.asyncio
async def test_settle_falls_back_to_new_card_when_patch_fails():
    patcher = FakePatch()
    patcher.fail = True
    controller, rpc, sender = make_controller(patch_fn=patcher.patch)
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    await controller.handle_turn_event(
        {
            "payload": {
                "turn": {"id": "turn_1", "prompt": "跑测试", "status": "completed"}
            }
        }
    )

    cards = sent_cards(sender)
    assert len(cards) == 2  # running card + fallback report card
    assert "DeepCode 任务完成" in cards[-1]


# ------------------------------------------------------- reconcile after reconnect


@pytest.mark.asyncio
async def test_reconcile_reports_turns_settled_while_disconnected():
    """A tracked turn already terminal on the server gets its report card.

    The live ``turn.completed`` notification fired into a dead socket during
    the outage; reconcile must synthesize the settle instead of leaving the
    phone's running card stuck on "执行中" forever.
    """
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")
    rpc.turn_read = {
        "turn": {
            "id": "turn_1",
            "prompt": "跑测试",
            "status": "completed",
            "stopReason": "end_turn",
        },
        "items": [],
    }

    await controller.reconcile_tracked_turns()

    assert "turn_1" not in controller._tracked
    # running card (om_1) + a new report card: settle was synthesized
    assert any(
        "DeepCode 任务完成" in json.dumps(c, ensure_ascii=False)
        for c in sent_cards(sender)
    )


@pytest.mark.asyncio
async def test_reconcile_keeps_running_turns_tracked():
    """A turn still running on the server stays tracked for live reporting."""
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")
    cards_before = len(sent_cards(sender))
    rpc.turn_read = {"turn": {"id": "turn_1", "status": "running"}, "items": []}

    await controller.reconcile_tracked_turns()

    assert "turn_1" in controller._tracked
    assert len(sent_cards(sender)) == cards_before  # no spurious report


# ------------------------------------------------- RemoteController: session state


@pytest.mark.asyncio
async def test_session_state_persists_and_restores(tmp_path):
    state = tmp_path / "state.json"
    controller, rpc, sender = make_controller(state_file=str(state))
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    assert json.loads(state.read_text(encoding="utf-8"))["threadId"] == "thr_1"

    # a fresh controller (bridge restart) picks the pointer back up ...
    rpc2 = FakeRpc()
    rpc2.threads = [{"id": "thr_1", "title": "t", "status": "idle"}]
    sender2 = FakeSend()
    restored = RemoteController(
        make_settings(), request=rpc2.request, send=sender2.send, state_file=str(state)
    )
    assert restored._thread_id == "thr_1"
    # ... and validates it against thread/list
    assert await restored.restore_session() is True
    assert restored._thread_id == "thr_1"


@pytest.mark.asyncio
async def test_restore_session_drops_ghost_thread(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps({"projectId": None, "threadId": "thr_gone"}), encoding="utf-8"
    )
    rpc = FakeRpc()  # thread/list serves no threads
    controller = RemoteController(
        make_settings(),
        request=rpc.request,
        send=FakeSend().send,
        state_file=str(state),
    )
    assert controller._thread_id == "thr_gone"

    assert await controller.restore_session() is False
    assert controller._thread_id is None
    assert json.loads(state.read_text(encoding="utf-8"))["threadId"] is None


@pytest.mark.asyncio
async def test_restore_session_keeps_pointer_on_rpc_failure(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps({"projectId": "proj_1", "threadId": "thr_1"}), encoding="utf-8"
    )
    rpc = FakeRpc()
    rpc.fail = True
    controller = RemoteController(
        make_settings(),
        request=rpc.request,
        send=FakeSend().send,
        state_file=str(state),
    )

    assert await controller.restore_session() is False
    assert controller._thread_id == "thr_1"  # kept: a prompt surfaces real errors


@pytest.mark.asyncio
async def test_resume_command_switches_thread_and_saves(tmp_path):
    state = tmp_path / "state.json"
    controller, rpc, sender = make_controller(state_file=str(state))
    rpc.threads = [{"id": "thr_a", "title": "A"}, {"id": "thr_b", "title": "B"}]

    await controller.handle_message(open_id=ME, chat_id=CHAT, text="恢复会话 thr_b")

    assert controller._thread_id == "thr_b"
    assert json.loads(state.read_text(encoding="utf-8"))["threadId"] == "thr_b"
    assert any("已切换到会话 thr_b" in text for text in sender.texts())


@pytest.mark.asyncio
async def test_resume_ambiguous_prefix_is_rejected():
    controller, rpc, sender = make_controller()
    rpc.threads = [{"id": "thr_1"}, {"id": "thr_12"}]

    await controller.handle_message(open_id=ME, chat_id=CHAT, text="恢复会话 thr_1")

    assert any("前缀不唯一" in text for text in sender.texts())
    assert controller._thread_id is None


@pytest.mark.asyncio
async def test_resume_unknown_thread_is_reported():
    controller, rpc, sender = make_controller()

    await controller.handle_message(open_id=ME, chat_id=CHAT, text="恢复会话 nope")

    assert any("未找到会话 nope" in text for text in sender.texts())


@pytest.mark.asyncio
async def test_sessions_command_lists_recent_threads():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")  # thr_1
    rpc.threads = [
        {"id": "thr_1", "title": "当前", "status": "idle", "updatedAt": "2"},
        {"id": "thr_0", "title": "旧的", "status": "archived", "updatedAt": "1"},
    ]

    await controller.handle_message(open_id=ME, chat_id=CHAT, text="会话")

    text = sender.texts()[-1]
    assert "最近会话" in text
    assert "▶ thr_1" in text  # current thread is marked
    assert "· thr_0" in text
    assert text.index("thr_1") < text.index("thr_0")  # newest first


# ------------------------------------------------- RemoteController: status/report


@pytest.mark.asyncio
async def test_status_reports_thread_and_tracked_turn():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="状态")

    text = sender.texts()[-1]
    assert "工作区：" in text
    assert "thr_1" in text
    assert "跟踪中的任务：1 个" in text
    assert "▶ turn_1: 跑测试" in text


@pytest.mark.asyncio
async def test_help_lists_commands():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="帮助")

    text = sender.texts()[-1]
    assert "DeepCode 手机遥控" in text
    assert "新任务" in text
    assert "恢复会话" in text


@pytest.mark.asyncio
async def test_tracked_turn_event_reports_card():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")
    rpc.turn_read = {
        "turn": {"id": "turn_1", "status": "completed", "stopReason": "end_turn"},
        "items": [
            {
                "kind": "assistant_message",
                "payload": {
                    "text": "全部完成",
                    "phase": "final_answer",
                    "streaming": False,
                },
            }
        ],
    }
    await controller.handle_turn_event(
        {
            "payload": {
                "turn": {
                    "id": "turn_1",
                    "prompt": "跑测试",
                    "status": "completed",
                    "stopReason": "end_turn",
                }
            }
        }
    )

    receive_id_type, receive_id, msg_type, content = sender.sent[-1]
    assert (receive_id_type, receive_id) == ("chat_id", CHAT)
    assert msg_type == "interactive"
    assert "DeepCode 任务完成" in content
    assert "全部完成" in content
    assert controller._tracked == {}


@pytest.mark.asyncio
async def test_untracked_turn_event_stays_silent():
    controller, rpc, sender = make_controller()
    await controller.handle_turn_event({"payload": {"turn": {"id": "turn_other"}}})

    assert sender.sent == []
    assert rpc.methods() == []


@pytest.mark.asyncio
async def test_command_failure_is_reported_not_raised():
    controller, rpc, sender = make_controller()
    rpc.fail = True
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    assert sender.texts()[-1].startswith("❌ 执行失败")


# ----------------------------------------------------------- RemoteController glue


@pytest.mark.asyncio
async def test_reply_target_follows_last_command():
    controller, rpc, sender = make_controller()
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="帮助")
    await controller.handle_message(open_id=ME, chat_id="", text="帮助")

    assert sender.sent[0][:2] == ("chat_id", CHAT)
    assert sender.sent[1][:2] == ("open_id", ME)


# -------------------------------------------------------------- bridge glue


@pytest.mark.asyncio
async def test_on_message_drives_prompt_end_to_end():
    """_on_message -> RemoteController -> _rpc_request/_send_message seams."""
    bridge, rpc, feishu = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_message(message_event("跑测试"))
    await settle()

    assert "thread/start" in rpc.methods()
    assert "turn/start" in rpc.methods()
    assert any("DeepCode 执行中" in card for card in feishu_cards(feishu))


@pytest.mark.asyncio
async def test_on_message_strips_group_mention():
    bridge, rpc, feishu = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_message(message_event("@_user_1 帮助", chat_id=CHAT))
    await settle()

    assert any("DeepCode 手机遥控" in text for text in feishu_texts(feishu))


@pytest.mark.asyncio
async def test_on_message_ignores_unlisted_sender():
    bridge, rpc, feishu = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_message(message_event("跑测试", open_id=OTHER))
    await settle()

    assert rpc.methods() == []
    assert feishu.created == []


@pytest.mark.asyncio
async def test_on_message_ignores_non_text():
    bridge, rpc, feishu = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_message(message_event("", message_type="image", content="{}"))
    await settle()

    assert rpc.methods() == []
    assert feishu.created == []


@pytest.mark.asyncio
async def test_on_message_drops_malformed_content():
    bridge, rpc, feishu = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_message(message_event("", content="not json"))
    await settle()

    assert rpc.methods() == []
    assert feishu.created == []


@pytest.mark.asyncio
async def test_on_message_survives_garbage_event():
    bridge, rpc, feishu = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_message(None)
    bridge._on_message(SimpleNamespace())
    await settle()

    assert rpc.methods() == []
    assert feishu.created == []


# ------------------------------------------------- bridge glue: live + stop button


@pytest.mark.asyncio
async def test_on_notify_live_delta_patches_running_card():
    """item.delta on the RPC read thread -> throttled in-place card patch."""
    bridge, rpc, feishu = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()

    bridge._on_message(message_event("跑测试"))
    await settle()
    assert len(feishu.created) == 1  # the running card

    bridge._on_notify(
        {
            "jsonrpc": "2.0",
            "method": "item.delta",
            "params": {
                "turnId": "turn_1",
                "itemId": "item_1",
                "channel": "text",
                "delta": "流式输出",
            },
        }
    )
    await settle()

    assert len(feishu.patched) == 1
    request = feishu.patched[0]
    assert request.message_id == "om_1"
    assert "流式输出" in request.request_body.content


@pytest.mark.asyncio
async def test_on_notify_turn_completed_patches_running_card():
    """turn.completed patches the running card into the final report."""
    bridge, rpc, feishu = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()
    bridge._on_message(message_event("跑测试"))
    await settle()
    rpc.turn_read = {
        "turn": {"id": "turn_1", "status": "completed", "stopReason": "end_turn"},
        "items": [],
    }

    bridge._on_notify(
        {
            "method": "turn.completed",
            "params": {
                "turnId": "turn_1",
                "payload": {"turn": {"id": "turn_1", "status": "completed"}},
            },
        }
    )
    await settle()

    assert len(feishu.patched) == 1
    assert "DeepCode 任务完成" in feishu.patched[0].request_body.content
    assert len(feishu_cards(feishu)) == 1  # no second card was created


@pytest.mark.asyncio
async def test_on_card_action_interrupt_requests_turn_interrupt():
    bridge, rpc, feishu = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()
    bridge._on_message(message_event("跑测试"))
    await settle()

    bridge._on_card_action(card_event({"action": "interrupt", "turn_id": "turn_1"}))
    await settle()

    assert rpc.calls[-1] == (
        "turn/interrupt",
        {"threadId": "thr_1", "turnId": "turn_1"},
    )


@pytest.mark.asyncio
async def test_on_card_action_interrupt_requires_allowlist():
    bridge, rpc, feishu = make_bridge()
    bridge._loop = asyncio.get_running_loop()
    await bridge._connect_rpc()
    bridge._on_message(message_event("跑测试"))
    await settle()

    bridge._on_card_action(
        card_event({"action": "interrupt", "turn_id": "turn_1"}, open_id=OTHER)
    )
    await settle()

    assert all(method != "turn/interrupt" for method in rpc.methods())


# ------------------------------------------------------------- adapter contracts


@pytest.mark.asyncio
async def test_send_message_adapter_maps_arguments():
    bridge, rpc, feishu = make_bridge()
    await bridge._connect_rpc()

    message_id = await bridge._send_message(
        "chat_id", CHAT, "text", json.dumps({"text": "hi"}, ensure_ascii=False)
    )

    assert message_id == "om_1"
    request = feishu.created[0]
    assert request.receive_id_type == "chat_id"
    body = request.request_body
    assert body.receive_id == CHAT
    assert body.msg_type == "text"
    assert json.loads(body.content) == {"text": "hi"}


@pytest.mark.asyncio
async def test_send_message_adapter_raises_on_feishu_failure():
    bridge, rpc, feishu = make_bridge()
    await bridge._connect_rpc()
    feishu.fail_create = True

    with pytest.raises(RuntimeError, match="Feishu message create failed"):
        await bridge._send_message("chat_id", CHAT, "text", "{}")


@pytest.mark.asyncio
async def test_patch_card_json_raises_on_feishu_failure():
    bridge, rpc, feishu = make_bridge()
    await bridge._connect_rpc()
    feishu.fail_patch = True

    with pytest.raises(RuntimeError, match="Feishu card patch failed"):
        await bridge._patch_card_json("om_1", {"config": {}})


@pytest.mark.asyncio
async def test_rpc_request_passes_through():
    bridge, rpc, feishu = make_bridge()
    await bridge._connect_rpc()

    result = await bridge._rpc_request("thread/list", {"limit": 5})

    assert result == {"threads": []}
    assert rpc.calls[-1] == ("thread/list", {"limit": 5})
