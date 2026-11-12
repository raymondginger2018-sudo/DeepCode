"""Regression tests for the feishu_approver P0-1/P1-1/P1-3 additions.

Covers the three Super-agent borrowings (see
``.deepcode/skills/paper-radar/2026-10-20-superagent-study.md``):

* P0-1  ``FEISHU_PROACTIVE_MODE`` / ``FEISHU_GATE_MODEL`` /
        ``FEISHU_PROGRESS_WATCHDOG`` / ``FEISHU_WATCHDOG_MIN_SECONDS``
        coercion in :mod:`integrations.feishu_approver.config`
        (default ``off`` / flash model / watchdog disabled).
* P1-1  the Slow Path gate (:mod:`integrations.feishu_approver.gate`):
        hermetic verdict parsing via an injected ``post`` seam, fail-open
        behavior (broken gate never bricks the channel), and the
        off/observe/auto semantics wired into ``RemoteController`` —
        explicit commands bypass the gate 100%.
* P1-3  the post-turn progress watchdog: log-only, fires only above
        ``watchdog_min_seconds``, a judge failure degrades to a log line.

All tests are hermetic: no HTTP (fake ``post``), no Feishu tenant (fakes
imported from ``tests.test_feishu_remote``).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from integrations.feishu_approver.config import load_settings
from integrations.feishu_approver.diag import BridgeDiag
from integrations.feishu_approver.gate import (
    GateVerdict,
    make_gate,
    make_progress_judge,
)
from integrations.feishu_approver.remote import RemoteController
from tests.test_feishu_remote import (
    CHAT,
    ME,
    FakeRpc,
    FakeSend,
    make_settings,
)

# ------------------------------------------------------------- env fixtures


def _env(**over: str) -> dict[str, str]:
    """Minimal valid bridge env plus per-test overrides."""
    env = {
        "FEISHU_APP_ID": "cli_test",
        "FEISHU_APP_SECRET": "secret",
        "FEISHU_OPEN_IDS": ME,
    }
    env.update(over)
    return env


# --------------------------------------------------------------- config P0-1


def test_config_defaults_keep_pre_gate_behavior():
    settings = load_settings(_env())
    assert settings.proactive_mode == "off"
    assert settings.gate_model == "deepseek-v4-flash"
    assert settings.progress_watchdog is False
    assert settings.watchdog_min_seconds == 120


def test_config_proactive_mode_parses_case_insensitively():
    assert (
        load_settings(_env(FEISHU_PROACTIVE_MODE="observe")).proactive_mode == "observe"
    )
    assert load_settings(_env(FEISHU_PROACTIVE_MODE="AUTO")).proactive_mode == "auto"
    assert load_settings(_env(FEISHU_PROACTIVE_MODE=" off ")).proactive_mode == "off"


def test_config_proactive_mode_rejects_unknown():
    with pytest.raises(ValueError, match="FEISHU_PROACTIVE_MODE"):
        load_settings(_env(FEISHU_PROACTIVE_MODE="yes"))


def test_config_watchdog_flag_coercion():
    assert load_settings(_env(FEISHU_PROGRESS_WATCHDOG="1")).progress_watchdog is True
    assert (
        load_settings(_env(FEISHU_PROGRESS_WATCHDOG="true")).progress_watchdog is True
    )
    assert load_settings(_env(FEISHU_PROGRESS_WATCHDOG="0")).progress_watchdog is False
    assert (
        load_settings(_env(FEISHU_PROGRESS_WATCHDOG="off")).progress_watchdog is False
    )
    with pytest.raises(ValueError, match="boolean"):
        load_settings(_env(FEISHU_PROGRESS_WATCHDOG="maybe"))


def test_config_watchdog_seconds_coercion():
    assert (
        load_settings(_env(FEISHU_WATCHDOG_MIN_SECONDS="30")).watchdog_min_seconds == 30
    )
    assert (
        load_settings(_env(FEISHU_WATCHDOG_MIN_SECONDS="0")).watchdog_min_seconds == 0
    )
    with pytest.raises(ValueError, match="FEISHU_WATCHDOG_MIN_SECONDS"):
        load_settings(_env(FEISHU_WATCHDOG_MIN_SECONDS="-1"))
    with pytest.raises(ValueError, match="FEISHU_WATCHDOG_MIN_SECONDS"):
        load_settings(_env(FEISHU_WATCHDOG_MIN_SECONDS="abc"))


def test_config_gate_model_override():
    assert (
        load_settings(_env(FEISHU_GATE_MODEL="deepseek-v4-pro")).gate_model
        == "deepseek-v4-pro"
    )


# ------------------------------------------------------- gate unit (hermetic)


def chat_post(content: str, capture: list | None = None):
    """Fake chat-completions ``post`` returning ``content`` as the answer."""

    async def post(url, headers, body, timeout):
        if capture is not None:
            capture.append({"url": url, "headers": headers, "body": body})
        return {"choices": [{"message": {"content": content}}]}

    return post


@pytest.fixture()
def api_key(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")


@pytest.mark.asyncio
async def test_gate_parses_drive_verdict(api_key):
    gate = make_gate(post=chat_post('{"drive": false, "reason": "chatter"}'))
    verdict = await gate("嗯")
    assert verdict == GateVerdict(drive=False, reason="chatter")


@pytest.mark.asyncio
async def test_gate_strips_code_fences(api_key):
    gate = make_gate(post=chat_post('```json\n{"drive": true, "reason": "task"}\n```'))
    verdict = await gate("跑测试")
    assert verdict.drive is True and verdict.reason == "task"


@pytest.mark.asyncio
async def test_gate_request_shape_uses_flash_model(api_key):
    capture: list = []
    gate = make_gate(post=chat_post('{"drive": true, "reason": "x"}', capture))
    await gate("hello")
    request = capture[0]
    assert request["body"]["model"] == "deepseek-v4-flash"
    assert request["body"]["temperature"] == 0.0
    assert request["headers"]["Authorization"] == "Bearer sk-test"
    roles = [m["role"] for m in request["body"]["messages"]]
    assert roles == ["system", "user"]


@pytest.mark.asyncio
async def test_gate_fails_open_when_post_raises(api_key):
    async def boom(url, headers, body, timeout):
        raise RuntimeError("network down")

    gate = make_gate(post=boom)
    verdict = await gate("跑测试")
    assert verdict.drive is True  # fail-open
    assert verdict.reason.startswith("fail-open")


@pytest.mark.asyncio
async def test_gate_fails_open_without_api_key(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    gate = make_gate(post=chat_post('{"drive": false, "reason": "x"}'))
    verdict = await gate("跑测试")
    assert verdict.drive is True
    assert verdict.reason.startswith("fail-open")


@pytest.mark.asyncio
async def test_gate_fails_open_on_garbage_output(api_key):
    gate = make_gate(post=chat_post("not json at all"))
    verdict = await gate("跑测试")
    assert verdict.drive is True
    assert verdict.reason.startswith("fail-open")


@pytest.mark.asyncio
async def test_progress_judge_returns_verdict(api_key):
    judge = make_progress_judge(
        post=chat_post('{"substantive": false, "note": "只输出了寒暄"}')
    )
    verdict = await judge("修 bug", "我不知道呢")
    assert verdict == {"substantive": False, "note": "只输出了寒暄"}


@pytest.mark.asyncio
async def test_progress_judge_fails_open(api_key):
    async def boom(url, headers, body, timeout):
        raise RuntimeError("network down")

    judge = make_progress_judge(post=boom)
    verdict = await judge("修 bug", "done")
    assert verdict["substantive"] is True  # log-only + fail-open
    assert "fail-open" in str(verdict["note"])


# -------------------------------------------- controller gate semantics P1-1


class GateSpy:
    """Callable gate recording every consultation."""

    def __init__(self, verdict=None, *, raise_exc: Exception | None = None):
        self.verdict = verdict
        self.raise_exc = raise_exc
        self.calls: list[str] = []

    async def __call__(self, text: str) -> GateVerdict:
        self.calls.append(text)
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.verdict


class JudgeSpy:
    """Callable watchdog judge recording every (prompt, answer) pair."""

    def __init__(self, *, raise_exc: Exception | None = None):
        self.raise_exc = raise_exc
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, prompt: str, answer: str) -> dict:
        self.calls.append((prompt, answer))
        if self.raise_exc is not None:
            raise self.raise_exc
        return {"substantive": True, "note": "ok"}


def make_gated_controller(
    *, mode: str, gate, judge=None, watchdog_min: int = 120
) -> tuple[RemoteController, FakeRpc, FakeSend, BridgeDiag]:
    settings = replace(
        make_settings(),
        proactive_mode=mode,
        watchdog_min_seconds=watchdog_min,
    )
    rpc = FakeRpc()
    sender = FakeSend()
    diag = BridgeDiag()
    controller = RemoteController(
        settings,
        request=rpc.request,
        send=sender.send,
        diag=diag,
        gate=gate,
        watchdog_judge=judge,
    )
    return controller, rpc, sender, diag


async def drain():
    """Let scheduled watchdog tasks run."""
    await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_mode_off_never_consults_injected_gate():
    gate = GateSpy(GateVerdict(drive=False, reason="unused"))
    controller, rpc, sender, _diag = make_gated_controller(mode="off", gate=gate)

    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    assert gate.calls == []  # gate not consulted at all
    assert "turn/start" in rpc.methods()  # pre-gate behavior intact


@pytest.mark.asyncio
async def test_observe_mode_logs_but_still_drives():
    gate = GateSpy(GateVerdict(drive=False, reason="looks like chatter"))
    controller, rpc, _sender, diag = make_gated_controller(mode="observe", gate=gate)

    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    assert gate.calls == ["跑测试"]
    assert "turn/start" in rpc.methods()  # shadow mode: still drives
    assert diag.snapshot()["counters"].get("gate_would_skip") == 1


@pytest.mark.asyncio
async def test_auto_mode_suppresses_skipped_turn():
    gate = GateSpy(GateVerdict(drive=False, reason="纯表情"))
    controller, rpc, sender, diag = make_gated_controller(mode="auto", gate=gate)

    await controller.handle_message(open_id=ME, chat_id=CHAT, text="[微笑]")

    assert gate.calls == ["[微笑]"]
    assert "turn/start" not in rpc.methods()
    assert sender.sent == []  # log only, no chat reply
    assert diag.snapshot()["counters"].get("gate_skip") == 1


@pytest.mark.asyncio
async def test_auto_mode_drive_starts_turn():
    gate = GateSpy(GateVerdict(drive=True, reason="任务指令"))
    controller, rpc, _sender, diag = make_gated_controller(mode="auto", gate=gate)

    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    assert "turn/start" in rpc.methods()
    assert diag.snapshot()["counters"].get("gate_accept") == 1


@pytest.mark.asyncio
async def test_auto_mode_gate_exception_fails_open():
    gate = GateSpy(raise_exc=RuntimeError("llm down"))
    controller, rpc, _sender, _diag = make_gated_controller(mode="auto", gate=gate)

    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")

    assert "turn/start" in rpc.methods()  # broken gate must not brick the channel


@pytest.mark.asyncio
async def test_explicit_command_bypasses_gate():
    gate = GateSpy(raise_exc=AssertionError("gate must not run for commands"))
    controller, rpc, sender, _diag = make_gated_controller(mode="auto", gate=gate)

    await controller.handle_message(open_id=ME, chat_id=CHAT, text="状态")

    assert gate.calls == []
    assert "turn/start" not in rpc.methods()
    assert sender.texts()  # status reply still sent


# ------------------------------------------------- progress watchdog P1-3


TURN_READ = {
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


async def run_turn(controller: RemoteController, rpc: FakeRpc) -> None:
    rpc.turn_read = TURN_READ
    await controller.handle_message(open_id=ME, chat_id=CHAT, text="跑测试")
    await controller.handle_turn_event(
        {
            "payload": {
                "turn": {"id": "turn_1", "prompt": "跑测试", "status": "completed"}
            }
        }
    )


@pytest.mark.asyncio
async def test_watchdog_skipped_for_short_turn():
    judge = JudgeSpy()
    controller, rpc, _sender, _diag = make_gated_controller(
        mode="off", gate=None, judge=judge, watchdog_min=120
    )

    await run_turn(controller, rpc)
    await drain()

    assert judge.calls == []  # elapsed ~0s < 120s threshold


@pytest.mark.asyncio
async def test_watchdog_fires_for_long_turn():
    judge = JudgeSpy()
    controller, rpc, _sender, _diag = make_gated_controller(
        mode="off", gate=None, judge=judge, watchdog_min=0
    )

    await run_turn(controller, rpc)
    await drain()

    assert judge.calls == [("跑测试", "全部完成")]


@pytest.mark.asyncio
async def test_watchdog_disabled_without_judge():
    controller, rpc, _sender, _diag = make_gated_controller(mode="off", gate=None)

    await run_turn(controller, rpc)  # no judge injected -> no task, no error
    await drain()


@pytest.mark.asyncio
async def test_watchdog_judge_failure_is_swallowed():
    judge = JudgeSpy(raise_exc=RuntimeError("judge down"))
    controller, rpc, sender, _diag = make_gated_controller(
        mode="off", gate=None, judge=judge, watchdog_min=0
    )

    await run_turn(controller, rpc)
    await drain()

    assert judge.calls == [("跑测试", "全部完成")]
    # the turn report was still delivered despite the judge blowing up
    assert "DeepCode 任务完成" in json.dumps(
        [json.loads(c) for _t, _r, mt, c in sender.sent if mt == "interactive"],
        ensure_ascii=False,
    )
