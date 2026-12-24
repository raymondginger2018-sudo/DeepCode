"""Per-program organisation context: template, parser, verifier slice and veto.

Cloudflare's bounty agents load an ``ORG-CONTEXT.md`` next to the target so a
reviewer knows the organisation's own rules before judging a finding.  The
document has a fixed shape:

    # Org context: <program>
    ## Program
    ## In scope
    ## Out of scope
    ## Reporting
    ## Preferences
    ## Constraints
    ## Notes

* ``Program`` holds ``key: value`` lines (platform, url, type, …).
* ``In scope`` / ``Out of scope`` name assets and classes the program does or
  does not accept; an ``Out of scope`` entry vetoes a candidate just like a
  threat model ``Not wanted`` entry (with the same two exceptions: the source
  contradicts the entry, or the verified severity is high/critical with a
  complete source path so owners can correct a stale file).
* ``Preferences`` / ``Constraints`` are triage rules (evidence style, rate
  limits, forbidden actions, test accounts) a verifier and the gate may see.
* ``Reporting`` lists channel / disclosure facts (never credentials).

The parser is deliberately forgiving (bullets, numbered lists, bold markers)
and returns plain dicts so the verifier input builder and the bounty gate can
pass a slice without importing this module's dataclass.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FILENAME = "ORG_CONTEXT.md"

SECTIONS: tuple[str, ...] = (
    "Program",
    "In scope",
    "Out of scope",
    "Reporting",
    "Preferences",
    "Constraints",
    "Notes",
)

_KEY_ALIASES: dict[str, str] = {
    "program": "program",
    "in scope": "in_scope",
    "in-scope": "in_scope",
    "scope": "in_scope",
    "out of scope": "out_of_scope",
    "out-of-scope": "out_of_scope",
    "reporting": "reporting",
    "preferences": "preferences",
    "triage preferences": "preferences",
    "constraints": "constraints",
    "rules": "constraints",
    "notes": "notes",
    "context": "notes",
}

_HIGH_SEVERITIES = frozenset({"high", "critical"})
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")
_HEADING_RE = re.compile(r"^#{2,3}\s+(.+?)\s*$")


def _clean_item(text: str) -> str:
    value = str(text or "").strip()
    value = re.sub(r"^\*\*(.+?)\*\*\s*[:：]?\s*", r"\1: ", value)
    return value.strip("`").strip()


@dataclass
class OrgContext:
    """Parsed org context; lists hold bullet text in document order."""

    name: str = ""
    program: dict[str, str] = field(default_factory=dict)
    in_scope: list[str] = field(default_factory=list)
    out_of_scope: list[str] = field(default_factory=list)
    reporting: list[str] = field(default_factory=list)
    preferences: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "program": dict(self.program),
            "in_scope": list(self.in_scope),
            "out_of_scope": list(self.out_of_scope),
            "reporting": list(self.reporting),
            "preferences": list(self.preferences),
            "constraints": list(self.constraints),
            "notes": list(self.notes),
        }

    def verifier_slice(self) -> dict[str, Any]:
        """The subset an independent verifier may see (no reporting/notes)."""

        return {
            "program": dict(self.program),
            "out_of_scope": list(self.out_of_scope),
            "preferences": list(self.preferences),
            "constraints": list(self.constraints),
        }


def parse_org_context(text: str) -> OrgContext:
    """Parse an ``ORG_CONTEXT.md`` body into structured lists."""

    ctx = OrgContext()
    current = ""
    for raw in str(text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.startswith("# ") and not line.startswith("## "):
            title = line[2:].strip()
            ctx.name = re.sub(
                r"^org(?:anisation|anization)?[\s_-]+context\s*:\s*",
                "",
                title,
                flags=re.IGNORECASE,
            ).strip()
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            current = _KEY_ALIASES.get(heading.group(1).strip().lower(), "")
            continue
        bullet = _BULLET_RE.match(line)
        if not bullet:
            if current == "program" and ":" in line:
                key, _, value = line.partition(":")
                ctx.program[_clean_item(key).lower()] = _clean_item(value)
            continue
        item = _clean_item(bullet.group(1))
        if not item:
            continue
        if current == "program" and ":" in item:
            key, _, value = item.partition(":")
            ctx.program[_clean_item(key).lower()] = _clean_item(value)
        elif current == "in_scope":
            ctx.in_scope.append(item)
        elif current == "out_of_scope":
            ctx.out_of_scope.append(item)
        elif current == "reporting":
            ctx.reporting.append(item)
        elif current == "preferences":
            ctx.preferences.append(item)
        elif current == "constraints":
            ctx.constraints.append(item)
        elif current == "notes":
            ctx.notes.append(item)
    return ctx


def render_org_context(ctx: OrgContext | Mapping[str, Any], name: str = "") -> str:
    """Render an org context document from an ``OrgContext`` or dict."""

    data = ctx.to_dict() if isinstance(ctx, OrgContext) else dict(ctx or {})
    title = name or str(data.get("name") or "program")
    lines = [f"# Org context: {title}", ""]

    lines += ["## Program", ""]
    program = data.get("program") or {}
    for key, value in program.items():
        lines.append(f"{key}: {value}")
    if program:
        lines.append("")

    def section(heading: str, key: str) -> None:
        values = list(data.get(key) or [])
        lines.append(f"## {heading}")
        lines.append("")
        if not values:
            lines.append("- (none)")
        for item in values:
            lines.append(f"- {item}")
        lines.append("")

    section("In scope", "in_scope")
    section("Out of scope", "out_of_scope")
    section("Reporting", "reporting")
    section("Preferences", "preferences")
    section("Constraints", "constraints")
    section("Notes", "notes")
    return "\n".join(lines).rstrip() + "\n"


def write_template(
    path: str | Path, name: str = "program", overrides: Mapping[str, Any] | None = None
) -> Path:
    """Write a starter ``ORG_CONTEXT.md`` file."""

    data: dict[str, Any] = {
        "program": {
            "name": name,
            "platform": "hackerone|bugcrowd|intigriti|vendor",
            "url": "program policy URL",
            "type": "bug bounty | VDP | OSS audit",
        },
        "in_scope": ["the assets and vulnerability classes the program pays for"],
        "out_of_scope": [
            "self-XSS",
            "missing security headers without an exploitation path",
        ],
        "reporting": ["one report per root cause", "include a minimal reproducible request/response"],
        "preferences": ["clear impact statement", "control vs attack pair"],
        "constraints": ["no denial of service", "no automated scanning of production at high rate"],
        "notes": ["anything else the operator should know before triage"],
    }
    if overrides:
        data.update(dict(overrides))
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_org_context(data, name), encoding="utf-8")
    return target


def load_org_context(path: str | Path) -> OrgContext:
    """Read and parse an ``ORG_CONTEXT.md`` file."""

    return parse_org_context(Path(path).read_text(encoding="utf-8", errors="replace"))


def find_org_context(*directories: str | Path | None) -> OrgContext | None:
    """Load the first ``ORG_CONTEXT.md`` found under ``directories`` (in order)."""

    for directory in directories:
        if not directory:
            continue
        path = Path(directory) / FILENAME
        if path.is_file():
            try:
                return load_org_context(path)
            except OSError:
                continue
    return None


def _tokens(text: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9_]+", str(text or "").lower())
        if len(token) >= 3
    }


def _matches_entry(entry: str, candidate_text: str) -> bool:
    entry_tokens = _tokens(entry)
    if not entry_tokens:
        return False
    overlap = entry_tokens & _tokens(candidate_text)
    needed = 1 if len(entry_tokens) <= 1 else 2
    return len(overlap) >= needed


def org_veto(
    candidate: Mapping[str, Any],
    ctx: OrgContext | Mapping[str, Any],
    *,
    source_contradicts: bool = False,
    complete_source_path: bool = True,
) -> dict[str, Any]:
    """Decide whether an ``Out of scope`` entry vetoes ``candidate``.

    Returns ``{"veto": bool, "entry": str, "reason": str, "exception": str}``.
    Exceptions that keep the candidate: ``source_contradicts`` is true, or the
    verified severity is high/critical with a complete source path (the file
    may be stale — the entry is named so owners can correct it).
    """

    data = ctx.to_dict() if isinstance(ctx, OrgContext) else dict(ctx or {})
    entries = list(data.get("out_of_scope") or [])
    if not entries:
        return {"veto": False, "entry": "", "reason": "", "exception": ""}
    text = " ".join(
        str(candidate.get(key) or "")
        for key in ("title", "description", "root_cause", "analysis", "vuln_type")
    )
    matched = next((entry for entry in entries if _matches_entry(entry, text)), None)
    if matched is None:
        return {"veto": False, "entry": "", "reason": "", "exception": ""}
    if source_contradicts:
        return {
            "veto": False,
            "entry": matched,
            "reason": "source contradicts the Out of scope entry",
            "exception": "source_contradicts",
        }
    severity = str(candidate.get("severity") or "").strip().lower()
    if severity in _HIGH_SEVERITIES and complete_source_path:
        return {
            "veto": False,
            "entry": matched,
            "reason": "high/critical finding with a complete source path overrides Out of scope",
            "exception": "high_severity_complete_path",
        }
    return {
        "veto": True,
        "entry": matched,
        "reason": f"covered by Out of scope entry: {matched}",
        "exception": "",
    }


def verifier_context(ctx: OrgContext | Mapping[str, Any]) -> dict[str, Any]:
    """The ``OrgContext`` slice an independent verifier receives."""

    if isinstance(ctx, OrgContext):
        return ctx.verifier_slice()
    data = dict(ctx or {})
    return {
        "program": dict(data.get("program") or {}),
        "out_of_scope": list(data.get("out_of_scope") or []),
        "preferences": list(data.get("preferences") or []),
        "constraints": list(data.get("constraints") or []),
    }


__all__ = [
    "FILENAME",
    "SECTIONS",
    "OrgContext",
    "find_org_context",
    "load_org_context",
    "org_veto",
    "parse_org_context",
    "render_org_context",
    "verifier_context",
    "write_template",
]
