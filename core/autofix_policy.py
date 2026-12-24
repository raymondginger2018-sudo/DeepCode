"""Risk-gated autofix: parse compatibility tier, withhold low-confidence patches,
verify externally after each attempt.

Borrowed from Patchwork AutoFix: response partitions carry a Compatibility tier
(low/medium/high); patches below a threshold are withheld while metadata is
kept; the loop re-runs an external check after every attempt and offers
explicit escape hatches (NOT_VULNERABLE / NO_FIX_POSSIBLE).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

NOT_VULNERABLE = "<NOT VULNERABLE>"
NO_FIX_POSSIBLE = "<NO FIX POSSIBLE>"


class Compatibility(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3
    UNKNOWN = 0

    @classmethod
    def from_str(cls, value: Any) -> Compatibility:
        if isinstance(value, cls):
            return value
        text = str(value or "").strip().lower()
        mapping = {"low": cls.LOW, "medium": cls.MEDIUM, "high": cls.HIGH}
        return mapping.get(text, cls.UNKNOWN)


@dataclass
class ExtractedFix:
    commit_message: str = ""
    change_summary: str = ""
    compatibility: Compatibility = Compatibility.UNKNOWN
    patch: str = ""
    escape: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "commit_message": self.commit_message,
            "change_summary": self.change_summary,
            "compatibility": self.compatibility.name,
            "has_patch": bool(self.patch),
            "escape": self.escape,
        }


def extract_fix(response: str) -> ExtractedFix:
    """Parse a fix response into its parts and detect escape hatches."""

    text = response or ""
    fix = ExtractedFix()
    if NOT_VULNERABLE in text:
        fix.escape = NOT_VULNERABLE
    elif NO_FIX_POSSIBLE in text:
        fix.escape = NO_FIX_POSSIBLE
    for line in text.splitlines():
        lowered = line.lower()
        if lowered.startswith(("commit message:", "commit:")):
            fix.commit_message = line.split(":", 1)[1].strip()
        elif lowered.startswith(("change summary:", "summary:")):
            fix.change_summary = line.split(":", 1)[1].strip()
        elif lowered.startswith("compatibility:"):
            fix.compatibility = Compatibility.from_str(line.split(":", 1)[1])
    if "```" in text:
        blocks = text.split("```")
        if len(blocks) >= 3:
            fix.patch = blocks[1].split("\n", 1)[-1] if "\n" in blocks[1] else blocks[1]
    return fix


@dataclass
class AutoFixLoop:
    compatibility_threshold: Compatibility = Compatibility.MEDIUM
    max_attempts: int = 3
    llm: Callable[[str], str] | None = None
    scan: Callable[[str], list[Any]] | None = None
    verify: Callable[[str], bool] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)

    def gated(self, fix: ExtractedFix) -> ExtractedFix:
        if fix.compatibility < self.compatibility_threshold:
            return ExtractedFix(
                commit_message=fix.commit_message,
                change_summary=fix.change_summary,
                compatibility=fix.compatibility,
                patch="",
                escape=fix.escape,
            )
        return fix

    def run(self, prompt: str) -> dict[str, Any]:
        if self.llm is None:
            return {"ok": False, "reason": "no llm callable"}
        current_prompt = prompt
        for attempt in range(1, max(1, self.max_attempts) + 1):
            text = self.llm(current_prompt)
            fix = self.gated(extract_fix(text))
            entry = {"attempt": attempt, **fix.to_dict()}
            self.history.append(entry)
            if fix.escape:
                return {"ok": False, "attempt": attempt, "escape": fix.escape, "fix": fix.to_dict()}
            if not fix.patch:
                return {
                    "ok": False,
                    "attempt": attempt,
                    "reason": "patch withheld (below compatibility threshold or missing)",
                    "fix": fix.to_dict(),
                }
            if self.scan is not None and not self.scan(fix.patch):
                return {"ok": True, "attempt": attempt, "fix": fix.to_dict(), "verified_by": "scan"}
            if self.verify is not None and self.verify(fix.patch):
                return {"ok": True, "attempt": attempt, "fix": fix.to_dict(), "verified_by": "verify"}
            current_prompt = (
                f"{prompt}\n\nPrevious attempt did not pass verification. "
                "Produce a new patch or use an escape hatch."
            )
        return {"ok": False, "reason": "attempts exhausted", "history": self.history}
