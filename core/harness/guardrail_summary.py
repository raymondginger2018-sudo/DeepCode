"""Unified guardrail summary for the LLM proxy layer (DefenseClaw-style).

DEEPCODE already has three soft, observe-only guards: MCP tool-description
scanning, response-side tool-call anomaly scoring, and skill hygiene audit.
This module turns their individual verdicts into one operator-facing summary:

* ``tool_descriptions`` — suspicious MCP descriptions (labels + counts);
* ``tool_calls`` — flagged calls with their reasons and scores;
* ``skills`` — hygiene/unicode/pin findings from ``scripts/skill_audit.py``;
* ``verdict`` — ``clean`` / ``review`` / ``attention`` (never blocks).

It never mutates behaviour and never contacts the network: it is a reporting
surface for the guardrail layer.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

VERDICT_CLEAN = "clean"
VERDICT_REVIEW = "review"
VERDICT_ATTENTION = "attention"


@dataclass
class GuardrailSummary:
    tool_descriptions: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    skills: list[dict[str, Any]] = field(default_factory=list)
    other: list[dict[str, Any]] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        if self.tool_calls or self.skills:
            return VERDICT_ATTENTION
        if self.tool_descriptions or self.other:
            return VERDICT_REVIEW
        return VERDICT_CLEAN

    @property
    def counts(self) -> dict[str, int]:
        return {
            "tool_descriptions": len(self.tool_descriptions),
            "tool_calls": len(self.tool_calls),
            "skills": len(self.skills),
            "other": len(self.other),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "counts": self.counts,
            "tool_descriptions": list(self.tool_descriptions),
            "tool_calls": list(self.tool_calls),
            "skills": list(self.skills),
            "other": list(self.other),
        }


def summarize_tool_descriptions(descriptions: Iterable[tuple[str, str] | Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Scan MCP tool descriptions; returns one record per suspicious tool."""

    from core.harness.tool_description_scan import scan_description

    findings: list[dict[str, Any]] = []
    for item in descriptions:
        if isinstance(item, Mapping):
            name = str(item.get("name") or item.get("tool") or "")
            text = str(item.get("description") or item.get("text") or "")
        else:
            name, text = item[0], item[1]
        score, labels = scan_description(str(text or ""))
        if score <= 0 and not labels:
            continue
        findings.append(
            {"tool": str(name), "score": int(score), "labels": list(labels)}
        )
    return findings


def summarize_tool_calls(calls: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Score tool calls with the response-side anomaly scorer (observe only).

    Each item is ``{"name": str, "arguments": mapping}`` or a precomputed
    ``{"name", "score", "flagged", "reasons"}`` record (passed through).
    """

    from core.harness.toolcall_anomaly import SessionProfile, score_tool_call

    profile = SessionProfile()
    records: list[dict[str, Any]] = []
    for call in calls:
        if "flagged" in call and "score" in call:
            if call.get("flagged"):
                records.append(dict(call))
            continue
        name = str(call.get("name") or "")
        arguments = call.get("arguments")
        if not isinstance(arguments, Mapping):
            arguments = {}
        try:
            result = score_tool_call(name, arguments, session=profile)
        except Exception:  # noqa: BLE001 - a guardrail report never fails a run
            logger.debug("guardrail: score_tool_call failed for {}", name)
            continue
        if result.flagged:
            records.append(
                {
                    "name": name,
                    "score": round(float(result.score), 4),
                    "flagged": True,
                    "reasons": list(result.reasons),
                }
            )
    return records


def summarize_skills(skill_findings: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Normalise skill audit findings into one list."""

    out: list[dict[str, Any]] = []
    for item in skill_findings:
        record = dict(item)
        record.setdefault("kind", "skill")
        out.append(record)
    return out


def build_summary(
    *,
    tool_descriptions: Iterable[tuple[str, str] | Mapping[str, Any]] = (),
    tool_calls: Iterable[Mapping[str, Any]] = (),
    skills: Iterable[Mapping[str, Any]] = (),
    other: Iterable[Mapping[str, Any]] = (),
) -> GuardrailSummary:
    """Aggregate all guardrail observations into one summary."""

    return GuardrailSummary(
        tool_descriptions=summarize_tool_descriptions(tool_descriptions),
        tool_calls=summarize_tool_calls(tool_calls),
        skills=summarize_skills(skills),
        other=[dict(item) for item in other],
    )


def _collect_skill_findings(root: str | None = None) -> list[dict[str, Any]]:
    """Best-effort skill hygiene findings via ``scripts/skill_audit.py``."""

    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "skill_audit.py"
    if not script.is_file():
        return []
    try:
        spec = importlib.util.spec_from_file_location("_skill_audit", script)
        if spec is None or spec.loader is None:
            return []
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001
        return []
    out: list[dict[str, Any]] = []
    try:
        if hasattr(module, "audit_unicode_instructions"):
            roots = [Path(root)] if root else []
            if roots:
                for name, text, label in module.audit_unicode_instructions(roots):
                    out.append({"skill": name, "file": text, "issue": label})
        if hasattr(module, "audit_pins"):
            for item in module.audit_pins() or []:
                out.append(dict(item) if isinstance(item, Mapping) else {"issue": str(item)})
    except Exception:  # noqa: BLE001
        return out
    return out


__all__ = [
    "VERDICT_ATTENTION",
    "VERDICT_CLEAN",
    "VERDICT_REVIEW",
    "GuardrailSummary",
    "build_summary",
    "summarize_skills",
    "summarize_tool_calls",
    "summarize_tool_descriptions",
]
