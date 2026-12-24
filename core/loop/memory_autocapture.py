"""Capture memories the user explicitly asked to remember.

The side-model extractor only runs when a local model is reachable, and it
has to guess which parts of a session are durable. This module is the
deterministic other half: it reads the user's *own* words for an explicit
remember/forget instruction ("remember that ...", "记住 ...", "以后不要 ...")
and writes exactly that statement as a note. Ordinary conversation is never
mined — the signal is the opt-in.

Constraints, matching the extractor's design:

* **Explicit only.** A trigger phrase, then the statement. No trigger, no
  note.
* **Bounded.** A statement is capped, and at most ``limit`` notes are
  captured per run.
* **No secrets.** A statement containing an obvious credential is dropped,
  not redacted: a partly-redacted credential is still a credential.
* **Never fatal.** Any failure degrades to "nothing was written".
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from core.harness.memory_lifecycle import normalized_signature
from core.loop.memory_extractor import ExtractedMemory, write_extracted

__all__ = [
    "capture_from_messages",
    "capture_memories",
    "capture_signals",
]

_DEFAULT_LIMIT = 3
_MAX_BODY_CHARS = 400
_MAX_TITLE_CHARS = 80
_MIN_BODY_CHARS = 4

# A trigger must start a sentence (or the message) so "remember" inside prose
# does not count. The trailing group is the statement to keep.
_PATTERNS = (
    # 请记住：…… / 记一下，…… / 别忘了……
    re.compile(
        r"(?:^|[\s。！？.!?；;，,、])(?:请|麻烦)?"
        r"(?:记住|记一下|记下来|记下|记好)(?:了)?"
        r"[：:，,、]?\s*(?P<body>\S[^\n]{2,})"
    ),
    re.compile(
        r"(?:^|[\s。！？.!?；;，,、])(?:别忘了|不要忘了|别忘记|不要忘记)"
        r"[：:，,、]?\s*(?P<body>\S[^\n]{2,})"
    ),
    # 以后都要…… / 以后不要…… / 今后必须…… (polarity kept in the body)
    re.compile(
        r"(?:^|[\s。！？.!?；;，,、])(?:以后|今后|从现在(?:开始|起)|后续)"
        r"(?P<body>(?:都|也)?(?:不要|别|要|请|必须|需要|用|使用)[^\n]{1,})"
    ),
    # remember that … / remember: …
    re.compile(
        r"(?:^|[.!?\n])\s*(?:please\s+)?remember(?:\s+that)?\s*[:,]?\s+"
        r"(?P<body>\S[^\n]{2,})",
        re.IGNORECASE,
    ),
    # keep in mind … / note that … / bear in mind …
    re.compile(
        r"(?:^|[.!?\n])\s*(?:please\s+)?"
        r"(?:keep\s+in\s+mind|bear\s+in\s+mind|note\s+that)\s*"
        r"(?:that\s+)?[:,]?\s+(?P<body>\S[^\n]{2,})",
        re.IGNORECASE,
    ),
    # don't forget that …
    re.compile(
        r"(?:^|[.!?\n])\s*(?:please\s+)?(?:don'?t|do\s+not)\s+forget"
        r"(?:\s+that)?\s*[:,]?\s+(?P<body>\S[^\n]{2,})",
        re.IGNORECASE,
    ),
    # from now on … / going forward …
    re.compile(
        r"(?:^|[.!?\n])\s*(?:from\s+now\s+on|going\s+forward)[,:]?\s+"
        r"(?P<body>\S[^\n]{2,})",
        re.IGNORECASE,
    ),
)

_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(
        r"(?i)(?:password|passwd|secret|api[_ -]?key|access[_ -]?token|"
        r"auth[_ -]?token)\s*[:=]\s*\S{6,}"
    ),
)

_STRIP_CHARS = " \t\r\n。．.；;，,、!?！？"
# A statement opening with syntax rather than words is a code fragment, not a
# durable fact.
_LEADING_SYNTAX = set("([{<>:=*-_#`|&/\\")

_QUESTION_TAILS = ("？", "?", "吗")


def _message_text(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _is_sensitive(body: str) -> bool:
    return any(pattern.search(body) for pattern in _SECRET_PATTERNS)


def _clean_statement(raw: str) -> str | None:
    """The statement worth keeping, or ``None`` when it is not one."""
    text = " ".join(str(raw or "").split()).strip(_STRIP_CHARS)
    if len(text) < _MIN_BODY_CHARS:
        return None
    if text[0] in _LEADING_SYNTAX:
        return None
    if text.endswith(_QUESTION_TAILS):
        return None
    if _is_sensitive(text):
        return None
    return text[:_MAX_BODY_CHARS].rstrip()


def _title_for(body: str) -> str:
    text = body.splitlines()[0].strip(_STRIP_CHARS)
    if len(text) > _MAX_TITLE_CHARS:
        text = text[: _MAX_TITLE_CHARS - 1].rstrip() + "…"
    return text or "Remembered fact"


def capture_signals(text: str, *, limit: int | None = None) -> list[str]:
    """Statements in ``text`` preceded by an explicit remember/forget signal."""
    matches: list[tuple[int, str]] = []
    for pattern in _PATTERNS:
        for match in pattern.finditer(str(text or "")):
            statement = _clean_statement(match.group("body"))
            if statement is not None:
                matches.append((match.start(), statement))
    matches.sort(key=lambda item: item[0])
    signals: list[str] = []
    seen: set[str] = set()
    for _start, statement in matches:
        signature = normalized_signature(statement)
        if signature in seen:
            continue
        seen.add(signature)
        signals.append(statement)
        if limit is not None and len(signals) >= max(1, limit):
            break
    return signals


def capture_from_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    limit: int = _DEFAULT_LIMIT,
) -> list[ExtractedMemory]:
    """Explicitly signalled statements from the run's user turns."""
    found: list[ExtractedMemory] = []
    seen: set[str] = set()
    for message in messages or []:
        if not isinstance(message, Mapping) or message.get("role") != "user":
            continue
        for statement in capture_signals(_message_text(message)):
            signature = normalized_signature(statement)
            if signature in seen:
                continue
            seen.add(signature)
            found.append(
                ExtractedMemory(
                    title=_title_for(statement),
                    body=statement,
                    tags=("explicit",),
                )
            )
    if limit <= 0:
        return []
    return found[-limit:]


def capture_memories(
    messages: Sequence[Mapping[str, Any]],
    workspace: str | Path,
    *,
    session_key: str | None = None,
    limit: int = _DEFAULT_LIMIT,
) -> list[Path]:
    """Write the run's explicit memories; a write failure writes nothing."""
    memories = capture_from_messages(messages, limit=limit)
    if not memories:
        return []
    try:
        return write_extracted(workspace, memories, session_key=session_key)
    except Exception:  # noqa: BLE001 - capture must never fail the run
        return []
