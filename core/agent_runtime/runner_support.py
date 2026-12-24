"""Pure support types for AgentRunner: approval barrier, media and denials."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from core.agent_runtime.tools.base import ToolResult
from core.providers.base import ToolCallRequest


_INTEGRATION_HINT = "\n\n[Tool calls stay disabled until you answer.]"

_MAX_TURN_MEDIA_BLOCKS = 8

_MAX_TURN_MEDIA_CHARS = 8_000_000  # base64 characters across the run

_TURN_MEDIA_NOTE = "Images attached by the tool results above (visible for this turn):"

_TURN_MEDIA_OMITTED = (
    "\n[{count} earlier image(s) were dropped to keep the context bounded; "
    "read the file again if you still need them.]"
)

_TURN_MEDIA_UNSUPPORTED = (
    "\n[{count} image(s) produced by the tool results above were not attached: "
    "the current model accepts text input only. Answer from the textual result, "
    "and tell the user to switch to an image-capable model if visual inspection "
    "is required.]"
)


@dataclass(frozen=True, slots=True)
class _Refusal:
    """Why a tool call may not run.

    ``errored`` when the permission check or the approval request itself
    broke: the call is refused all the same (fail-closed), but that is a
    fault, not a decision.
    """

    reason: str
    errored: bool = False


class _ApprovalGateToken:
    """One call's participation in a batch permission barrier."""

    __slots__ = ("_gate", "_resolved")

    def __init__(self, gate: _BatchApprovalGate) -> None:
        self._gate = gate
        self._resolved = False

    async def resolve(self, allowed: bool = True) -> bool:
        """Record this call's permission outcome; wait for the whole batch.

        Returns ``True`` when this call may execute. A denial anywhere in the
        batch aborts every call that was still waiting.
        """
        if self._resolved:
            return not self._gate.aborted
        self._resolved = True
        return await self._gate._resolve(allowed)

    async def close(self) -> None:
        """Resolve a call that returned before reaching the permission gate."""
        if not self._resolved:
            await self.resolve(True)


class _BatchApprovalGate:
    """Hold a concurrent batch until every call's permission decision is in.

    Without this, an auto-allowed sibling can start writing while another
    call is still waiting for a human, and a denial cannot stop the wave.
    The gate only decides *when* an allowed call starts; the existing
    per-tool concurrency rules still decide *whether* calls run together.
    """

    def __init__(self, total: int) -> None:
        self._remaining = total
        self._event = asyncio.Event()
        self._lock = asyncio.Lock()
        self.aborted = False

    def token(self) -> _ApprovalGateToken:
        return _ApprovalGateToken(self)

    async def _resolve(self, allowed: bool) -> bool:
        async with self._lock:
            if not allowed:
                self.aborted = True
            self._remaining -= 1
            if self._remaining <= 0:
                self._event.set()
        await self._event.wait()
        return not self.aborted


def _integration_denial_results(
    tool_calls: list[ToolCallRequest], streak: int
) -> tuple[list[str], list[dict[str, str]], None]:
    """Deny a whole tool batch once the integration step has been armed.

    Mirrors ``_run_tool``'s denial shapes: each call gets an ``Error`` result
    (so the useless streak keeps growing and can never re-trip the directive)
    and a structured ``denied`` event. Nothing executes and no exception is
    raised — the ``integration_denial_rounds`` hard stop owns ending the run.
    """
    message = (
        f"Error: integration step active: {streak} consecutive results added "
        "no new evidence. Tool calls are disabled; provide your final answer "
        "now with the evidence you already have."
    )
    detail = message.split(": ", 1)[-1][:120]
    results = [message + _INTEGRATION_HINT for _ in tool_calls]
    events = [
        {"name": tool_call.name, "status": "denied", "detail": detail}
        for tool_call in tool_calls
    ]
    return results, events, None


def _tool_result_failed(result: Any) -> bool:
    """Whether a raw tool result is an error (same contract as the session)."""
    if isinstance(result, ToolResult):
        return bool(getattr(result, "is_error", False))
    if isinstance(result, str):
        stripped = result.lstrip()
        return stripped.startswith("Error") or "permission denied" in stripped[:40]
    return False


def _block_chars(block: Mapping[str, Any]) -> int:
    image = block.get("image_url")
    url = image.get("url", "") if isinstance(image, dict) else ""
    return len(str(url))


def _provider_accepts_images(provider: Any) -> bool:
    """True unless the provider explicitly declares text-only input.

    ``input_modalities`` is ``None`` when no capability was declared; that
    must keep the historic behaviour (attach and let the provider decide).
    """
    modalities = getattr(provider, "input_modalities", None)
    return modalities is None or "image" in modalities


class _TurnMedia:
    """Collect tool-produced image blocks for one run's request view.

    Oldest-first eviction once the run is at its image or byte budget: the
    newest screenshot is what the next step is reasoning about, and the text
    result it came with still names the file if the bytes had to go.

    ``accepts_images=False`` (the provider declares text-only input) never
    collects a block. Dropping them instead of raising keeps the turn alive:
    a tool that happens to return a screenshot must not fail an otherwise
    text-only session. The model gets a note saying the images were omitted.
    """

    def __init__(self, *, accepts_images: bool = True) -> None:
        self._accepts_images = accepts_images
        self._blocks: list[dict[str, Any]] = []
        self._chars = 0
        self._dropped = 0
        self._unsupported = 0

    def add(self, results: list[Any]) -> None:
        for result in results:
            for block in getattr(result, "attachments", ()) or ():
                if not isinstance(block, dict):
                    continue
                if not self._accepts_images:
                    self._unsupported += 1
                    continue
                size = _block_chars(block)
                while self._blocks and (
                    len(self._blocks) >= _MAX_TURN_MEDIA_BLOCKS
                    or self._chars + size > _MAX_TURN_MEDIA_CHARS
                ):
                    self._blocks.pop(0)
                    self._dropped += 1
                    self._chars = sum(_block_chars(item) for item in self._blocks)
                if self._chars + size > _MAX_TURN_MEDIA_CHARS:
                    self._dropped += 1
                    continue
                self._blocks.append(block)
                self._chars += size

    def message(self) -> dict[str, Any] | None:
        if not self._blocks and not self._unsupported:
            return None
        parts: list[str] = []
        if self._blocks:
            note = _TURN_MEDIA_NOTE
            if self._dropped:
                note += _TURN_MEDIA_OMITTED.format(count=self._dropped)
            parts.append(note)
        if self._unsupported:
            parts.append(
                _TURN_MEDIA_UNSUPPORTED.format(count=self._unsupported).lstrip("\n")
            )
        return {
            "role": "user",
            "content": [{"type": "text", "text": "\n".join(parts)}, *self._blocks],
        }
