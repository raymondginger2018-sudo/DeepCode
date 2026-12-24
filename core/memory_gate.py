"""Memory admission gate and evaluation anti-leak assertions.

Borrowed from Mantis ``harness_context.py``:

* an ``<experience>`` lesson enters memory only when ``cue``, ``lesson`` and
  ``evidence`` are all present;
* an entry emitted alongside a ``NO_ENTRY`` declaration is a contradiction and
  nothing enters memory;
* confidence values outside the known set normalise to ``medium``;
* before context reaches a model, answer-key paths and grader verdict markers
  must be absent.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Any

EXPERIENCE_CONFIDENCE_LEVELS = frozenset({"low", "medium", "high"})
DEFAULT_CONFIDENCE = "medium"

NO_ENTRY_MARKER = "NO_ENTRY"
_BLOCK_RE = re.compile(r"<(?:experience|memory)>(.*?)</(?:experience|memory)>", re.DOTALL | re.IGNORECASE)


@dataclass
class ExperienceEntry:
    cue: str
    lesson: str
    evidence: str
    confidence: str = DEFAULT_CONFIDENCE
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cue": self.cue,
            "lesson": self.lesson,
            "evidence": self.evidence,
            "confidence": self.confidence,
            "tags": list(self.tags),
        }


def _parse_kv(body: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in body.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            out[key.strip().lower()] = value.strip()
    return out


def parse_experience_blocks(text: str) -> dict[str, Any]:
    """Parse experience blocks with the admission gate applied."""

    body = text or ""
    no_entry = NO_ENTRY_MARKER in body
    blocks = _BLOCK_RE.findall(body)
    entries: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    for block in blocks:
        fields = _parse_kv(block)
        if not all(fields.get(k) for k in ("cue", "lesson", "evidence")):
            rejected.append({"block": block[:120], "reason": "missing required fields"})
            continue
        confidence = fields.get("confidence", DEFAULT_CONFIDENCE).lower()
        if confidence not in EXPERIENCE_CONFIDENCE_LEVELS:
            confidence = DEFAULT_CONFIDENCE
        entries.append(
            ExperienceEntry(
                cue=fields["cue"],
                lesson=fields["lesson"],
                evidence=fields["evidence"],
                confidence=confidence,
            ).to_dict()
        )
    if no_entry and entries:
        # Contradiction: fail-safe reading is that nothing enters memory.
        return {"entered": [], "rejected": rejected + [{"block": "*", "reason": "NO_ENTRY contradiction"}], "contradiction": True}
    return {"entered": entries, "rejected": rejected, "contradiction": False}


def admit_lesson(cue: str, lesson: str, evidence: str, confidence: str = DEFAULT_CONFIDENCE) -> dict[str, Any] | None:
    if not (cue and lesson and evidence):
        return None
    conf = (confidence or DEFAULT_CONFIDENCE).lower()
    if conf not in EXPERIENCE_CONFIDENCE_LEVELS:
        conf = DEFAULT_CONFIDENCE
    return ExperienceEntry(cue=cue, lesson=lesson, evidence=evidence, confidence=conf).to_dict()


# -- anti-leak assertions ---------------------------------------------------


class ContextLeakError(AssertionError):
    pass


def assert_no_leak_paths(
    paths: list[str], leak_globs: list[str] | tuple[str, ...]
) -> None:
    for path in paths:
        for pattern in leak_globs:
            if fnmatch.fnmatch(path.replace("\\", "/"), pattern):
                raise ContextLeakError(f"answer-key path leaked into context: {path}")


def assert_no_grader_verdicts(text: str, markers: tuple[str, ...] = ("<GRADER_VERDICT>", "GRADER_VERDICT=", "verdict: pass")) -> None:
    for marker in markers:
        if marker in (text or ""):
            raise ContextLeakError(f"grader verdict marker leaked into context: {marker}")


def assert_tree_clean(root: str, leak_globs: list[str] | tuple[str, ...] = (), markers: tuple[str, ...] = ()) -> None:
    """Walk a directory tree and fail on leaked paths or grader verdict markers."""

    from pathlib import Path

    base = Path(root)
    for path in base.rglob("*"):
        if not path.is_file():
            continue
        rel = str(path.relative_to(base)).replace("\\", "/")
        assert_no_leak_paths([rel], leak_globs)
        if markers:
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            assert_no_grader_verdicts(text, markers)
