"""Record real model responses once, replay them deterministically (P2).

Only response payloads are recorded: no prompts, headers, or credentials.
A replay is sequential by default; ``strict=False`` skips calls that have no
recorded response (for example a provider-specific token-count request).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.providers.base import LLMResponse, ToolCallRequest


def _encode_response(response: LLMResponse) -> dict[str, Any]:
    return {
        "content": response.content,
        "finish_reason": response.finish_reason,
        "usage": dict(response.usage or {}),
        "tool_calls": [
            {
                "id": call.id,
                "name": call.name,
                "arguments": call.arguments,
            }
            for call in response.tool_calls
        ],
    }


def _decode_response(payload: dict[str, Any]) -> LLMResponse:
    return LLMResponse(
        content=payload.get("content"),
        finish_reason=str(payload.get("finish_reason") or "stop"),
        usage=dict(payload.get("usage") or {}),
        tool_calls=[
            ToolCallRequest(
                id=str(call.get("id") or f"call_{index}"),
                name=str(call.get("name") or ""),
                arguments=dict(call.get("arguments") or {}),
            )
            for index, call in enumerate(payload.get("tool_calls") or ())
        ],
    )


class RecordingProvider:
    """Wrap a provider and append each response to a JSONL file."""

    def __init__(self, provider: Any, path: str | Path) -> None:
        self._provider = provider
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def get_default_model(self) -> str:
        return self._provider.get_default_model()

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        response = await self._provider.chat_with_retry(**kwargs)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_encode_response(response), ensure_ascii=False) + "\n")
        return response


class ReplayProvider:
    """Return recorded responses in order, with no network access."""

    def __init__(self, path: str | Path, *, model: str = "replay-model") -> None:
        self._path = Path(path)
        self._model = model
        self._payloads = [
            json.loads(line)
            for line in self._path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self._index = 0

    def get_default_model(self) -> str:
        return self._model

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        if self._index >= len(self._payloads):
            raise IndexError(
                f"replay exhausted after {len(self._payloads)} recorded responses"
            )
        payload = self._payloads[self._index]
        self._index += 1
        return _decode_response(payload)

    @property
    def remaining(self) -> int:
        return len(self._payloads) - self._index


__all__ = ["RecordingProvider", "ReplayProvider"]
