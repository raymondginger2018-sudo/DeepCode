"""Derived verdicts and three-lens verification panels (code-computed, not self-reported).

Design patterns re-implemented for DEEPCODE after studying Anthropic's
Claude Security plugin (proprietary; no text or code copied — ideas only):

* a verifier answers four fixed yes/no questions (present, ships, reachable,
  gain), each with a ``path:line`` citation; the verdict is *derived in code*
  from the answers — a "true positive" claim missing any YES is downgraded;
* a ``could_not_read`` answer must name an unopened file inside the scanned
  root or it is not accepted;
* three independent lenses (reachability / impact / defenses) vote; two
  agreeing votes carry the panel and the third vote is skipped when the
  outcome is already settled by two;
* a finding's severity is capped by what confirming verifiers support and a
  HIGH confidence becomes MEDIUM when the panel is not unanimous;
* the overall verification status is computed from the vote records and the
  findings digest — never asserted by the model that produced the findings.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

QUESTIONS: tuple[str, ...] = ("present", "ships", "reachable", "gain")
LENSES: tuple[str, ...] = ("reachability", "impact", "defenses")
ANSWER_VALUES: tuple[str, ...] = ("yes", "no", "could_not_read")
VERDICTS: tuple[str, ...] = ("true_positive", "false_positive", "could_not_read")
SEVERITIES: tuple[str, ...] = ("low", "medium", "high", "critical")
SEVERITY_RANK = {name: index for index, name in enumerate(SEVERITIES)}
CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}
PANEL_VOTER_COUNT = 3
PANEL_KEEP_QUORUM = 2

PANEL_VERIFIER_PROMPT = (
    "You are reviewing one candidate finding under a single lens. Your task is to try to "
    "refute the candidate; it survives only if you cannot. Answer the four questions "
    "present / ships / reachable / gain with yes, no or could_not_read, and cite a "
    "path:line for each answer. Default to false_positive. A comment or document that "
    "merely claims safety is not a mitigation. If the answer depends on running code, "
    "answer could_not_read and name the file you could not open. Do not raise severity "
    "beyond what the cited evidence supports."
)

_CITATION_RE = re.compile(r"^.+:\d+$")


def _normalize_answer(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "true": "yes",
        "false": "no",
        "unread": "could_not_read",
        "unknown": "could_not_read",
    }
    raw = aliases.get(raw, raw)
    return raw if raw in ANSWER_VALUES else "could_not_read"


def _normalize_verdict(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "confirmed": "true_positive",
        "keep": "true_positive",
        "rejected": "false_positive",
        "drop": "false_positive",
        "refuted": "false_positive",
        "unresolved": "could_not_read",
    }
    raw = aliases.get(raw, raw)
    return raw


def derive_verdict(
    answers: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """Derive the verdict from the four answers.  Any submitted verdict is ignored."""

    if isinstance(answers, Mapping):
        by_question = {str(k).strip().lower(): v for k, v in answers.items()}
    else:
        by_question = {}
        for item in answers or []:
            if isinstance(item, Mapping):
                by_question[str(item.get("question") or "").strip().lower()] = item
    normalized: dict[str, dict[str, Any]] = {}
    for question in QUESTIONS:
        raw = by_question.get(question)
        if isinstance(raw, Mapping):
            answer = _normalize_answer(raw.get("answer"))
            citation = str(raw.get("citation") or raw.get("evidence") or "").strip()
        else:
            answer = _normalize_answer(raw)
            citation = ""
        normalized[question] = {"answer": answer, "citation": citation}

    missing_citation = [
        q
        for q in QUESTIONS
        if normalized[q]["answer"] == "yes"
        and not _CITATION_RE.match(normalized[q]["citation"])
    ]
    unreadable = [q for q in QUESTIONS if normalized[q]["answer"] == "could_not_read"]

    if unreadable:
        evidence_unopened = [
            normalized[q]["citation"] for q in unreadable if normalized[q]["citation"]
        ]
        inside = None
        if root is not None:
            inside = bool(evidence_unopened) and all(
                _is_inside_root(path, root) for path in evidence_unopened
            )
        if root is not None and not inside:
            return {
                "verdict": "false_positive",
                "answers": normalized,
                "reason": "could_not_read without an unopened file inside the scanned root",
                "unopened_files": evidence_unopened,
            }
        return {
            "verdict": "could_not_read",
            "answers": normalized,
            "reason": "verifier could not read a file on the evidence path",
            "unopened_files": evidence_unopened,
        }

    if (
        all(normalized[q]["answer"] == "yes" for q in QUESTIONS)
        and not missing_citation
    ):
        return {
            "verdict": "true_positive",
            "answers": normalized,
            "reason": "all four questions answered yes with file:line citations",
            "unopened_files": [],
        }
    if all(normalized[q]["answer"] == "yes" for q in QUESTIONS):
        return {
            "verdict": "false_positive",
            "answers": normalized,
            "reason": "yes answers lack path:line citations: "
            + ", ".join(missing_citation),
            "unopened_files": [],
        }
    failed = [q for q in QUESTIONS if normalized[q]["answer"] != "yes"]
    return {
        "verdict": "false_positive",
        "answers": normalized,
        "reason": "not all four questions answered yes: " + ", ".join(failed),
        "unopened_files": [],
    }


def _is_inside_root(path_text: str, root: str | Path) -> bool:
    candidate = (
        str(path_text).rsplit(":", 1)[0]
        if path_text.count(":") and path_text.rsplit(":", 1)[-1].isdigit()
        else path_text
    )
    try:
        base = Path(root).resolve()
        resolved = (
            (base / candidate).resolve()
            if not Path(candidate).is_absolute()
            else Path(candidate).resolve()
        )
        resolved.relative_to(base)
        return True
    except (OSError, ValueError):
        return False


@dataclass
class LensVote:
    lens: str
    verdict: str
    severity: str = ""
    confidence: str = "medium"
    derived: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lens": self.lens,
            "verdict": self.verdict,
            "severity": self.severity,
            "confidence": self.confidence,
            "derived": self.derived,
        }


def normalize_vote(
    vote: Mapping[str, Any], *, root: str | Path | None = None
) -> LensVote | None:
    """Build one lens vote from raw payload; the verdict is always re-derived."""

    lens = str(vote.get("lens") or "").strip().lower()
    if lens not in LENSES:
        return None
    derived = (
        derive_verdict(vote.get("answers"), root=root)
        if vote.get("answers") is not None
        else None
    )
    verdict = derived["verdict"] if derived else _normalize_verdict(vote.get("verdict"))
    if verdict not in VERDICTS:
        verdict = "could_not_read"
    severity = str(vote.get("severity") or "").strip().lower()
    if severity not in SEVERITIES:
        severity = ""
    confidence = str(vote.get("confidence") or "medium").strip().lower()
    if confidence not in CONFIDENCE_RANK:
        confidence = "medium"
    return LensVote(
        lens=lens,
        verdict=verdict,
        severity=severity,
        confidence=confidence,
        derived=derived,
    )


def third_vote_settles(votes: Sequence[LensVote]) -> dict[str, Any]:
    """After two valid votes, is the outcome identical for every possible third?"""

    valid = [v if isinstance(v, LensVote) else normalize_vote(v) for v in votes]
    valid = [v for v in valid if v is not None]
    if len(valid) < 2:
        return {"settled": False, "outcome": None, "reason": "fewer than two votes"}
    keep = sum(1 for v in valid if v.verdict == "true_positive")
    drop = sum(1 for v in valid if v.verdict == "false_positive")
    if keep >= PANEL_KEEP_QUORUM:
        return {
            "settled": True,
            "outcome": "keep",
            "reason": "two confirming votes reach quorum",
        }
    if drop >= PANEL_KEEP_QUORUM:
        return {"settled": True, "outcome": "drop", "reason": "two refuting votes"}
    return {
        "settled": False,
        "outcome": None,
        "reason": "split vote; third lens required",
    }


def tally_panel(
    votes: Sequence[Mapping[str, Any] | LensVote], *, root: str | Path | None = None
) -> dict[str, Any]:
    """Count lens votes: keep requires a complete panel with a true-positive quorum."""

    normalized: list[LensVote] = []
    seen_lenses: set[str] = set()
    for item in votes:
        lens_vote = (
            item if isinstance(item, LensVote) else normalize_vote(item, root=root)
        )
        if lens_vote is None or lens_vote.lens in seen_lenses:
            continue
        seen_lenses.add(lens_vote.lens)
        normalized.append(lens_vote)
    keep = sum(1 for v in normalized if v.verdict == "true_positive")
    drop = sum(1 for v in normalized if v.verdict == "false_positive")
    unreadable = sum(1 for v in normalized if v.verdict == "could_not_read")
    panel_complete = (
        len(normalized) >= PANEL_KEEP_QUORUM and (keep + drop) >= PANEL_KEEP_QUORUM
    )
    keep_finding = panel_complete and keep >= PANEL_KEEP_QUORUM
    if keep_finding:
        outcome = "keep"
    elif drop >= PANEL_KEEP_QUORUM:
        outcome = "drop"
    else:
        outcome = "pending"
    return {
        "votes": [v.to_dict() for v in normalized],
        "vote_count": len(normalized),
        "keep": keep,
        "drop": drop,
        "could_not_read": unreadable,
        "panel_complete": panel_complete,
        "keep_finding": keep_finding,
        "outcome": outcome,
        "third_vote_optional": bool(third_vote_settles(normalized)["settled"])
        if len(normalized) == 2
        else False,
    }


def grade_finding(
    *,
    submitted_severity: str,
    submitted_confidence: str,
    panel: Mapping[str, Any],
) -> dict[str, Any]:
    """Cap severity at the confirming panel median; non-unanimous HIGH -> MEDIUM."""

    votes = [v for v in panel.get("votes") or [] if v.get("verdict") == "true_positive"]
    submitted = str(submitted_severity or "").strip().lower()
    if submitted not in SEVERITIES:
        submitted = "medium"
    ranks = sorted(
        SEVERITY_RANK[v["severity"]]
        for v in votes
        if v.get("severity") in SEVERITY_RANK
    )
    severity = submitted
    floor_note = ""
    if len(ranks) >= 2:
        median_rank = ranks[len(ranks) // 2]
        median_sev = SEVERITIES[median_rank]
        if SEVERITY_RANK[submitted] > median_rank:
            severity = median_sev
            floor_note = f"severity capped at panel median ({median_sev})"
    confidence = str(submitted_confidence or "").strip().lower()
    if confidence not in CONFIDENCE_RANK:
        confidence = "medium"
    verdicts = {v.get("verdict") for v in panel.get("votes") or []}
    unanimous = len(verdicts) == 1 and bool(verdicts)
    if confidence == "high" and not unanimous:
        confidence = "medium"
    return {
        "severity": severity,
        "confidence": confidence,
        "severity_capped": bool(floor_note),
        "note": floor_note,
        "panel_unanimous": unanimous,
    }


def verification_summary(
    candidate_panels: Sequence[Mapping[str, Any]],
    *,
    findings_digest: str,
    recorded_digest: str,
) -> dict[str, Any]:
    """Code-computed verification status over every candidate in the run.

    ``verified`` requires: at least one candidate, every candidate has a
    complete panel at keep/drop outcome with no pending vote, no refusal and no
    could_not_read vote, and the recorded findings digest matches the
    recomputed digest.
    """

    reasons: list[str] = []
    if not candidate_panels:
        reasons.append("no candidate panels recorded")
    if not findings_digest or findings_digest != recorded_digest:
        reasons.append("findings digest mismatch")
    for panel in candidate_panels:
        cid = str(panel.get("candidate_id") or "<unknown>")
        if panel.get("refused"):
            reasons.append(f"{cid}: panel refused")
            continue
        if panel.get("pending"):
            reasons.append(f"{cid}: panel pending")
            continue
        tally = tally_panel(panel.get("votes") or [])
        if tally["could_not_read"]:
            reasons.append(f"{cid}: could_not_read vote present")
        if not tally["panel_complete"]:
            reasons.append(f"{cid}: panel incomplete")
        if tally["outcome"] == "pending":
            reasons.append(f"{cid}: no quorum outcome")
    verified = not reasons
    return {
        "status": "verified" if verified else "incomplete",
        "candidates": len(candidate_panels),
        "reasons": reasons,
    }


def canonical_digest(findings: Sequence[Mapping[str, Any]]) -> str:
    text = json.dumps(
        [dict(f) for f in findings],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


__all__ = [
    "ANSWER_VALUES",
    "CONFIDENCE_RANK",
    "LENSES",
    "PANEL_KEEP_QUORUM",
    "PANEL_VERIFIER_PROMPT",
    "PANEL_VOTER_COUNT",
    "QUESTIONS",
    "SEVERITIES",
    "VERDICTS",
    "LensVote",
    "canonical_digest",
    "derive_verdict",
    "grade_finding",
    "normalize_vote",
    "tally_panel",
    "third_vote_settles",
    "verification_summary",
]
