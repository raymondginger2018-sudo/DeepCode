"""/diag diagnostics for the Feishu bridge.

Covers the three new pieces end to end without a live tenant or app_server:

* ``parse_command`` maps 诊断 //diag diag (and only exact matches) to the
  new command; lookalike prompts stay ordinary prompts.
* ``BridgeDiag`` counters/breadcrumbs/error ring are thread-safe, snapshot is
  a defensive copy, and ``format_duration`` renders phone-friendly uptimes.
* ``build_diag_card`` renders health + counters + events + errors, degrades
  on an empty snapshot, and only adds the remote section when text is given.
* ``RemoteController`` dispatches the command to an interactive card and
  counts it; the bridge wires its own ``BridgeDiag`` into the controller and
  flips ``rpcState`` on connect.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from integrations.feishu_approver.diag import BridgeDiag, format_duration
from integrations.feishu_approver.feishu_card import build_diag_card
from integrations.feishu_approver.remote import (
    COMMAND_DIAG,
    COMMAND_PROMPT,
    RemoteController,
    parse_command,
)
from tests.test_feishu_remote import FakeRpc, make_settings

ME = "ou_me"


# ------------------------------------------------------------------- parsing


def test_parse_command_recognizes_diag_spellings() -> None:
    for text in ("诊断", "/diag", "diag", " DIAG ", "Diag"):
        assert parse_command(text) == (COMMAND_DIAG, "")


def test_parse_command_keeps_lookalike_prompts_as_prompts() -> None:
    assert parse_command("诊断一下这个bug") == (COMMAND_PROMPT, "诊断一下这个bug")
    assert parse_command("/diagnostics") == (COMMAND_PROMPT, "/diagnostics")


# ---------------------------------------------------------------- BridgeDiag


def test_diag_counters_events_errors_and_snapshot_copy() -> None:
    diag = BridgeDiag()
    diag.count("send_ok")
    diag.count("send_ok")
    diag.count("send_fail")
    diag.event("rpc connected")
    diag.error("boom")
    diag.note_ws("started")
    diag.note_rpc("connected")
    diag.note_rpc_reconnect()

    snap = diag.snapshot()
    assert snap["pid"] > 0
    assert snap["counters"] == {"send_ok": 2, "send_fail": 1}
    assert snap["wsState"] == "started"
    assert snap["rpcState"] == "connected"
    assert snap["rpcReconnects"] == 1
    assert any("rpc connected" in line for line in snap["events"])
    assert any("boom" in line for line in snap["errors"])

    # Snapshot is a copy: mutating it must not touch the diag.
    snap["counters"]["send_ok"] = 99
    snap["events"].append("fake")
    fresh = diag.snapshot()
    assert fresh["counters"]["send_ok"] == 2
    assert not any(line == "fake" for line in fresh["events"])


def test_diag_ws_error_ring_keeps_evidence_after_state_overwrite() -> None:
    diag = BridgeDiag()
    diag.note_ws("dead", error="ws thread died: gone")
    diag.note_ws("starting")  # a later state must not erase the evidence
    snap = diag.snapshot()
    assert snap["wsState"] == "starting"
    assert any("ws thread died: gone" in line for line in snap["errors"])


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (57, "57s"),
        (725, "12m05s"),
        (3725, "01:02:05"),
        (90061, "1d01:01:01"),
    ],
)
def test_format_duration(seconds: float, expected: str) -> None:
    assert format_duration(seconds) == expected


# ----------------------------------------------------------------- card view


def _card_text(card: dict) -> str:
    return "\n".join(
        el["text"]["content"] for el in card["elements"] if el.get("tag") == "div"
    )


def test_build_diag_card_renders_health_sections() -> None:
    card = build_diag_card(
        {
            "pid": 4242,
            "uptimeText": "1m30s",
            "wsState": "started",
            "rpcState": "connected",
            "rpcReconnects": 3,
            "counters": {"send_ok": 7, "send_fail": 1},
            "events": ["10:00:00 rpc connected"],
            "errors": ["10:01:00 ws boom"],
        },
        remote_text="工作区：C:/x",
    )
    assert card["header"]["template"] == "teal"
    assert "桥诊断" in card["header"]["title"]["content"]
    text = _card_text(card)
    assert "pid 4242" in text
    assert "1m30s" in text
    assert "started" in text
    assert "connected" in text and "重连 3 次" in text
    assert "send_ok 7" in text and "send_fail 1" in text
    assert "10:00:00 rpc connected" in text
    assert "ws boom" in text
    assert "工作区：C:/x" in text


def test_build_diag_card_empty_snapshot_degrades_and_omits_remote() -> None:
    card = build_diag_card({}, remote_text="")
    text = _card_text(card)
    assert "pid ?" in text
    assert "（无）" in text  # counters and events placeholders
    assert "遥控状态" not in text


# ---------------------------------------------------------- controller wiring


class _FakeSend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str]] = []

    async def __call__(
        self, receive_id_type: str, receive_id: str, msg_type: str, content: str
    ) -> str:
        self.calls.append((receive_id_type, receive_id, msg_type, content))
        return "om_diag"


async def _no_request(method: str, params: dict) -> dict:
    raise AssertionError(f"/diag must not issue RPCs, got {method}")


@pytest.mark.asyncio
async def test_diag_command_sends_health_card_and_counts_it() -> None:
    diag = BridgeDiag()
    send = _FakeSend()
    controller = RemoteController(
        make_settings(), request=_no_request, send=send, diag=diag
    )

    await controller.handle_message(open_id=ME, chat_id="", text="/diag")

    assert len(send.calls) == 1
    receive_id_type, receive_id, msg_type, content = send.calls[0]
    assert (receive_id_type, receive_id) == ("open_id", ME)
    assert msg_type == "interactive"
    card = json.loads(content)
    assert "桥诊断" in card["header"]["title"]["content"]
    assert diag.snapshot()["counters"]["cmd_diag"] == 1


@pytest.mark.asyncio
async def test_diag_without_diag_instance_still_answers() -> None:
    send = _FakeSend()
    controller = RemoteController(make_settings(), request=_no_request, send=send)

    await controller.handle_message(open_id=ME, chat_id="", text="诊断")

    assert len(send.calls) == 1
    card = json.loads(send.calls[0][3])
    assert "pid ?" in _card_text(card)  # empty snapshot degrades, does not crash


# ----------------------------------------------------------- bridge wiring


def test_bridge_wires_diag_and_tracks_rpc_connect() -> None:
    from integrations.feishu_approver.bridge import ApprovalBridge

    bridge = ApprovalBridge(
        make_settings(), client_factory=lambda files, notify: FakeRpc()
    )
    assert bridge._remote._diag is bridge.diag

    asyncio.run(bridge._connect_rpc())

    snap = bridge.diag.snapshot()
    assert snap["rpcState"] == "connected"
    assert any("rpc connected" in line for line in snap["events"])
