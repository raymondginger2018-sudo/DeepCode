"""Shared service harness and controllable Agent session for transport tests."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import queue
import threading
from typing import Any

from aiohttp.test_utils import TestClient, TestServer

from app_server.host import ServiceHost
from app_server.service import ControlServer
from app_server.service_state import ServiceRecord
from core.application.application import DeepCodeApplication
from core.events import AgentMessage, Event, TaskComplete, TurnStarted


@asynccontextmanager
async def control_server(
    tmp_path, *, database_name="state.sqlite3", **application_options
):
    application = await asyncio.to_thread(
        DeepCodeApplication.open, tmp_path / database_name, **application_options
    )
    host = ServiceHost(application)
    host.start()
    control = ControlServer(
        host,
        ServiceRecord("a" * 32, str(application.database.path), os.getpid(), 1),
        "b" * 64,
    )
    client = TestClient(TestServer(control.application()))
    try:
        await client.start_server()
        control.record = replace(control.record, port=client.server.port)
        yield control, client
    finally:
        control.interrupt.set()
        await client.close()
        await asyncio.to_thread(host.close)


_PIPE_LINES: dict[int, "queue.Queue[bytes | None]"] = {}


def _pipe_queue(reader) -> "queue.Queue[bytes | None]":
    """Lines from ``reader`` on a queue fed by one daemon thread.

    ``select()`` cannot watch pipes on Windows (only sockets), so tests that
    waited there use this instead. The pump swallows the closed-stream error
    at teardown: the test closes the pipe under it, which is not a failure.
    """
    lines = _PIPE_LINES.get(id(reader))
    if lines is not None:
        return lines
    lines = queue.Queue()
    # Read through a duplicate descriptor: the test closes its own reader at
    # teardown, and on Windows closing a file object while another thread is
    # blocked in readline() on it waits for that read, which never ends.
    pump_source = os.fdopen(os.dup(reader.fileno()), "rb", buffering=0)

    def _pump() -> None:
        try:
            while True:
                line = pump_source.readline()
                if not line:
                    break
                lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)
            pump_source.close()

    threading.Thread(target=_pump, daemon=True).start()
    _PIPE_LINES[id(reader)] = lines
    return lines


def read_pipe_message(reader, *, timeout: float = 5.0) -> dict[str, Any]:
    """One JSON message from an App Server pipe, within ``timeout`` seconds."""
    try:
        line = _pipe_queue(reader).get(timeout=timeout)
    except queue.Empty:
        raise AssertionError("timed out waiting for App Server output") from None
    assert line, "App Server output closed"
    return json.loads(line)


def auth(control):
    return {
        "Authorization": "Bearer " + "b" * 64,
        "X-DeepCode-Instance": control.record.instance_id,
    }


def body(method, params=None):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


class PausedFactory:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def create(self, *, workspace, model, approval_callback):
        owner = self

        class Session:
            def load_history(self, _history):
                pass

            async def run_stream(self, _op):
                yield Event("start", TurnStarted())
                owner.started.set()
                while not owner.release.is_set():
                    await asyncio.sleep(0.01)
                Path(workspace, "completed.txt").write_text(
                    "completed after disconnect"
                )
                yield Event("message", AgentMessage("finished"))
                yield Event("done", TaskComplete("finished", "completed"))
                owner.finished.set()

            async def aclose(self):
                pass

        return Session()
