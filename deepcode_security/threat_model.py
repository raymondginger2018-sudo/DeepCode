"""Threat model document: template, parser, and ``Not wanted`` veto.

Cloudflare's ``THREAT-MODEL.md`` has a fixed shape:

    # Threat model: <system>
    ## System
    ## Principals
    ## Assets
    ## Wanted
    ## Not wanted
    ## Validation
    ## Surfaces
    ## Global invariants

``Wanted`` / ``Not wanted`` / ``Validation`` are the entries a reviewer uses:

* a candidate that a ``Not wanted`` entry covers is dropped and the entry is
  named — unless the source contradicts the entry, or the verified result is
  ``critical`` / ``high`` with a complete source path (then the candidate is
  kept and the entry named in the description so owners can correct the file);
* ``Validation`` entries are *extra conditions* a ``confirmed`` verdict must
  satisfy.

The parser is deliberately forgiving (bullets, numbered lists, bold markers)
and returns plain dicts so the verifier input builder can pass a slice.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SECTIONS: tuple[str, ...] = (
    "System",
    "Principals",
    "Assets",
    "Wanted",
    "Not wanted",
    "Validation",
    "Surfaces",
    "Global invariants",
)

_KEY_ALIASES: dict[str, str] = {
    "system": "system",
    "principals": "principals",
    "assets": "assets",
    "wanted": "wanted",
    "not wanted": "not_wanted",
    "not-wanted": "not_wanted",
    "validation": "validation",
    "surfaces": "surfaces",
    "global invariants": "global_invariants",
}

_HIGH_SEVERITIES = frozenset({"high", "critical"})
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")
_HEADING_RE = re.compile(r"^#{2,3}\s+(.+?)\s*$")
_SURFACE_HEADING_RE = re.compile(r"^#{3,4}\s+(S\d+.*?)\s*$")
_ENTRY_PREFIX_RE = re.compile(
    r"^(?:\*\*|__)?(?:[A-Za-z][\w -]{0,30}:)\s*(?:\*\*|__)?\s*"
)


def _clean_item(text: str) -> str:
    value = str(text or "").strip()
    value = re.sub(r"^\*\*(.+?)\*\*\s*[:：]?\s*", r"\1: ", value)
    value = value.strip("`").strip()
    return value


@dataclass
class ThreatModel:
    """Parsed threat model; lists hold bullet text in document order."""

    name: str = ""
    system: dict[str, Any] = field(default_factory=dict)
    principals: list[str] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)
    wanted: list[str] = field(default_factory=list)
    not_wanted: list[str] = field(default_factory=list)
    validation: list[str] = field(default_factory=list)
    surfaces: list[dict[str, Any]] = field(default_factory=list)
    global_invariants: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "system": dict(self.system),
            "principals": list(self.principals),
            "assets": list(self.assets),
            "wanted": list(self.wanted),
            "not_wanted": list(self.not_wanted),
            "validation": list(self.validation),
            "surfaces": [dict(item) for item in self.surfaces],
            "global_invariants": list(self.global_invariants),
        }

    def verifier_slice(self) -> dict[str, Any]:
        """The subset an independent verifier is allowed to see."""

        return {
            "principals": list(self.principals),
            "not_wanted": list(self.not_wanted),
            "validation": list(self.validation),
        }


def parse_threat_model(text: str) -> ThreatModel:
    """Parse a ``THREAT_MODEL.md`` body into structured lists."""

    model = ThreatModel()
    current = ""
    current_surface: dict[str, Any] | None = None
    for raw in str(text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.startswith("# ") and not line.startswith("## "):
            title = line[2:].strip()
            model.name = re.sub(
                r"^threat model\s*:\s*", "", title, flags=re.IGNORECASE
            ).strip()
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            title = heading.group(1).strip().lower()
            if title in _KEY_ALIASES:
                current = _KEY_ALIASES[title]
                current_surface = None
                continue
            if current == "surfaces":
                surface_match = _SURFACE_HEADING_RE.match(line)
                if surface_match:
                    current_surface = {
                        "name": surface_match.group(1).strip(),
                        "entries": [],
                    }
                    model.surfaces.append(current_surface)
                    continue
            # Unknown ## section: stop collecting into the known buckets.
            current = ""
            current_surface = None
            continue
        bullet = _BULLET_RE.match(line)
        if not bullet:
            if current == "system":
                # allow plain "key: value" lines in System
                if ":" in line:
                    key, _, value = line.partition(":")
                    model.system[_clean_item(key).lower()] = _clean_item(value)
                continue
            if current_surface is not None:
                current_surface["entries"].append(_clean_item(line))
            continue
        item = _clean_item(bullet.group(1))
        if not item:
            continue
        if current == "principals":
            model.principals.append(item)
        elif current == "assets":
            model.assets.append(item)
        elif current == "wanted":
            model.wanted.append(item)
        elif current == "not_wanted":
            model.not_wanted.append(item)
        elif current == "validation":
            model.validation.append(item)
        elif current == "global_invariants":
            model.global_invariants.append(item)
        elif current_surface is not None:
            current_surface["entries"].append(item)
        elif current == "system" and ":" in item:
            key, _, value = item.partition(":")
            model.system[_clean_item(key).lower()] = _clean_item(value)
    return model


def render_threat_model(model: ThreatModel | Mapping[str, Any], name: str = "") -> str:
    """Render a threat model document from a ``ThreatModel`` or dict."""

    data = model.to_dict() if isinstance(model, ThreatModel) else dict(model or {})
    title = name or str(data.get("name") or "system")
    lines = [f"# Threat model: {title}", ""]

    lines += ["## System", ""]
    system = data.get("system") or {}
    for key, value in system.items():
        lines.append(f"{key}: {value}")
    if system:
        lines.append("")

    def section(heading: str, items: Any) -> None:
        values = list(items or [])
        lines.append(f"## {heading}")
        lines.append("")
        if not values:
            lines.append("- (none)")
        for item in values:
            lines.append(f"- {item}")
        lines.append("")

    section("Principals", data.get("principals"))
    section("Assets", data.get("assets"))
    section("Wanted", data.get("wanted"))
    section("Not wanted", data.get("not_wanted"))
    section("Validation", data.get("validation"))
    lines.append("## Surfaces")
    lines.append("")
    surfaces = data.get("surfaces") or []
    if not surfaces:
        lines.append("- (none)")
    for surface in surfaces:
        if isinstance(surface, Mapping):
            lines.append(f"### {surface.get('name') or 'S'}")
            for entry in surface.get("entries") or []:
                lines.append(f"- {entry}")
        else:
            lines.append(f"- {surface}")
    lines.append("")
    section("Global invariants", data.get("global_invariants"))
    return "\n".join(lines).rstrip() + "\n"


def write_template(
    path: str | Path, name: str = "system", overrides: Mapping[str, Any] | None = None
) -> Path:
    """Write a starter threat model file."""

    data = {
        "system": {"name": name, "deployment": "describe where this runs"},
        "principals": ["anonymous internet user", "authenticated user", "operator"],
        "assets": ["user credentials", "tenant data", "release authority"],
        "wanted": [
            "unauthenticated access to another user's data",
            "remote code execution",
        ],
        "not_wanted": [
            "missing security headers without an exploitation path",
            "self-XSS",
        ],
        "validation": [
            "reachable from a public entrypoint",
            "attacker controls the input",
        ],
        "surfaces": [{"name": "S1 public HTTP", "entries": ["routes under /api"]}],
        "global_invariants": [
            "authentication is required for /api/admin",
            "tenants never share a query filter",
        ],
    }
    if overrides:
        data.update(dict(overrides))
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_threat_model(data, name), encoding="utf-8")
    return target


def load_threat_model(path: str | Path) -> ThreatModel:
    """Read and parse a ``THREAT_MODEL.md`` file."""

    return parse_threat_model(Path(path).read_text(encoding="utf-8", errors="replace"))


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
    candidate_tokens = _tokens(candidate_text)
    overlap = entry_tokens & candidate_tokens
    # A match needs at least two shared content words (or one when the entry
    # is a single-word phrase) to avoid vetoing everything.
    needed = 1 if len(entry_tokens) <= 1 else 2
    return len(overlap) >= needed


def not_wanted_veto(
    candidate: Mapping[str, Any],
    model: ThreatModel | Mapping[str, Any],
    *,
    source_contradicts: bool = False,
    complete_source_path: bool = True,
) -> dict[str, Any]:
    """Decide whether a ``Not wanted`` entry drops ``candidate``.

    Returns ``{"veto": bool, "entry": str, "reason": str, "exception": str}``.
    Exceptions that keep the candidate: ``source_contradicts`` is true, or the
    verified severity is high/critical with a complete source path.
    """

    data = model.to_dict() if isinstance(model, ThreatModel) else dict(model or {})
    entries = list(data.get("not_wanted") or [])
    if not entries:
        return {"veto": False, "entry": "", "reason": "", "exception": ""}
    text = " ".join(
        str(candidate.get(key) or "")
        for key in ("title", "description", "root_cause", "analysis", "vuln_type")
    )
    matched = next((entry for entry in entries if _matches_entry(entry, text)), None)
    if matched is None:
        return {"veto": False, "entry": "", "reason": "", "exception": ""}
    severity = str(candidate.get("severity") or "").strip().lower()
    if source_contradicts:
        return {
            "veto": False,
            "entry": matched,
            "reason": "source contradicts the Not wanted entry",
            "exception": "source_contradicts",
        }
    if severity in _HIGH_SEVERITIES and complete_source_path:
        return {
            "veto": False,
            "entry": matched,
            "reason": "high/critical finding with a complete source path overrides Not wanted",
            "exception": "high_severity_complete_path",
        }
    return {
        "veto": True,
        "entry": matched,
        "reason": f"covered by Not wanted entry: {matched}",
        "exception": "",
    }


def validation_conditions(model: ThreatModel | Mapping[str, Any]) -> list[str]:
    """``Validation`` entries that a confirmed verdict must satisfy."""

    data = model.to_dict() if isinstance(model, ThreatModel) else dict(model or {})
    return list(data.get("validation") or [])


# ---------------------------------------------------------------------------
# Context hygiene and deployment preconditions
# ---------------------------------------------------------------------------
# Re-implemented for DEEPCODE after studying Claude Security plugin ideas
# (proprietary; ideas only): context documents must not smuggle in scope
# exclusions or risk-acceptance statements, and a finding's preconditions are
# scored met / not_met / not_shown against what the deployment sources show.

_RISK_OR_SCOPE_STATEMENT_RE = re.compile(
    r"(?i)\b(out of scope|not in scope|excluded from scope|risk[- ]accepted|accepted risk|"
    r"won'?t fix|wontfix|we accept (this|the) risk|considered safe|no action (needed|required))\b"
    r"|(不在(本次|审计|测试)?范围|排除在范围外|已接受风险|风险可接受|拒绝修复|无需处理|不做处理|视为安全)"
)


def strip_scope_and_risk_statements(text: Any) -> dict[str, Any]:
    """Drop lines that declare scope exclusions or accepted risk.

    Returns ``{"text", "removed", "removed_count"}``.  Used when feeding
    repository docs into a scan/verification prompt: such statements are not
    evidence.  A wrong statement must not be able to hide a flaw.
    """

    kept: list[str] = []
    removed: list[str] = []
    for line in str(text or "").splitlines():
        if _RISK_OR_SCOPE_STATEMENT_RE.search(line):
            removed.append(line.strip())
        else:
            kept.append(line)
    return {"text": "\n".join(kept), "removed": removed, "removed_count": len(removed)}


def _norm_phrase(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().casefold())


def assess_preconditions(
    preconditions: Iterable[Any],
    *,
    known_true: Iterable[str] = (),
    known_false: Iterable[str] = (),
) -> dict[str, Any]:
    """Score each precondition as ``met`` / ``not_met`` / ``not_shown``.

    A precondition is ``met`` when it matches an entry in ``known_true`` and
    ``not_met`` when it matches ``known_false``.  ``not_met`` only speaks about
    the deployment facts supplied here — an unmatched precondition stays
    ``not_shown``, never ``not_met``.
    """

    true_phrases = [_norm_phrase(x) for x in known_true if _norm_phrase(x)]
    false_phrases = [_norm_phrase(x) for x in known_false if _norm_phrase(x)]

    def matches(phrase: str, item: str) -> bool:
        return (
            phrase == item
            or (len(phrase) >= 4 and phrase in item)
            or (len(item) >= 4 and item in phrase)
        )

    rows: list[dict[str, str]] = []
    for raw in preconditions:
        text = raw.get("text") if isinstance(raw, Mapping) else raw
        item = _norm_phrase(text)
        if not item:
            continue
        status = "not_shown"
        if any(matches(phrase, item) for phrase in false_phrases):
            status = "not_met"
        elif any(matches(phrase, item) for phrase in true_phrases):
            status = "met"
        rows.append({"precondition": str(text), "status": status})
    if any(row["status"] == "not_met" for row in rows):
        overall = "not_met"
    elif rows and all(row["status"] == "met" for row in rows):
        overall = "met"
    else:
        overall = "not_shown"
    return {"overall": overall, "preconditions": rows}


__all__ = [
    "SECTIONS",
    "ThreatModel",
    "assess_preconditions",
    "load_threat_model",
    "not_wanted_veto",
    "parse_threat_model",
    "render_threat_model",
    "strip_scope_and_risk_statements",
    "validation_conditions",
    "write_template",
]
