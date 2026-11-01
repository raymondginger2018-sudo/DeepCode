"""AI gates for the Feishu remote channel (P1-1 Slow Path, P1-3 watchdog).

Borrowed from DeepSeek Super-agent's two-level event filtering: the program is
the Fast Path (parse_command whitelists the explicit commands); this module is
the Slow Path — a cheap LLM decides whether a free-text chat message actually
drives a turn, so chatter never burns a whole agent run.

Attention philosophy (P0-2, adopted verbatim from the Super-agent study):
"只在被请求/规则允许时行动，只在人必须决策时说话。" The gate is the concrete
embodiment of "act only when it drives work" on the inbound side — it judges
the *minimum* intervention that still gets the job done.

Modes (see ``BridgeSettings.proactive_mode``):
* ``off``     — the bridge never constructs a gate; byte-identical to pre-gate.
* ``observe`` — the gate evaluates and the verdict is logged (would-accept /
                would-skip) but every prompt still starts a turn (shadow mode).
* ``auto``    — a skip verdict suppresses the turn (log only, no chat reply).

Fail-open is a hard requirement: any error, timeout, missing API key, or
unparseable verdict returns ``drive=True`` — a broken gate must never brick
the channel.

Both callables take injectable ``post``/``model``/``timeout`` so tests are
hermetic (no network).
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEEPSEEK_CHAT_URL = "https://api.deepseek.com/v1/chat/completions"
DEFAULT_GATE_MODEL = "deepseek-v4-flash"
DEFAULT_TIMEOUT = 8.0

# Injected seam: async (url, headers, json-body, timeout) -> decoded dict.
# Tests pass a fake; production uses ``_http_post``.
PostFn = Callable[
    [str, dict[str, str], dict[str, Any], float], Awaitable[dict[str, Any]]
]


@dataclass(frozen=True)
class GateVerdict:
    """Result of a Slow Path judgment."""

    drive: bool
    reason: str


GATE_SYSTEM_PROMPT = (
    "你是 DEEPCODE 手机遥控通道（飞书 bridge）的消息过滤器。"
    "哲学：只在被请求/规则允许时行动，只在人必须决策时说话——"
    "你的职责是用最少的人力注意力完成任务，无关消息不该启动一整个 agent 任务。\n"
    "判断标准：这条消息是否构成一个需要 DeepCode 执行的任务指令或实质提问？\n"
    '- 明确的开发任务、指令、提问、报障、上下文补充 → {"drive": true, "reason": "..."}\n'
    "- 闲聊、无意义文本、纯表情、单个「嗯/好的/谢谢」、明显发错频道的内容 "
    '→ {"drive": false, "reason": "..."}\n'
    '- 拿不准 → {"drive": true, "reason": "uncertain-fail-open"}\n'
    '只输出一个 JSON 对象：{"drive": <true|false>, "reason": "<简短理由>"}'
)

PROGRESS_SYSTEM_PROMPT = (
    "你是 DEEPCODE 手机遥控通道的执行观察员（Watchdog）。"
    "给定一条任务指令和它的最终回复，判断这轮执行是否取得了实质进展"
    "（做了事、给了答案、推进了问题），还是空转/跑题/自我重复。\n"
    '只输出一个 JSON 对象：{"substantive": <true|false>, "note": "<一句话依据>"}'
)


async def _http_post(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, headers=headers, json=body)
        response.raise_for_status()
        return response.json()


def _extract_content(data: dict[str, Any]) -> str:
    """Pull the assistant message text out of a chat-completions response."""
    choices = data.get("choices") or []
    if not choices:
        return ""
    message = (choices[0] or {}).get("message") or {}
    return str(message.get("content") or "")


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


def _parse_verdict(content: str) -> dict[str, Any]:
    """Parse a JSON object out of model output, tolerating code fences."""
    text = content.strip()
    fence = _FENCE_RE.search(text)
    if fence:
        text = fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError(f"no JSON object in verdict: {content!r}")
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError(f"verdict is not a JSON object: {content!r}")
    return parsed


def _api_key() -> str:
    return os.environ.get("DEEPSEEK_API_KEY", "").strip()


async def _chat_json(
    system: str,
    user: str,
    *,
    model: str,
    timeout: float,
    post: PostFn,
) -> dict[str, Any]:
    """One chat-completions round trip; returns the parsed JSON object."""
    api_key = _api_key()
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY not set")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.0,
        "max_tokens": 200,
    }
    data = await post(DEEPSEEK_CHAT_URL, headers, body, timeout)
    return _parse_verdict(_extract_content(data))


def make_gate(
    *,
    model: str = DEFAULT_GATE_MODEL,
    timeout: float = DEFAULT_TIMEOUT,
    post: PostFn | None = None,
) -> Callable[[str], Awaitable[GateVerdict]]:
    """Build the Slow Path gate: ``async (text) -> GateVerdict``.

    Always fail-open. Never raises — a gate failure must not brick the channel.
    """
    real_post = post or _http_post

    async def gate(text: str) -> GateVerdict:
        try:
            verdict = await _chat_json(
                GATE_SYSTEM_PROMPT,
                text,
                model=model,
                timeout=timeout,
                post=real_post,
            )
            drive = bool(verdict.get("drive", True))
            reason = str(verdict.get("reason") or "").strip()[:200]
            if not drive and not reason:
                reason = "no-reason-given"
            return GateVerdict(drive=drive, reason=reason)
        except Exception as exc:  # noqa: BLE001 - fail-open by design
            logger.warning("feishu-gate: judge failed, failing open (%s)", exc)
            return GateVerdict(drive=True, reason=f"fail-open: {exc}")

    return gate


def make_progress_judge(
    *,
    model: str = DEFAULT_GATE_MODEL,
    timeout: float = DEFAULT_TIMEOUT,
    post: PostFn | None = None,
) -> Callable[[str, str], Awaitable[dict[str, Any]]]:
    """Build the P1-3 watchdog judge: ``async (prompt, answer) -> verdict dict``.

    Log-only — the caller never branches on the result; a failure degrades to
    ``{"substantive": true, "note": "..."}`` (fail-open, never blocks).
    """
    real_post = post or _http_post

    async def judge(prompt: str, answer: str) -> dict[str, Any]:
        try:
            verdict = await _chat_json(
                PROGRESS_SYSTEM_PROMPT,
                json.dumps(
                    {"prompt": prompt[:1500], "answer": answer[:3000]},
                    ensure_ascii=False,
                ),
                model=model,
                timeout=timeout,
                post=real_post,
            )
            return {
                "substantive": bool(verdict.get("substantive", True)),
                "note": str(verdict.get("note") or "").strip()[:300],
            }
        except Exception as exc:  # noqa: BLE001 - log-only, fail-open
            logger.warning("feishu-gate: progress judge failed (%s)", exc)
            return {"substantive": True, "note": f"fail-open: {exc}"}

    return judge
