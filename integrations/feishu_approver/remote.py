"""Phone -> DeepCode command channel (remote control) for the Feishu bridge.

Turns the approval bridge into a full remote control: an allowlisted user
sends text from Feishu, the controller drives a DeepCode thread over the
app_server RPC (``thread/start`` + ``turn/start``/``turn/enqueue``), risk
operations surface as approval cards through the existing bridge path, and
every settled turn is reported back to the phone as a card that asks for the
next step — the reply text *is* the next step.

Session model (persistent thread + ``新任务``):

* plain text          -> one Turn on the current thread (queued when busy)
* ``新任务 …``        -> start a fresh thread, then run the rest as the first Turn
* ``中断``/``停止``   -> ``turn/interrupt`` the most recent Turn
* ``状态``            -> report the tracked turns / thread
* ``会话``            -> list recent threads (resume targets)
* ``恢复会话 <ID>``   -> switch the current thread back to a listed one
* ``帮助``            -> usage

Live progress: while a tracked turn runs, ``item.delta`` / ``item.created`` /
``item.updated`` / ``turn.started`` / ``turn.queued`` notifications are
accumulated by :meth:`RemoteController.handle_live_event` (fast, sync, called
on the RPC read thread) and flushed into the turn's running card at most once
per ``LIVE_PATCH_INTERVAL`` seconds; the settle event patches that same card
in place into the final report card.

Threading: the Feishu ws callback thread hands messages to
:meth:`RemoteController.handle_message` via the bridge's loop scheduler; live
events arrive on the RPC read thread and only touch per-turn state under
``_live_lock``; the controller is otherwise plain ``async`` and only speaks to
injected callables (``request`` = app_server RPC, ``send`` = Feishu message
create, ``patch`` = Feishu card update), so it stays unit-testable without
lark_oapi or a live service.

Attention budget (P0-2, from the DeepSeek Super-agent study): free-text
prompts pass the Slow Path gate in ``gate.py`` before they may drive a turn
(act only when the message asks for work); explicit commands bypass it, and
the default ``off`` mode leaves pre-gate behavior byte-identical.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

from core.domain.common import new_id
from integrations.feishu_approver.config import BridgeSettings
from integrations.feishu_approver.feishu_card import (
    LIVE_ACTIVITY_KINDS,
    build_diag_card,
    build_report_card,
    build_running_card,
)

logger = logging.getLogger(__name__)

# Injected callables, kept as narrow protocols so tests can fake them.
RequestFn = Callable[[str, dict[str, Any]], Awaitable[Any]]
SendFn = Callable[[str, str, str, str], Awaitable[str]]
PatchFn = Callable[[str, dict[str, Any]], Awaitable[None]]

COMMAND_NEW = "new"
COMMAND_INTERRUPT = "interrupt"
COMMAND_STATUS = "status"
COMMAND_HELP = "help"
COMMAND_PROMPT = "prompt"
COMMAND_SESSIONS = "sessions"
COMMAND_RESUME = "resume"
COMMAND_DIAG = "diag"

# Minimum seconds between live-card patches for one turn.  Feishu caps card
# update frequency per app; 2.5s keeps a phone-sized progress view fresh
# without risking throttled patches during token streaming.
LIVE_PATCH_INTERVAL = 2.5

# The live card shows at most this many activity lines (oldest dropped first).
LIVE_ACTIVITY_LINES = 8

# Item status -> phone-friendly glyph for the live activity feed.
_STATUS_ICONS: dict[str, str] = {
    "in_progress": "▶",
    "completed": "✓",
    "failed": "✗",
    "queued": "⏳",
    "cancelled": "⊗",
}

_HELP_TEXT = (
    "DeepCode 手机遥控：\n"
    "· 直接发送任务描述 → 在当前会话执行（可连续对话）\n"
    "· 「新任务 任务描述」→ 开新会话执行\n"
    "· 「会话」→ 列出最近会话；「恢复会话 <ID>」→ 切回旧会话继续\n"
    "· 「中断」→ 停止当前执行（执行卡上也有停止按钮）\n"
    "· 「状态」→ 查看当前会话状态\n"
    "· 「诊断」(或 /diag) → 桥运行状态：连接/计数/最近事件/最近错误\n"
    "执行中会实时刷新进度卡片；遇到风险操作发审批卡片；完成后卡片原地更新为汇报。"
)


def parse_command(text: str) -> tuple[str, str]:
    """Map inbound chat text to ``(command, argument)``."""
    stripped = text.strip()
    if not stripped:
        return COMMAND_HELP, ""
    for prefix in ("新任务", "/new"):
        if stripped.startswith(prefix):
            return COMMAND_NEW, stripped[len(prefix) :].strip()
    for prefix in ("恢复会话", "/resume"):
        if stripped.startswith(prefix):
            return COMMAND_RESUME, stripped[len(prefix) :].strip()
    lowered = stripped.lower()
    if lowered in ("中断", "停止", "/stop", "stop"):
        return COMMAND_INTERRUPT, ""
    if lowered in ("状态", "/status", "status"):
        return COMMAND_STATUS, ""
    if lowered in ("诊断", "/diag", "diag"):
        return COMMAND_DIAG, ""
    if lowered in ("会话", "/sessions", "sessions"):
        return COMMAND_SESSIONS, ""
    if lowered in ("帮助", "help", "/help", "?", "？"):
        return COMMAND_HELP, ""
    return COMMAND_PROMPT, stripped


def final_answer(items: list[dict[str, Any]]) -> str:
    """Best final-assistant text from a ``turn/read`` item list."""
    fallback = ""
    for item in reversed(items):
        if item.get("kind") != "assistant_message":
            continue
        payload = item.get("payload") or {}
        text = str(payload.get("text") or "").strip()
        if not text:
            continue
        if payload.get("phase") == "final_answer" and not payload.get("streaming"):
            return text
        fallback = fallback or text
    if fallback:
        return fallback
    summaries = [
        str(item.get("summary") or "").strip()
        for item in items[-5:]
        if str(item.get("summary") or "").strip()
    ]
    return "\n".join(summaries)


def stats_line(turn: dict[str, Any], items: list[dict[str, Any]]) -> str:
    """One-line activity summary for the report card footer."""
    counts: dict[str, int] = {}
    for item in items:
        kind = str(item.get("kind") or "")
        if kind in LIVE_ACTIVITY_KINDS:
            counts[kind] = counts.get(kind, 0) + 1
    parts = [f"{kind}×{n}" for kind, n in counts.items()]
    status = str(turn.get("status") or "unknown")
    stop = str(turn.get("stopReason") or "").strip()
    tail = f"状态 {status}" + (f" · {stop}" if stop else "")
    return (" · ".join(parts) + " · " if parts else "") + tail


class _LiveState:
    """Accumulated live progress for one running turn.

    Guarded by ``RemoteController._live_lock``; mutated from the RPC read
    thread (event accumulation) and the event loop (flush bookkeeping).
    """

    def __init__(self, turn_id: str, prompt: str, message_id: str) -> None:
        self.turn_id = turn_id
        self.prompt = prompt
        self.message_id = message_id
        self.text_tail = ""  # last ~1.5k chars of streamed assistant text
        self.activities: dict[str, str] = {}  # item_id -> rendered line
        self.counts: dict[str, int] = {}  # kind -> created count
        self.status = "running"
        self.started = time.monotonic()
        self.last_patch = 0.0
        self.patching = False


class RemoteController:
    """Drives one persistent DeepCode thread from chat commands.

    ``reply`` (``receive_id_type``, ``receive_id``) points at the chat that
    issued the latest command; reports follow it so the conversation stays in
    one place.  It is refreshed on every :meth:`handle_message`.
    """

    def __init__(
        self,
        settings: BridgeSettings,
        *,
        request: RequestFn,
        send: SendFn,
        patch: PatchFn | None = None,
        workspace: str | None = None,
        state_file: str | None = None,
        diag: Any | None = None,
        gate: Callable[[str], Awaitable[Any]] | None = None,
        watchdog_judge: Callable[[str, str], Awaitable[Any]] | None = None,
    ) -> None:
        self.settings = settings
        self._request = request
        self._send = send
        self._patch = patch
        self._diag = diag  # optional BridgeDiag (bridge passes the real one)
        # P1-1 Slow Path gate (None == mode off, pre-gate behavior) and P1-3
        # progress watchdog (None == disabled); both built by the bridge only
        # when the matching env flag enables them.
        self._gate = gate
        self._watchdog_judge = watchdog_judge
        self._workspace = os.path.abspath(
            workspace or settings.remote_workspace or os.getcwd()
        )
        self._project_id: str | None = None
        self._thread_id: str | None = None
        self._active_turn_id: str | None = None
        self._tracked: dict[str, str] = {}  # turn_id -> prompt (membership test)
        self._reply: tuple[str, str] = self._default_reply()

        # Live-progress cards, keyed by tracked turn_id.  Persisted thread
        # state is only read/written when ``state_file`` is configured (the
        # bridge passes the real path; bare unit tests stay hermetic).
        self._live_lock = threading.Lock()
        self._live: dict[str, _LiveState] = {}
        self._state_file = state_file or None
        self._load_state()

    # ------------------------------------------------------------ chat entry

    async def handle_message(self, *, open_id: str, chat_id: str, text: str) -> None:
        """Run one chat command. Never raises: failures are reported to chat."""
        self._reply = ("chat_id", chat_id) if chat_id else ("open_id", open_id or "")
        command, argument = parse_command(text)
        if self._diag is not None:
            self._diag.count(f"cmd_{command}")
        logger.info(
            "feishu-remote: command=%s from=%s text=%.80s", command, open_id, text
        )
        try:
            if command == COMMAND_HELP:
                await self._send_text(_HELP_TEXT)
            elif command == COMMAND_STATUS:
                await self._send_text(self._status_text())
            elif command == COMMAND_DIAG:
                await self._diag_card()
            elif command == COMMAND_INTERRUPT:
                await self._interrupt()
            elif command == COMMAND_NEW:
                await self._new_task(argument)
            elif command == COMMAND_SESSIONS:
                await self._list_sessions()
            elif command == COMMAND_RESUME:
                await self._resume_session(argument)
            else:
                # P1-1 Slow Path: only free-text prompts consult the gate;
                # explicit parsed commands (新任务/中断/状态/...) bypass it 100%.
                if await self._gate_allows(argument):
                    await self._submit_prompt(argument)
        except Exception as exc:  # noqa: BLE001 - report, never crash the ws loop
            logger.exception("feishu-remote: command failed")
            await self._safe_text(f"❌ 执行失败：{exc}")

    async def _gate_allows(self, prompt: str) -> bool:
        """P1-1 semantic Slow Path: does this free text drive a turn?

        ``gate=None`` (mode off) -> always True, pre-gate behavior byte for
        byte. Fail-open: any gate exception -> True (a broken gate must not
        brick the channel). observe mode: verdict logged as would-skip but the
        turn still starts (shadow). auto mode: a skip verdict suppresses the
        turn — log only, no chat reply.
        """
        if self._gate is None or self.settings.proactive_mode == "off":
            return True
        try:
            verdict = await self._gate(prompt)
        except Exception:
            logger.warning("feishu-remote: gate failed, failing open", exc_info=True)
            return True
        drive = bool(getattr(verdict, "drive", True))
        reason = str(getattr(verdict, "reason", ""))
        if drive:
            if self._diag is not None:
                self._diag.count("gate_accept")
            return True
        if self.settings.proactive_mode == "observe":
            if self._diag is not None:
                self._diag.count("gate_would_skip")
            logger.info(
                "feishu-remote: gate would-skip (observe, still driving): %s", reason
            )
            return True
        if self._diag is not None:
            self._diag.count("gate_skip")
        logger.info("feishu-remote: gate skipped turn (auto): %s", reason)
        return False

    async def handle_turn_event(self, event: dict[str, Any]) -> None:
        """Report a settled turn. Called from the RPC notify path; never raises."""
        try:
            payload = event.get("payload") or {}
            turn = payload.get("turn") or {}
            turn_id = str(turn.get("id") or event.get("turnId") or "")
            if not turn_id or turn_id not in self._tracked:
                return  # turns driven by other clients stay silent
            self._tracked.pop(turn_id, None)
            if self._active_turn_id == turn_id:
                self._active_turn_id = None
            prompt = str(turn.get("prompt") or "")
            items: list[dict[str, Any]] = []
            try:
                snapshot = await self._request("turn/read", {"turnId": turn_id})
                turn = snapshot.get("turn") or turn
                items = snapshot.get("items") or []
            except Exception:  # noqa: BLE001 - fall back to the event payload
                logger.warning(
                    "feishu-remote: turn/read failed for %s, reporting event only",
                    turn_id,
                    exc_info=True,
                )
            answer = final_answer(items)
            card = build_report_card(
                turn,
                prompt=prompt or str(turn.get("prompt") or ""),
                answer=answer,
                stats=stats_line(turn, items),
            )
            with self._live_lock:
                live = self._live.pop(turn_id, None)
            elapsed = time.monotonic() - live.started if live is not None else None
            if live is not None and live.message_id and self._patch is not None:
                # Patch the running card in place: one card per turn, from
                # "执行中" straight to the final report.
                try:
                    await self._patch(live.message_id, card)
                    logger.info(
                        "feishu-remote: reported turn=%s (patched running card)",
                        turn_id,
                    )
                    self._maybe_watchdog(turn_id, prompt, answer, elapsed)
                    return
                except Exception:
                    logger.warning(
                        "feishu-remote: report patch failed for %s, sending new card",
                        turn_id,
                        exc_info=True,
                    )
            await self._send_card(card)
            logger.info("feishu-remote: reported turn=%s", turn_id)
            self._maybe_watchdog(turn_id, prompt, answer, elapsed)
        except Exception:
            logger.exception("feishu-remote: failed to report turn")

    def _maybe_watchdog(
        self,
        turn_id: str,
        prompt: str,
        answer: str,
        elapsed: float | None,
    ) -> None:
        """P1-3: schedule a post-turn "substantive progress" verdict.

        Only for turns longer than ``settings.watchdog_min_seconds`` and only
        when the bridge injected a judge (``FEISHU_PROGRESS_WATCHDOG`` on).
        Log-only: the verdict lands in the log, never in chat, never blocks.
        """
        if self._watchdog_judge is None or not prompt:
            return
        if elapsed is None or elapsed < self.settings.watchdog_min_seconds:
            return
        asyncio.create_task(self._watchdog_verdict(turn_id, prompt, answer, elapsed))

    async def _watchdog_verdict(
        self, turn_id: str, prompt: str, answer: str, elapsed: float
    ) -> None:
        """Run the lightweight judge; failures degrade to a log line."""
        try:
            verdict = await self._watchdog_judge(prompt, answer)
        except Exception:
            logger.warning(
                "feishu-remote: watchdog judge failed for %s", turn_id, exc_info=True
            )
            return
        if isinstance(verdict, dict):
            substantive = verdict.get("substantive")
            note = str(verdict.get("note") or "")
        else:
            substantive, note = None, str(verdict or "")
        logger.info(
            "feishu-remote: watchdog turn=%s elapsed=%.0fs substantive=%s note=%.200s",
            turn_id,
            elapsed,
            substantive,
            note,
        )

    # ------------------------------------------------------------ live feed

    def handle_live_event(
        self, method: str, params: dict[str, Any]
    ) -> Coroutine[Any, Any, None] | None:
        """Accumulate one live progress event; return a patch coroutine when due.

        Called on the RPC read thread: must be fast and never raise.  Only
        tracked turns are followed; the returned coroutine (if any) patches
        the running card and is scheduled by the bridge onto the event loop.
        """
        try:
            turn_id = str(params.get("turnId") or "")
            if not turn_id:
                return None
            with self._live_lock:
                live = self._live.get(turn_id)
                if live is None:
                    return None  # not a turn whose card we own
                if method == "item.delta":
                    if str(params.get("channel") or "") != "text":
                        return None  # reasoning/redacted channels stay off-card
                    delta = str(params.get("delta") or "")
                    if delta:
                        live.text_tail = (live.text_tail + delta)[-1500:]
                elif method in ("item.created", "item.updated"):
                    item = (params.get("payload") or {}).get("item") or {}
                    kind = str(item.get("kind") or "")
                    if kind not in LIVE_ACTIVITY_KINDS:
                        return None
                    item_id = str(item.get("id") or params.get("itemId") or "")
                    status = str(item.get("status") or "")
                    icon = _STATUS_ICONS.get(status, "·")
                    summary = str(item.get("summary") or kind)
                    key = item_id or f"x{len(live.activities)}"
                    if key not in live.activities:
                        live.counts[kind] = live.counts.get(kind, 0) + 1
                    live.activities[key] = f"{icon} {summary[:80]}"
                    while len(live.activities) > LIVE_ACTIVITY_LINES:
                        live.activities.pop(next(iter(live.activities)))
                elif method == "turn.queued":
                    live.status = "queued"
                elif method == "turn.started":
                    live.status = "running"
                else:
                    return None
                if live.patching:
                    return None
                if time.monotonic() - live.last_patch < LIVE_PATCH_INTERVAL:
                    return None  # throttled; a later event or the settle flush lands it
                live.patching = True
            return self._flush_live(turn_id)
        except Exception:
            logger.debug("feishu-remote: live event failed", exc_info=True)
            return None

    async def _flush_live(self, turn_id: str) -> None:
        """Rebuild the running card from accumulated state and patch it."""
        if self._patch is None:
            return
        with self._live_lock:
            live = self._live.get(turn_id)
            if live is None:
                return
            counts = " · ".join(f"{kind}×{n}" for kind, n in live.counts.items())
            stats = (counts + " · " if counts else "") + f"状态 {live.status}"
            card = build_running_card(
                live.prompt,
                turn_id=turn_id,
                activities=list(live.activities.values()),
                text_preview=live.text_tail,
                stats=stats,
                elapsed_seconds=time.monotonic() - live.started,
            )
            message_id = live.message_id
        try:
            await self._patch(message_id, card)
        except Exception:
            logger.debug("feishu-remote: running card patch failed", exc_info=True)
        finally:
            with self._live_lock:
                live = self._live.get(turn_id)
                if live is not None:
                    live.last_patch = time.monotonic()
                    live.patching = False

    async def interrupt_turn(self, turn_id: str) -> None:
        """``turn/interrupt`` one tracked turn (stop button or 中断 command)."""
        if not turn_id:
            turn_id = self._active_turn_id or ""
        if not self._thread_id or not turn_id or turn_id not in self._tracked:
            await self._safe_text("当前没有正在执行的任务。")
            return
        result = await self._request(
            "turn/interrupt",
            {"threadId": self._thread_id, "turnId": turn_id},
        )
        accepted = bool(result.get("accepted"))
        await self._safe_text(
            "⏹ 已请求中断。" if accepted else "中断未被接受（任务可能刚完成）。"
        )

    # ------------------------------------------------------------- commands

    async def _submit_prompt(self, prompt: str) -> None:
        if not prompt:
            await self._send_text("请发送任务描述，或发「帮助」查看用法。")
            return
        if self._thread_id is None:
            await self._new_thread(prompt[:40])
        # ``messageId`` is mandatory: turn/start and turn/enqueue are keyed
        # methods (KEYED_METHODS in app_server/protocol/retry.py) and the
        # dispatcher rejects a missing/empty one ("messageId must be a
        # string"). One id per submission, reused by the enqueue fallback —
        # the InteractiveTurnRouter contract: "the same client message ID is
        # reused throughout so a transport retry cannot duplicate work".
        params = {
            "threadId": self._thread_id,
            "prompt": prompt,
            "messageId": new_id("tinp"),
        }
        try:
            snapshot = await self._request("turn/start", params)
        except Exception:  # noqa: BLE001 - busy thread: queue behind the active turn
            logger.info("feishu-remote: turn/start failed, falling back to enqueue")
            snapshot = await self._request("turn/enqueue", params)
        turn = snapshot.get("turn") or {}
        turn_id = str(turn.get("id") or "")
        if turn_id:
            self._tracked[turn_id] = prompt
            self._active_turn_id = turn_id
        await self._start_running_card(turn_id, prompt)

    async def _start_running_card(self, turn_id: str, prompt: str) -> None:
        """Send the live progress card; fall back to plain text if it fails."""
        try:
            message_id = await self._post(
                "interactive",
                json.dumps(
                    build_running_card(prompt, turn_id=turn_id or "?"),
                    ensure_ascii=False,
                ),
            )
        except Exception:
            logger.warning(
                "feishu-remote: running card send failed, falling back to text",
                exc_info=True,
            )
            await self._send_text(
                f"🚀 已开始执行（turn {turn_id or '?'}）\n指令：{prompt[:200]}\n"
                "需要审批或执行完成时会立即通知你。"
            )
            return
        if turn_id:
            with self._live_lock:
                self._live[turn_id] = _LiveState(turn_id, prompt, message_id)

    async def _new_task(self, argument: str) -> None:
        await self._new_thread(argument[:40] or "手机远程会话")
        if argument:
            await self._submit_prompt(argument)
        else:
            await self._send_text("🆕 新会话已就绪，请发送任务描述。")

    async def _interrupt(self) -> None:
        await self.interrupt_turn("")

    async def _list_sessions(self) -> None:
        result = await self._request("thread/list", {})
        threads = list(result.get("threads") or [])
        threads.sort(key=lambda t: str(t.get("updatedAt") or ""), reverse=True)
        if not threads:
            await self._send_text("还没有历史会话；直接发任务描述会自动创建。")
            return
        lines = ["最近会话（发「恢复会话 <ID>」切回旧会话）："]
        for thread in threads[:10]:
            thread_id = str(thread.get("id") or "")
            title = str(thread.get("title") or "").strip() or "（无标题）"
            status = str(thread.get("status") or "")
            marker = "▶" if thread_id == self._thread_id else "·"
            lines.append(f"{marker} {thread_id} · {title[:40]} · {status}")
        await self._send_text("\n".join(lines))

    async def _resume_session(self, argument: str) -> None:
        wanted = argument.strip()
        if not wanted:
            await self._send_text("用法：「恢复会话 <会话ID>」；发「会话」查看列表。")
            return
        result = await self._request("thread/list", {})
        matches = [
            thread
            for thread in result.get("threads") or []
            if str(thread.get("id") or "").startswith(wanted)
        ]
        if not matches:
            await self._send_text(f"未找到会话 {wanted}；发「会话」查看可恢复列表。")
            return
        if len(matches) > 1:
            await self._send_text("ID 前缀不唯一，请发完整会话 ID（见「会话」）。")
            return
        thread = matches[0]
        self._thread_id = str(thread.get("id") or "")
        self._save_state()
        title = str(thread.get("title") or "").strip() or "（无标题）"
        await self._send_text(
            f"✅ 已切换到会话 {self._thread_id}\n标题：{title}\n直接发消息即可继续。"
        )

    def _status_text(self) -> str:
        lines = [
            f"工作区：{self._workspace}",
            f"会话线程：{self._thread_id or '（未创建）'}",
            f"跟踪中的任务：{len(self._tracked)} 个",
        ]
        for turn_id, prompt in self._tracked.items():
            marker = "▶" if turn_id == self._active_turn_id else "·"
            lines.append(f"{marker} {turn_id}: {prompt[:60]}")
        return "\n".join(lines)

    async def _diag_card(self) -> None:
        """Send the bridge-health card (「诊断」/ /diag). Never raises."""
        snapshot = self._diag.snapshot() if self._diag is not None else {}
        card = build_diag_card(snapshot, remote_text=self._status_text())
        try:
            await self._send_card(card)
        except Exception:  # report, never crash the ws loop
            logger.warning("feishu-remote: diag card send failed", exc_info=True)
            await self._safe_text(
                "🩺 诊断卡发送失败；请查看桥日志 logs/feishu-approver.log。"
            )

    # ------------------------------------------------------------- plumbing

    async def _new_thread(self, title: str) -> str:
        project_id = await self._ensure_project()
        result = await self._request(
            "thread/start",
            {
                "projectId": project_id,
                "title": title or "手机远程会话",
                "workspacePath": self._workspace,
            },
        )
        thread = result.get("thread") or {}
        self._thread_id = str(thread.get("id") or "")
        self._active_turn_id = None
        self._save_state()
        logger.info("feishu-remote: new thread=%s", self._thread_id)
        return self._thread_id

    async def restore_session(self) -> bool:
        """Validate the persisted thread against ``thread/list`` on startup.

        Drops the persisted pointer (and rewrites the state file) when the
        thread no longer exists, so a fresh bridge starts a fresh thread on
        the next prompt instead of failing against a ghost id.
        """
        if not self._thread_id:
            return False
        try:
            result = await self._request("thread/list", {})
            ids = {str(t.get("id") or "") for t in result.get("threads") or []}
            if self._thread_id in ids:
                logger.info("feishu-remote: restored thread=%s", self._thread_id)
                return True
        except Exception:
            # RPC hiccup: keep the pointer; a prompt will surface real errors.
            logger.warning("feishu-remote: session restore check failed", exc_info=True)
            return False
        logger.info(
            "feishu-remote: persisted thread=%s gone, starting fresh", self._thread_id
        )
        self._thread_id = None
        self._save_state()
        return False

    # Mirrors core.domain.turn.TurnStatus.is_terminal (completed / failed /
    # interrupted): the statuses at which a turn is definitively settled.
    _TERMINAL_TURN_STATUSES = frozenset({"completed", "failed", "interrupted"})

    async def reconcile_tracked_turns(self) -> None:
        """Report tracked turns that settled while the connection was down.

        The bridge calls this right after an RPC reconnect: any tracked turn
        already terminal on the server will never get its live notification
        (it fired into the dead socket), so synthesize the settle event here.
        Still-running turns stay tracked and resume live reporting.
        Idempotent: ``handle_turn_event`` pops the turn from ``_tracked``.
        """
        for turn_id in list(self._tracked):
            try:
                snapshot = await self._request("turn/read", {"turnId": turn_id})
            except Exception:
                logger.warning(
                    "feishu-remote: reconcile read failed for %s",
                    turn_id,
                    exc_info=True,
                )
                continue
            turn = snapshot.get("turn") or {}
            if str(turn.get("status") or "") in self._TERMINAL_TURN_STATUSES:
                await self.handle_turn_event(
                    {"turnId": turn_id, "payload": {"turn": turn}}
                )

    async def _ensure_project(self) -> str:
        if self._project_id:
            return self._project_id
        result = await self._request("project/list", {})
        target = _canonical(self._workspace)
        for project in result.get("projects") or []:
            if _canonical(str(project.get("canonicalPath") or "")) == target:
                self._project_id = str(project.get("id") or "")
                return self._project_id
        added = await self._request(
            "project/add",
            {"path": self._workspace, "displayName": "手机遥控工作区"},
        )
        self._project_id = str((added.get("project") or {}).get("id") or "")
        return self._project_id

    # ---------------------------------------------------- session persistence

    def _load_state(self) -> None:
        if not self._state_file:
            return
        try:
            data = json.loads(Path(self._state_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self._project_id = str(data.get("projectId") or "") or None
        self._thread_id = str(data.get("threadId") or "") or None

    def _save_state(self) -> None:
        if not self._state_file:
            return
        try:
            Path(self._state_file).write_text(
                json.dumps(
                    {"projectId": self._project_id, "threadId": self._thread_id},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            logger.warning(
                "feishu-remote: failed to persist session state", exc_info=True
            )

    def _default_reply(self) -> tuple[str, str]:
        if self.settings.chat_ids:
            return ("chat_id", self.settings.chat_ids[0])
        return ("open_id", self.settings.open_ids[0])

    async def _post(self, msg_type: str, content: str) -> str:
        receive_id_type, receive_id = self._reply
        return await self._send(receive_id_type, receive_id, msg_type, content)

    async def _send_text(self, text: str) -> None:
        await self._post("text", json.dumps({"text": text}, ensure_ascii=False))

    async def _safe_text(self, text: str) -> None:
        try:
            await self._send_text(text)
        except Exception:  # noqa: BLE001 - best-effort error echo
            logger.warning("feishu-remote: failed to send error text", exc_info=True)

    async def _send_card(self, card: dict[str, Any]) -> None:
        await self._post("interactive", json.dumps(card, ensure_ascii=False))


def _canonical(path: str) -> str:
    """Case-insensitive canonical comparison for Windows paths."""
    return os.path.normcase(os.path.normpath(path)) if path else ""
