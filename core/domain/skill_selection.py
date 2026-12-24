"""Domain value object for explicit Skill selection on a Turn or Goal."""

from __future__ import annotations

import re
from dataclasses import dataclass

_SKILL_ID_RE = re.compile(r"^sk_[0-9a-f]{24}$")
MAX_SELECTED_SKILLS = 8


@dataclass(frozen=True, slots=True)
class SkillSelection:
    """A protocol-safe explicit selection."""

    skill_id: str
    name: str = ""

    def __post_init__(self) -> None:
        if not _SKILL_ID_RE.fullmatch(self.skill_id):
            raise ValueError("skill_id must be an opaque sk_ identifier")
