"""Ctrl+B promotion: a running foreground bash command becomes a background shell."""

from __future__ import annotations

import asyncio
import importlib
import sys
import time

import pytest

from core.agent_runtime.processes import start_process_group
from core.application.process_service import (
    PROCESS_UPDATED,
    ProcessService,
)
from core.harness.tools.background import BackgroundShell, BackgroundShells

from core.harness.tools.shell import BashTool


class FakeHandle:
    def __init__(self, timeout: float) -> None:
        self.deadline = time.monotonic() + timeout
        self.wake = asyncio.Event()
        self.background_event = asyncio.Event()
        self.background_requested = False
        self.chunks: list[str] = []
        self.finished: list[tuple[int | None, bool]] = []

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def output(self, text: str) -> None:
        self.chunks.append(text)

    def finish(self, exit_code: int | None, *, timed_out: bool) -> None:
        self.finished.append((exit_code, timed_out))

    def extend(self, seconds: float) -> None:
        self.deadline += seconds
        self.wake.set()

    def request_background(self) -> None:
        self.background_requested = True
        self.background_event.set()


class FakeObserver:
    def __init__(self) -> None:
        self.handle: FakeHandle | None = None

    def __call__(self, _pid: int, _command: str, timeout: float) -> FakeHandle:
        self.handle = FakeHandle(timeout)
        return self.handle


async def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("condition not met before the deadline")
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_adopt_takes_over_a_running_process_and_keeps_output(tmp_path):
    shells = BackgroundShells(str(tmp_path))
    script = (
        "import sys, time;"
        "time.sleep(0.1);"
        "print('after-adopt', flush=True);"
        "time.sleep(0.2);"
        "print('done', flush=True)"
    )
    proc = await start_process_group(
        sys.executable,
        "-c",
        script,
        cwd=str(tmp_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        shell = await shells.adopt(
            command="python script",
            process=proc,
            wrapped=None,
            prefix="buffered-before-adopt\n",
        )
        assert shell.id in {item.id for item in shells.list()}
        await _wait_until(lambda: shell.exit_code is not None)
        text, _ = await shells.read_output(shell)
        assert "buffered-before-adopt" in text
        assert "after-adopt" in text
        assert "done" in text
        assert shell.exit_code == 0
    finally:
        if proc.returncode is None:
            await shells.kill(shell)


@pytest.mark.asyncio
async def test_read_output_chunks_without_dropping_middle_bytes(tmp_path):
    shells = BackgroundShells(str(tmp_path))
    log = tmp_path / "big.log"
    payload = "x" + ("€" * 12_000)
    log.write_text(payload, encoding="utf-8")

    shell = BackgroundShell(
        id="bash-big",
        command="big",
        process=None,  # type: ignore[arg-type]
        log_path=log,
        exit_code=0,
    )

    collected: list[str] = []
    hint = "\n... [output truncated; read again for the remainder]"
    for _ in range(20):
        text, _ = await shells.read_output(shell)
        if text.endswith(hint):
            text = text[: -len(hint)]
        collected.append(text)
        if shell.read_offset >= log.stat().st_size:
            break
    else:  # pragma: no cover
        raise AssertionError("read_output never reached the end of the log")

    assert "".join(collected) == payload


@pytest.mark.asyncio
async def test_adopt_refuses_when_the_registry_is_full(tmp_path, monkeypatch):
    background_module = importlib.import_module("core.harness.tools.background")
    monkeypatch.setattr(background_module, "_MAX_SHELLS", 0)
    shells = BackgroundShells(str(tmp_path))
    with pytest.raises(RuntimeError):
        await shells.adopt(command="x", process=object(), wrapped=None)


@pytest.mark.asyncio
async def test_process_service_request_background_sets_the_tool_signal():
    service = ProcessService()
    events: list[tuple[str, dict]] = []
    service.subscribe(lambda method, payload: events.append((method, payload)))
    start = service.observe("thread-1", "turn-1")
    process = start(1234, "sleep 10", 30)

    assert service.request_background("thread-1", str(process.pid)) is not None
    await _wait_until(lambda: process.background_requested)

    assert process.background_event.is_set()
    updated = [payload for method, payload in events if method == PROCESS_UPDATED]
    assert updated and updated[-1]["process"]["backgroundRequested"] is True
    assert service.request_background("other-thread", str(process.pid)) is None
    assert service.request_background("thread-1", "999999") is None

    process.finish(0, timed_out=False)
    assert service.request_background("thread-1", str(process.pid)) is None


@pytest.mark.asyncio
async def test_ctrl_b_promotes_the_running_command(tmp_path):
    observer = FakeObserver()
    shells = BackgroundShells(str(tmp_path))
    tool = BashTool(
        str(tmp_path),
        sandbox_enabled=False,
        process_observer=observer,
        background_shells=shells,
    )

    command = "for i in 1 2 3 4 5 6; do echo tick-$i; sleep 0.2; done"
    task = asyncio.create_task(tool.execute(command=command, timeout=30))
    await _wait_until(lambda: observer.handle is not None, timeout=30)
    await asyncio.sleep(0.3)
    observer.handle.request_background()
    result = await task

    assert getattr(result, "metadata", {}).get("shell_id")
    assert "running in background" in str(result)
    assert observer.handle.finished[-1] == (None, False)

    shell = shells.get(result.metadata["shell_id"])
    assert shell is not None
    try:
        await _wait_until(lambda: shell.exit_code is not None, timeout=20)
        text, _ = await shells.read_output(shell)
        assert "tick-1" in text
        assert "[exit 0]" in text
    finally:
        await shells.kill(shell)
