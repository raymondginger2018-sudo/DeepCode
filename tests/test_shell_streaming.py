"""The bash tool streams output to its observer and honours deadline moves."""

from __future__ import annotations

import asyncio
import time

import pytest

from core.harness.tools.shell import BashTool


class FakeHandle:
    def __init__(self, timeout: float) -> None:
        self.deadline = time.monotonic() + timeout
        self.wake = asyncio.Event()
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


class FakeObserver:
    def __init__(self) -> None:
        self.handle: FakeHandle | None = None

    def __call__(self, _pid: int, _command: str, timeout: float) -> FakeHandle:
        self.handle = FakeHandle(timeout)
        return self.handle


@pytest.mark.asyncio
async def test_streaming_output_reaches_the_observer(tmp_path):
    observer = FakeObserver()
    tool = BashTool(str(tmp_path), sandbox_enabled=False, process_observer=observer)

    out = await tool.execute(command="echo stream-one; echo stream-two", timeout=10)

    assert "stream-one" in out and "stream-two" in out
    assert observer.handle is not None
    streamed = "".join(observer.handle.chunks)
    assert "stream-one" in streamed and "stream-two" in streamed
    assert observer.handle.finished[-1] == (0, False)


@pytest.mark.asyncio
async def test_closing_stdout_before_exit_does_not_fake_an_exit(tmp_path):
    tool = BashTool(str(tmp_path), sandbox_enabled=False)

    started = time.monotonic()
    out = await tool.execute(
        command="echo before; exec >/dev/null 2>&1; sleep 0.8; exit 0",
        timeout=10,
    )
    elapsed = time.monotonic() - started

    assert "before" in str(out)
    assert getattr(out, "is_error", False) is False
    assert elapsed >= 0.6


@pytest.mark.asyncio
async def test_stdout_eof_timeout_terminates_without_waiting_for_reap(tmp_path):
    tool = BashTool(str(tmp_path), sandbox_enabled=False)

    started = time.monotonic()
    out = await tool.execute(
        command="echo before; exec >/dev/null 2>&1; sleep 5",
        timeout=0.5,
    )
    elapsed = time.monotonic() - started

    assert "timed out" in str(out)
    assert elapsed < 4.5


@pytest.mark.asyncio
async def test_extending_the_deadline_prevents_a_timeout(tmp_path):
    observer = FakeObserver()
    tool = BashTool(str(tmp_path), sandbox_enabled=False, process_observer=observer)

    async def extend() -> None:
        while observer.handle is None:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        observer.handle.extend(3.0)

    adjuster = asyncio.create_task(extend())
    out = await tool.execute(command="sleep 1.4", timeout=1)
    await adjuster

    assert "timed out" not in str(out)
    assert observer.handle is not None
    assert observer.handle.finished[-1][1] is False
