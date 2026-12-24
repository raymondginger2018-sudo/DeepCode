"""Local frustration signals — a count, never a transcript.

What this is for. A turn that ends in "wtf, that's not what I asked" is the
most valuable signal a coding agent produces, and it is the one nobody records
because it is embarrassing. The leaked Claude Code tree did record it — a
regex over the user's message, a boolean flag, and a dashboard the team
nicknamed after the words it counted. That is a cheap, honest feedback loop.

What this deliberately does not do. It never stores, logs, or transmits the
user's text. ``docs/PRIVACY_AND_DIAGNOSTICS.md`` says diagnostics "explicitly
exclude ... prompts [and] conversation content", and a feature that shipped a
few angry sentences to a log file would break that promise while claiming to
be introspection. So a signal carries a category and counts, and the classifier
returns nothing at all when it finds nothing.

Off by default (``DEEPCODE_FRUSTRATION_TRACKING=1`` to enable), and the sink is
a local JSONL file. Anyone enabling it should be able to read the file and see
for themselves that it contains no message text; the tests assert exactly that.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "ENABLE_ENV_VAR",
    "FrustrationSignal",
    "RepeatedPromptTracker",
    "classify",
    "is_enabled",
    "record",
]

ENABLE_ENV_VAR = "DEEPCODE_FRUSTRATION_TRACKING"
LOG_ENV_VAR = "DEEPCODE_FRUSTRATION_LOG"

# Lexemes that mark friction. Kept short and specific: a classifier that fires
# on ordinary technical writing ("this is a lot of code") produces a metric
# nobody trusts. Categories, not severities — severity is unknowable here.
_CATEGORIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "profanity",
        re.compile(r"\b(?:wtf|wth|ffs|stfu|damn it|goddamn)\b", re.IGNORECASE),
    ),
    (
        "rejection",
        re.compile(
            r"\b(?:that'?s (?:not|wrong)|no[,!.]? (?:that|this) (?:is|was) not|"
            r"i (?:didn'?t|did not) ask|not what i (?:asked|wanted|said)|"
            r"you (?:ignored|missed|broke)|still (?:broken|failing|wrong))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cn-frustration",
        # 中文里表达"又错了/还是不行/我说的不是这个"的常见说法。
        re.compile(
            r"(?:又(?:错|挂|崩|失败)|还是(?:不行|不对|错的)|"
            r"不是(?:这个|我(?:说|要)的)|你怎么(?:又|还是)|我说了多少遍)"
        ),
    ),
    (
        "imperative-yell",
        re.compile(
            r"\b(?:just fix it|do it again|try again|start over)\b", re.IGNORECASE
        ),
    ),
)

_MIN_REPEAT_LENGTH = 12


@dataclass(frozen=True)
class FrustrationSignal:
    """One detected friction event. Carries no user text by construction."""

    category: str
    repeats: int = 1


@dataclass
class RepeatedPromptTracker:
    """Counts consecutive near-identical prompts within a session.

    Repetition is the strongest frustration signal there is — a user who
    retypes the same request has already been failed once — and it needs no
    lexicon at all. Only a hash is retained, so the tracker cannot leak text
    even if it is dumped.
    """

    _last_hash: str | None = None
    _streak: int = 0
    _seen: set[str] = field(default_factory=set)

    def observe(self, text: str) -> int:
        """Record ``text`` and return the current consecutive-repeat count."""

        import hashlib

        normalised = " ".join((text or "").lower().split())
        if len(normalised) < _MIN_REPEAT_LENGTH:
            return 0
        digest = hashlib.sha256(normalised.encode("utf-8")).hexdigest()
        if digest == self._last_hash:
            self._streak += 1
        else:
            self._last_hash = digest
            self._streak = 1
        self._seen.add(digest)
        return self._streak


def is_enabled() -> bool:
    """Whether frustration tracking is on. Off unless explicitly enabled."""

    return os.environ.get(ENABLE_ENV_VAR, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def classify(text: str) -> FrustrationSignal | None:
    """Return the first matching friction category, or ``None``.

    First match wins rather than scoring: the categories are not ordered by
    severity, and a message that is both profane and a rejection is one event,
    not two. Returning early also keeps the common case — no match — cheap.
    """

    if not text or not text.strip():
        return None
    for category, pattern in _CATEGORIES:
        if pattern.search(text):
            return FrustrationSignal(category=category)
    return None


def record(
    signal: FrustrationSignal,
    *,
    session_id: str = "",
    path: str | Path | None = None,
) -> bool:
    """Append one signal to the local log. Returns whether it was written.

    The written object is deliberately tiny — a timestamp, the category, the
    repeat count, a session id. No prompt, no response, no tool output. If a
    future field is added here it must be defensible against the privacy
    contract, and the test that asserts the absence of message text should be
    extended rather than relaxed.
    """

    if not is_enabled():
        return False
    target = Path(path or os.environ.get(LOG_ENV_VAR) or default_log_path())
    payload = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "category": signal.category,
        "repeats": int(signal.repeats),
        "session_id": session_id,
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except OSError:
        return False
    return True


def default_log_path() -> Path:
    """Where signals land when no path is configured."""

    return (
        Path(os.environ.get("DEEPCODE_HOME") or Path.home() / ".deepcode")
        / "logs"
        / "frustration.jsonl"
    )
