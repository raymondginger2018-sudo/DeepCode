"""Typed Chrome DevTools Protocol client (loopback-only).

The entitlement matrix reserved ``browser.cdp``; this module makes it real.
It discovers a local DevTools endpoint (``http://127.0.0.1:9222/json/version``)
and speaks JSON-RPC over WebSocket with id correlation, per-command timeouts
and typed helpers for the operations extensions actually need: navigate,
evaluate, screenshot and document/accessibility reads. Connections to
non-loopback hosts are refused unless ``allow_remote=True`` (kept explicit for
remote debugging tunnels an operator deliberately chose).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx


class CdpError(RuntimeError):
    """A DevTools protocol operation failed."""


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    clean = host.strip("[]").lower()
    return clean in {"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"}


@dataclass(frozen=True, slots=True)
class CdpTarget:
    id: str
    title: str
    url: str
    web_socket_debugger_url: str
    type: str = "page"


def _validate_ws_url(url: str, *, allow_remote: bool) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"ws", "wss"}:
        raise CdpError(f"unsupported CDP WebSocket scheme: {parts.scheme!r}")
    if not allow_remote and not _is_loopback(parts.hostname):
        raise CdpError(
            f"refusing non-loopback CDP endpoint {parts.hostname!r}; "
            "pass allow_remote=True to opt in"
        )
    return url


async def discover(
    base_url: str | None = None,
    *,
    allow_remote: bool = False,
    timeout: float = 5.0,
) -> list[CdpTarget]:
    """List debug targets from a local DevTools HTTP endpoint."""
    base = (
        base_url
        or os.environ.get("DEEPCODE_CDP_URL", "").strip()
        or "http://127.0.0.1:9222"
    ).rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"}:
        raise CdpError(f"unsupported CDP discovery scheme: {parsed.scheme!r}")
    if not allow_remote and not _is_loopback(parsed.hostname):
        raise CdpError(
            f"refusing non-loopback CDP discovery host {parsed.hostname!r}"
        )
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
            response = await client.get(f"{base}/json/list")
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise CdpError(f"CDP discovery failed: {exc}") from exc
    targets: list[CdpTarget] = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            ws = str(item.get("webSocketDebuggerUrl") or "")
            if not ws:
                continue
            targets.append(
                CdpTarget(
                    id=str(item.get("id") or ""),
                    title=str(item.get("title") or ""),
                    url=str(item.get("url") or ""),
                    web_socket_debugger_url=_validate_ws_url(
                        ws, allow_remote=allow_remote
                    ),
                    type=str(item.get("type") or "page"),
                )
            )
    return targets


class CdpClient:
    """One WebSocket connection with correlated JSON-RPC commands."""

    def __init__(
        self,
        ws_url: str | None = None,
        *,
        base_url: str | None = None,
        allow_remote: bool = False,
        timeout: float = 15.0,
    ) -> None:
        self._ws_url = ws_url
        self._base_url = base_url
        self._allow_remote = allow_remote
        self._timeout = float(timeout)
        self._ws: Any | None = None
        self._reader: asyncio.Task[None] | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._events: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self.closed = False

    async def connect(self) -> CdpClient:
        if self._ws is not None and not self.closed:
            return self
        ws_url = self._ws_url
        if not ws_url:
            targets = await discover(
                self._base_url,
                allow_remote=self._allow_remote,
                timeout=min(self._timeout, 10.0),
            )
            if not targets:
                raise CdpError("no CDP debug targets found")
            ws_url = targets[0].web_socket_debugger_url
        ws_url = _validate_ws_url(ws_url, allow_remote=self._allow_remote)
        try:
            from websockets.asyncio.client import connect
        except ImportError:  # pragma: no cover - older websockets
            from websockets import connect  # type: ignore
        self._ws = await connect(
            ws_url,
            max_size=16 * 1024 * 1024,
            open_timeout=self._timeout,
            close_timeout=2,
        )
        self.closed = False
        self._reader = asyncio.create_task(
            self._read_loop(), name="deepcode-cdp-reader"
        )
        return self

    async def _read_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                try:
                    message = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message:
                    future = self._pending.pop(int(message["id"]), None)
                    if future is not None and not future.done():
                        future.set_result(message)
                else:
                    self._events.append(message)
                    if len(self._events) > 256:
                        del self._events[: len(self._events) - 256]
        except Exception as exc:  # noqa: BLE001 - surface to pending callers
            self.closed = True
            error = CdpError(f"CDP connection closed: {exc}")
            for future in tuple(self._pending.values()):
                if not future.done():
                    future.set_exception(error)
            self._pending.clear()

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if self._ws is None or self.closed:
            await self.connect()
        assert self._ws is not None
        async with self._lock:
            self._next_id += 1
            request_id = self._next_id
            future: asyncio.Future[dict[str, Any]] = (
                asyncio.get_running_loop().create_future()
            )
            self._pending[request_id] = future
            payload: dict[str, Any] = {"id": request_id, "method": method}
            if params:
                payload["params"] = params
            try:
                await self._ws.send(json.dumps(payload, ensure_ascii=False))
                timeout_s = self._timeout if timeout is None else float(timeout)
                message = await asyncio.wait_for(future, timeout=timeout_s)
            except TimeoutError as exc:
                self._pending.pop(request_id, None)
                raise CdpError(f"CDP command {method} timed out") from exc
            except CdpError:
                self._pending.pop(request_id, None)
                raise
            except Exception as exc:  # noqa: BLE001
                self._pending.pop(request_id, None)
                raise CdpError(f"CDP command {method} failed: {exc}") from exc
        if "error" in message:
            error = message["error"]
            detail = error.get("message") if isinstance(error, dict) else str(error)
            raise CdpError(f"CDP command {method} failed: {detail}")
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    async def enable_page(self) -> dict[str, Any]:
        return await self.send("Page.enable")

    async def navigate(self, url: str, *, wait_for_load: bool = True) -> dict[str, Any]:
        result = await self.send("Page.navigate", {"url": url})
        if wait_for_load:
            try:
                await self.wait_for_event("Page.loadEventFired", timeout=10.0)
            except CdpError:
                pass
        return result

    async def wait_for_event(self, method: str, *, timeout: float = 10.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            for index, event in enumerate(self._events):
                if event.get("method") == method:
                    return self._events.pop(index)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise CdpError(f"CDP event {method} timed out")
            await asyncio.sleep(min(0.05, remaining))

    async def evaluate(
        self,
        expression: str,
        *,
        await_promise: bool = True,
        return_by_value: bool = True,
    ) -> Any:
        result = await self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": return_by_value,
            },
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            text = details.get("text") if isinstance(details, dict) else str(details)
            raise CdpError(f"CDP evaluation failed: {text}")
        remote = result.get("result") if isinstance(result.get("result"), dict) else {}
        return remote.get("value")

    async def get_document(self) -> dict[str, Any]:
        result = await self.send("DOM.getDocument", {"depth": 1})
        root = result.get("root")
        return root if isinstance(root, dict) else {}

    async def capture_screenshot(
        self,
        path: str | Path | None = None,
        *,
        full_page: bool = False,
    ) -> bytes:
        params: dict[str, Any] = {"format": "png"}
        if full_page:
            params["captureBeyondViewport"] = True
        result = await self.send("Page.captureScreenshot", params)
        data = result.get("data")
        if not isinstance(data, str) or not data:
            raise CdpError("CDP screenshot returned no data")
        raw = base64.b64decode(data)
        if path is not None:
            target = Path(path).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        return raw

    async def close(self) -> None:
        self.closed = True
        reader = self._reader
        self._reader = None
        ws = self._ws
        self._ws = None
        if reader is not None and not reader.done():
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001 - close is best effort
                pass
        for future in tuple(self._pending.values()):
            if not future.done():
                future.cancel()
        self._pending.clear()

    async def __aenter__(self) -> CdpClient:
        return await self.connect()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


__all__ = ["CdpClient", "CdpError", "CdpTarget", "discover"]
