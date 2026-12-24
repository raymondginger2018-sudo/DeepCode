"""Core of the Feishu approval bridge.

Runs as a **separate process** that:

1. connects to a running DeepCode app_server over its native RPC (``NativeRpcClient``,
   authenticated via ``ServiceFiles`` discovery + bearer token, starting the
   service when it is down);
2. listens for the ``approval.requested`` live notification, which carries the
   durable ``approval_view``, and sweeps for approvals missed while the bridge
   was down;
3. pushes an interactive Feishu card (allow once / allow session / deny) to the
   allowlisted ``open_id`` owners via the Feishu long-lived websocket (no public IP);
4. translates a card click into an ``approval/respond`` RPC — the durable SQLite
   transition is authoritative, so a phone decision is exactly as valid as a
   terminal one;
5. doubles as a phone remote control: allowlisted chat text drives DeepCode
   turns over the same RPC (``remote.py``) and every settled turn is reported
   back as a card;
6. self-heals a dead RPC connection: ``NOT_CONNECTED`` (raised only when the
   request provably never left the process) rebuilds the connection on the
   next request, and the reconnect reconciles whatever the outage missed —
   settled turns get their report cards, pending approvals get re-prompted.

Timeout policy (``FEISHU_APPROVER_TIMEOUT_ACTION``): an approval left
unanswered is auto-resolved after ``timeout_seconds`` (``0`` disables) —
``deny`` fails closed, ``approve_once``/``approve_session`` auto-默许 so an
unattended phone never stalls a running turn.  A *card delivery* failure
still denies immediately: infrastructure errors must not silently allow
risky operations through.  Clicks from users outside the ``open_id``
allowlist are ignored.  Cards carry only the opaque ``approval_id``.

``lark_oapi`` is imported lazily (it is slow to import) so this module stays
unit-testable with a mock connector.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app_server.errors import RpcError
from app_server.native_client import NativeRpcClient
from app_server.service_state import ServiceFiles
from core.persistence.database import default_database_path
from integrations.feishu_approver.config import BridgeSettings
from integrations.feishu_approver.diag import BridgeDiag

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "1.0"

# "automation" marks this as a machine client rather than a human session.
_CLIENT_INFO = {"name": "feishu-approver", "version": "1", "surface": "automation"}

DECISION_APPROVE_ONCE = "approved_once"
DECISION_APPROVE_SESSION = "approved_session"
DECISION_DENY = "denied"

# Card button ``value.action`` -> decision string accepted by approval/respond.
_ACTIONS: dict[str, str] = {
    "approve_once": DECISION_APPROVE_ONCE,
    "approve_session": DECISION_APPROVE_SESSION,
    "deny": DECISION_DENY,
}

_DECISION_LABELS = {
    DECISION_APPROVE_ONCE: "Approved once",
    DECISION_APPROVE_SESSION: "Approved for session",
    DECISION_DENY: "Denied",
}

# settings.timeout_action -> decision sent when nobody answers in time.
_TIMEOUT_DECISIONS: dict[str, str] = {
    "deny": DECISION_DENY,
    "approve_once": DECISION_APPROVE_ONCE,
    "approve_session": DECISION_APPROVE_SESSION,
}


def _new_rpc_client(
    files: ServiceFiles, notify: Callable[[dict], None]
) -> NativeRpcClient:
    """Factory seam so tests can inject a fake RPC client."""
    return NativeRpcClient(files, notify=notify)


def _patch_lark_card_frames(ws_client: Any) -> None:
    """Workaround for lark-oapi <=1.7.5 silently dropping CARD frames.

    The SDK's ``_handle_data_frame`` returns immediately on
    ``MessageType.CARD`` without dispatching to the handler or writing a
    response, so interactive card action callbacks get no reply and the
    Feishu client shows error 200340 ("出错了，请稍后重试").
    This patch routes CARD frames through ``_do_without_validation``
    exactly like EVENT frames, producing the response frame the client
    needs.  Non-CARD frames delegate to the original implementation.

    See https://github.com/larksuite/oapi-sdk-python/issues/126
    """
    import base64
    import http
    import time as _time

    from lark_oapi.core.const import UTF_8
    from lark_oapi.core.json import JSON
    from lark_oapi.core.log import logger as _sdk_logger
    from lark_oapi.ws.client import _get_by_key
    from lark_oapi.ws.const import (
        HEADER_BIZ_RT,
        HEADER_MESSAGE_ID,
        HEADER_SEQ,
        HEADER_SUM,
        HEADER_TRACE_ID,
        HEADER_TYPE,
    )
    from lark_oapi.ws.enum import MessageType
    from lark_oapi.ws.model import Response

    original = ws_client._handle_data_frame

    async def _patched(frame: Any) -> None:
        type_ = _get_by_key(frame.headers, HEADER_TYPE)
        if type_ != MessageType.CARD.value:
            await original(frame)
            return

        # CARD frame: replicate the SDK's EVENT dispatch path so the
        # registered handler runs and a response frame is written back.
        hs = frame.headers
        msg_id = _get_by_key(hs, HEADER_MESSAGE_ID)
        trace_id = _get_by_key(hs, HEADER_TRACE_ID)
        sum_ = _get_by_key(hs, HEADER_SUM)
        seq = _get_by_key(hs, HEADER_SEQ)

        pl = frame.payload
        if int(sum_) > 1:
            pl = ws_client._combine(msg_id, int(sum_), int(seq), pl)
            if pl is None:
                return

        resp = Response(code=http.HTTPStatus.OK)
        try:
            start = int(round(_time.time() * 1000))
            result = ws_client._event_handler._do_without_validation(pl)
            end = int(round(_time.time() * 1000))
            header = hs.add()
            header.key = HEADER_BIZ_RT
            header.value = str(end - start)
            if result is not None:
                resp.data = base64.b64encode(JSON.marshal(result).encode(UTF_8))
        except Exception as exc:
            _sdk_logger.error(
                "handle card frame failed, message_id: %s, trace_id: %s, err: %s",
                msg_id,
                trace_id,
                exc,
            )
            resp = Response(code=http.HTTPStatus.INTERNAL_SERVER_ERROR)

        frame.payload = JSON.marshal(resp).encode(UTF_8)
        await ws_client._write_message(frame.SerializeToString())

    ws_client._handle_data_frame = _patched


class ApprovalBridge:
    """Owns one RPC connection to app_server and one Feishu long connection."""

    def __init__(
        self,
        settings: BridgeSettings,
        *,
        client_factory: Callable[
            [ServiceFiles, Callable[[dict], None]], Any
        ] = _new_rpc_client,
    ):
        self.settings = settings
        self._client_factory = client_factory

        # approval_id -> {"approval": view, "messageId": str}.  Added when a
        # prompt card is sent, atomically taken on click/timeout/deny.
        self._pending: dict[str, dict[str, Any]] = {}
        self._pending_lock = threading.Lock()

        # Timers for timeout auto-resolution, keyed by approval_id.
        self._timers: dict[str, asyncio.TimerHandle] = {}

        # Bridges the Feishu callback thread (sync) onto the RPC event loop.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._rpc: Any = None
        # Serializes concurrent NOT_CONNECTED failures into one reconnect;
        # later waiters see the fresh client and just retry.
        self._rpc_lock = asyncio.Lock()
        database = (
            Path(settings.database_path).expanduser()
            if settings.database_path
            else default_database_path()
        )
        self._files = ServiceFiles(database)
        self._lark_client: Any = None  # lark.Client (sync, for im.v1.message.create)
        self._ws: Any = None  # lark.ws.Client
        self._stop = asyncio.Event()

        # In-process health counters for the phone /diag card (see diag.py).
        self.diag = BridgeDiag()

        # Phone -> DeepCode command channel (task prompts, interrupts, reports).
        from integrations.feishu_approver.remote import RemoteController

        # P1-1 Slow Path gate: built only when a non-off mode is configured so
        # the default (off) path stays byte-identical to pre-gate behavior.
        gate = None
        if settings.proactive_mode != "off":
            from integrations.feishu_approver.gate import make_gate

            gate = make_gate(model=settings.gate_model)
        # P1-3 progress watchdog: opt-in, log-only verdicts on long turns.
        watchdog_judge = None
        if settings.progress_watchdog:
            from integrations.feishu_approver.gate import make_progress_judge

            watchdog_judge = make_progress_judge(model=settings.gate_model)

        self._remote = RemoteController(
            settings,
            request=self._rpc_request,
            send=self._send_message,
            patch=self._patch_card_json,
            state_file=settings.state_file,
            diag=self.diag,
            gate=gate,
            watchdog_judge=watchdog_judge,
        )

    # ------------------------------------------------------------------ RPC

    async def _rpc_request(self, method: str, params: dict[str, Any]) -> Any:
        """RemoteController's RequestFn: one app_server RPC round-trip.

        Self-heals a dead connection: the client raises ``RpcError`` with
        ``stable_code="NOT_CONNECTED"`` only when the request provably never
        left this process, so reconnect + retry exactly once is safe.
        ``RESULT_UNKNOWN`` / application errors propagate untouched — the
        request may have been sent.
        """
        rpc = self._rpc
        if rpc is None:
            raise RuntimeError("Feishu bridge RPC client not started")
        try:
            return await rpc.request(method, params)
        except RpcError as exc:
            if exc.stable_code != "NOT_CONNECTED":
                raise
        logger.warning(
            "feishu-approver: connection dead (method=%s); reconnecting and retrying once",
            method,
        )
        self.diag.note_rpc("reconnecting")
        self.diag.event(f"rpc dead (method={method}), reconnecting")
        await self._reconnect_rpc(rpc)
        rpc = self._rpc
        if rpc is None:
            raise RuntimeError("Feishu bridge RPC client not started")
        return await rpc.request(method, params)  # single retry, no loop

    async def _reconnect_rpc(self, dead: Any) -> None:
        """Rebuild a dead connection; concurrent failures collapse to one rebuild.

        ``dead`` is the client the caller just failed on: identity comparison
        (not a health flag) tells us whether another waiter already replaced
        it while we queued on the lock.
        """
        async with self._rpc_lock:
            if self._rpc is not dead:
                return  # another waiter already rebuilt; just retry
            logger.warning("feishu-approver: app_server connection lost; reconnecting")
            self.diag.note_rpc_reconnect()
            if dead is not None:
                try:
                    await dead.close()
                except Exception:
                    logger.debug(
                        "feishu-approver: closing dead rpc raised", exc_info=True
                    )
            await self._connect_rpc()
        # Post-reconnect catch-up, outside the lock: reconcile tracked turns
        # that settled while disconnected and re-prompt pending approvals.
        # Both idempotent; the lock must stay free because the sweep issues
        # RPCs that could re-enter here (asyncio.Lock is not reentrant).
        try:
            await self._remote.reconcile_tracked_turns()
        except Exception:
            logger.warning(
                "feishu-approver: post-reconnect turn reconcile failed", exc_info=True
            )
        await self._sweep_pending()

    async def _send_message(
        self, receive_id_type: str, receive_id: str, msg_type: str, content: str
    ) -> str:
        """RemoteController's SendFn: create one Feishu message, return its id."""
        body = {
            "receive_id": receive_id,
            "msg_type": msg_type,
            "content": content,
        }
        return await asyncio.to_thread(self._create_message, receive_id_type, body)

    def _on_notify(self, message: dict[str, Any]) -> None:
        """Runs on the RPC read loop; must never raise."""
        try:
            method = message.get("method")
            params = message.get("params") or {}
            if method:
                self.diag.count(f"notify_{method}")
            if method == "approval.requested":
                approval = (params.get("payload") or {}).get("approval") or {}
                if approval.get("status") != "pending":
                    return
                self._schedule(self._handle_approval(approval, params))
                return
            if method in ("turn.completed", "turn.recovered"):
                # Terminal turn events: report the outcome to the phone.
                self._schedule(self._remote.handle_turn_event(params))
                return
            if method in (
                "item.delta",
                "item.created",
                "item.updated",
                "turn.started",
                "turn.queued",
            ):
                # Live progress for tracked turns: accumulation happens
                # synchronously on this read thread; only a throttled patch
                # coroutine crosses onto the loop.
                patch = self._remote.handle_live_event(method, params)
                if patch is not None:
                    self._schedule(patch)
        except Exception:
            logger.exception("feishu-approver: failed to handle notification")

    def _schedule(self, coro) -> None:
        if self._loop is None or self._loop.is_closed():
            coro.close()
            return
        asyncio.run_coroutine_threadsafe(coro, self._loop)

    async def _connect_rpc(self) -> None:
        """Connect (starting the service if needed); notify drives live events."""
        initialize = {"protocolVersion": PROTOCOL_VERSION, "clientInfo": _CLIENT_INFO}
        candidate = self._client_factory(self._files, self._on_notify)
        try:
            info = await candidate.connect(initialize, start=True)
        except BaseException:
            self._rpc = None
            close = getattr(candidate, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:
                    logger.debug(
                        "feishu-approver: failed candidate close raised",
                        exc_info=True,
                    )
            raise
        self._rpc = candidate
        logger.info(
            "feishu-approver: connected to app_server %s", info.get("serviceInfo")
        )
        self.diag.note_rpc("connected")
        self.diag.event("rpc connected")

    async def _respond(
        self, approval_id: str, decision: str, note: str | None = None
    ) -> bool:
        """Send approval/respond. Returns False if already resolved elsewhere."""
        params: dict[str, Any] = {"approvalId": approval_id, "decision": decision}
        if note:
            params["message"] = note
        try:
            await self._rpc_request("approval/respond", params)
            return True
        except Exception as exc:  # noqa: BLE001 - a lost race surfaces as an RPC error
            logger.info(
                "feishu-approver: respond %s for %s failed (likely already resolved): %s",
                decision,
                approval_id,
                exc,
            )
            return False

    # ------------------------------------------------------------- lifecycle

    async def run(self) -> None:
        """Run until cancelled: connect, sweep pending, then pump events."""
        self._loop = asyncio.get_running_loop()
        # Start Feishu first: once the RPC connection is up, approval.requested
        # can arrive at any moment, and a prompt must never race a missing
        # _lark_client (that would fail-closed deny a legitimate request).
        self._start_feishu()
        await self._connect_rpc()
        await self._remote.restore_session()
        await self._sweep_pending()
        try:
            await self._stop.wait()
        finally:
            await self._close()

    def stop(self) -> None:
        """Ask the bridge to shut down (thread-safe)."""
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop.set)

    async def _close(self) -> None:
        for timer in list(self._timers.values()):
            timer.cancel()
        self._timers.clear()
        if self._rpc is not None:
            try:
                await self._rpc.close()
            except Exception:
                logger.debug("feishu-approver: rpc close raised", exc_info=True)

    # ------------------------------------------------------------- sweeping

    async def _sweep_pending(self) -> None:
        """Recover approvals requested while the bridge was down."""
        try:
            threads = await self._rpc_request("thread/list", {})
            for thread in threads.get("threads", []):
                if thread.get("status") != "waiting":
                    continue
                turns = await self._rpc_request(
                    "turn/list", {"threadId": thread["id"], "state": "active"}
                )
                for turn in turns.get("turns", []):
                    snapshot = await self._rpc_request(
                        "turn/read", {"turnId": turn["id"]}
                    )
                    for approval in snapshot.get("approvals", []):
                        if approval.get("status") == "pending":
                            await self._handle_approval(approval, {})
        except Exception:
            logger.exception("feishu-approver: pending sweep failed")

    # ------------------------------------------------------------- approvals

    async def _handle_approval(
        self, approval: dict[str, Any], event: dict[str, Any]
    ) -> None:
        approval_id = str(approval.get("id") or "")
        if not approval_id:
            return
        with self._pending_lock:
            if approval_id in self._pending:
                self.diag.count("approval_duplicate")
                return  # already prompted (sweep + live event race)
            self._pending[approval_id] = {
                "approval": approval,
                "threadId": event.get("threadId") or approval.get("threadId"),
            }
        self.diag.count("approval_prompted")
        self.diag.event(f"approval prompted {approval_id}")
        try:
            await self._send_card(approval)
        except Exception:
            self.diag.count("approval_card_failed")
            self.diag.error(f"approval card failed {approval_id}")
            logger.exception("feishu-approver: failed to send card for %s", approval_id)
            with self._pending_lock:
                self._pending.pop(approval_id, None)
            # Fail closed so a cardless prompt does not hang the run.
            await self._respond(approval_id, DECISION_DENY, "card delivery failed")
            return
        self._arm_timeout(approval_id)

    def _arm_timeout(self, approval_id: str) -> None:
        """Auto-resolve via ``settings.timeout_action`` if nobody answers."""
        seconds = self.settings.timeout_seconds
        if seconds <= 0 or self._loop is None:
            return
        timer = self._loop.call_later(seconds, self._on_timeout, approval_id)
        with self._pending_lock:
            self._timers[approval_id] = timer

    def _take_pending(self, approval_id: str) -> dict[str, Any] | None:
        """Atomically pop a pending entry and cancel its timeout timer."""
        with self._pending_lock:
            entry = self._pending.pop(approval_id, None)
            timer = self._timers.pop(approval_id, None)
        if timer is not None:
            timer.cancel()
        return entry

    def _on_timeout(self, approval_id: str) -> None:
        """Runs on the event loop; apply the configured timeout action."""
        entry = self._take_pending(approval_id)
        if entry is None:
            return
        self.diag.count("timeout_auto")
        self.diag.event(f"approval timeout -> {self.settings.timeout_action}")
        message_ids = [str(item) for item in entry.get("messageIds") or [] if item]
        if not message_ids and entry.get("messageId"):
            message_ids = [str(entry.get("messageId"))]
        decision = _TIMEOUT_DECISIONS[self.settings.timeout_action]
        self._schedule(
            self._finish(
                approval_id,
                decision,
                "timeout",
                by="auto",
                message_ids=message_ids,
            )
        )

    async def _finish(
        self,
        approval_id: str,
        decision: str,
        note: str,
        *,
        by: str,
        message_id: str = "",
        message_ids: list[str] | None = None,
    ) -> bool:
        """Record a decision and (best-effort) patch the cards to show it."""
        ok = await self._respond(approval_id, decision, note)
        if ok:
            self.diag.count(f"decision_{decision}")
        logger.info(
            "feishu-approver: decision %s recorded for %s (ok=%s) by=%s",
            decision,
            approval_id,
            ok,
            by,
        )
        if ok:
            targets = message_ids or ([message_id] if message_id else [])
            for target in targets:
                try:
                    await self._patch_card(target, approval_id, decision, by)
                except Exception:
                    logger.debug(
                        "feishu-approver: card patch failed for %s", target, exc_info=True
                    )
        return ok

    async def _send_card(self, approval: dict[str, Any]) -> None:
        from integrations.feishu_approver.feishu_card import build_prompt_card

        card = build_prompt_card(
            approval,
            timeout_seconds=self.settings.timeout_seconds,
            timeout_action=self.settings.timeout_action,
        )
        receive_id_type = "chat_id" if self.settings.chat_ids else "open_id"
        targets = self.settings.chat_ids or self.settings.open_ids
        if not targets:
            raise RuntimeError("no Feishu recipients configured")
        content = json.dumps(card, ensure_ascii=False)
        message_ids: list[str] = []
        for target in targets:
            body = {
                "receive_id": target,
                "msg_type": "interactive",
                "content": content,
            }
            message_id = await asyncio.to_thread(
                self._create_message, receive_id_type, body
            )
            message_ids.append(message_id)
        with self._pending_lock:
            entry = self._pending.get(str(approval.get("id") or ""))
            if entry is not None:
                entry["messageId"] = message_ids[0] if message_ids else ""
                entry["messageIds"] = message_ids
        logger.info(
            "feishu-approver: prompt card sent approval=%s messages=%s",
            approval.get("id"),
            message_ids,
        )

    def _create_message(self, receive_id_type: str, body: dict[str, Any]) -> str:
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        if self._lark_client is None:
            raise RuntimeError("Feishu client not started")

        request_body = (
            CreateMessageRequestBody.builder()
            .receive_id(body["receive_id"])
            .msg_type(body["msg_type"])
            .content(body["content"])
            .build()
        )
        request = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(request_body)
            .build()
        )
        response = self._lark_client.im.v1.message.create(request)
        if not response.success():
            self.diag.count("send_fail")
            self.diag.error(f"send failed: {response.code} {response.msg}")
            raise RuntimeError(
                f"Feishu message create failed: {response.code} {response.msg}"
            )
        self.diag.count("send_ok")
        return str(getattr(response.data, "message_id", "") or "")

    async def _patch_card(
        self, message_id: str, approval_id: str, decision: str, by: str
    ) -> None:
        """Replace the prompt card with a resolved card (cosmetic, best-effort)."""
        from integrations.feishu_approver.feishu_card import build_resolved_card

        if not message_id:
            return
        card = build_resolved_card(approval_id, decision=decision, by=by)
        try:
            await self._patch_card_json(message_id, card)
        except Exception:
            logger.debug(
                "feishu-approver: patch failed for %s", approval_id, exc_info=True
            )

    async def _patch_card_json(self, message_id: str, card: dict[str, Any]) -> None:
        """Patch any interactive card in place; raise when Feishu rejects it.

        Used by the approval path (resolved card) and the remote controller        (live progress / final report on the running card).
        """
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        if not message_id:
            return
        body = (
            PatchMessageRequestBody.builder()
            .content(json.dumps(card, ensure_ascii=False))
            .build()
        )
        request = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(body)
            .build()
        )
        response = await asyncio.to_thread(
            self._lark_client.im.v1.message.patch, request
        )
        if not response.success():
            raise RuntimeError(
                f"Feishu card patch failed: {response.code} {response.msg}"
            )

    # ------------------------------------------------------------- feishu

    def _start_feishu(self) -> None:
        """Start the Feishu long connection and build the sync API client."""
        import lark_oapi as lark

        # Warm the sync IM API now: its first import costs seconds, and the
        # first approval prompt must not pay that latency while a tool waits.
        import lark_oapi.api.im.v1
        import lark_oapi.ws.client as lark_ws_client
        from lark_oapi.event.dispatcher_handler import EventDispatcherHandler

        # lark's ws client pins a module-level event loop at import time. We
        # import it from inside the bridge's running loop, so without this it
        # would capture *our* loop and the ws thread would die with
        # "This event loop is already running". Give it a loop of its own.
        lark_ws_client.loop = asyncio.new_event_loop()

        self._lark_client = (
            lark.Client.builder()
            .app_id(self.settings.app_id)
            .app_secret(self.settings.app_secret)
            .build()
        )
        handler = (
            EventDispatcherHandler.builder("", "")
            .register_p2_card_action_trigger(self._on_card_action)
            .register_p2_im_message_receive_v1(self._on_message)
            .build()
        )
        self._ws = lark.ws.Client(
            self.settings.app_id,
            self.settings.app_secret,
            event_handler=handler,
            log_level=lark.LogLevel.WARNING,
        )
        # Workaround: lark-oapi <=1.7.5 silently drops CARD frames, so
        # mobile card clicks time out with error 200340.  See issue #126.
        try:
            _patch_lark_card_frames(self._ws)
            logger.info("feishu-approver: CARD frame patch applied")
        except Exception:
            logger.warning(
                "feishu-approver: failed to patch CARD frame handling "
                "(mobile approvals may show error 200340)",
                exc_info=True,
            )

        def _run_ws() -> None:
            try:
                self._ws.start()
            except Exception as exc:  # record silent thread death (mode 49)
                self.diag.note_ws("dead", error=f"ws thread died: {exc}")
                logger.exception("feishu-approver: Feishu ws thread died")
            else:
                self.diag.note_ws("stopped", error="ws thread exited")

        self.diag.note_ws("starting")
        thread = threading.Thread(
            target=_run_ws, name="feishu-approver-ws", daemon=True
        )
        self.diag.note_ws("started")
        thread.start()
        logger.info("feishu-approver: Feishu long connection starting")

    def _on_message(self, event: Any) -> None:
        """Runs on the Feishu callback thread; must never raise.

        Allowlisted text messages become RemoteController commands on the
        bridge's loop; other senders and message types are dropped.
        """
        try:
            data = getattr(event, "event", event)
            message = getattr(data, "message", None)
            sender = getattr(data, "sender", None)
            if message is None or sender is None:
                return
            self.diag.count("msg_in")
            if str(getattr(message, "message_type", "") or "") != "text":
                self.diag.count("msg_dropped_nontext")
                return
            open_id = str(
                getattr(getattr(sender, "sender_id", None), "open_id", "") or ""
            )
            if open_id not in self.settings.open_ids:
                self.diag.count("msg_dropped_not_allowlisted")
                logger.info(
                    "feishu-approver: message from %s ignored (not allowlisted)",
                    open_id,
                )
                return
            content = str(getattr(message, "content", "") or "")
            try:
                text = str(json.loads(content).get("text") or "")
            except (ValueError, TypeError):
                text = ""
            # Group messages carry Feishu @-mention placeholders ("@_user_1");
            # commands must parse without them.
            text = " ".join(
                part for part in text.split() if not part.startswith("@_user_")
            ).strip()
            if not text:
                self.diag.count("msg_dropped_empty")
                return
            chat_id = str(getattr(message, "chat_id", "") or "")
            logger.info(
                "feishu-approver: message from=%s chat=%s text=%.80s",
                open_id,
                chat_id,
                text,
            )
            self._schedule(
                self._remote.handle_message(open_id=open_id, chat_id=chat_id, text=text)
            )
        except Exception:
            logger.exception("feishu-approver: failed to handle inbound message")

    def _on_card_action(self, event: Any) -> Any:
        """Runs on the Feishu callback thread; returns a toast within 3s."""
        data = getattr(event, "event", event)
        operator = getattr(data, "operator", None)
        action = getattr(data, "action", None)
        open_id = getattr(operator, "open_id", None) or ""
        value = getattr(action, "value", None) or {}
        approval_id = str(value.get("approval_id") or "")
        action_name = str(value.get("action") or "")

        if open_id not in self.settings.open_ids:
            return self._toast("error", "Not authorized to approve.")
        self.diag.count("card_click")
        if action_name == "interrupt":
            turn_id = str(value.get("turn_id") or "")
            logger.info("feishu-approver: stop button turn=%s by=%s", turn_id, open_id)
            self._schedule(self._remote.interrupt_turn(turn_id))
            return self._toast("success", "已请求中断。")
        decision = _ACTIONS.get(action_name)
        if decision is None or not approval_id:
            return self._toast("error", "Unknown action.")

        entry = self._take_pending(approval_id)
        if entry is None:
            return self._toast("warning", "Already resolved or unknown.")
        message_ids = [str(item) for item in entry.get("messageIds") or [] if item]
        if not message_ids and entry.get("messageId"):
            message_ids = [str(entry.get("messageId"))]
        logger.info(
            "feishu-approver: card click approval=%s action=%s by=%s",
            approval_id,
            action_name,
            open_id,
        )

        self._schedule(
            self._finish(
                approval_id,
                decision,
                f"feishu:{action_name}",
                by=open_id,
                message_ids=message_ids,
            )
        )
        return self._toast("success", f"{_DECISION_LABELS[decision]}.")

    @staticmethod
    def _toast(toast_type: str, content: str) -> Any:
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            P2CardActionTriggerResponse,
        )

        # construct.parse() requires a plain dict for object-typed fields; it
        # re-checks isinstance(dict) and raises UnmarshalException otherwise.
        return P2CardActionTriggerResponse(
            {"toast": {"type": toast_type, "content": content}}
        )
