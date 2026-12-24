"""Benchmark harness for audit flows (Cloudflare ``bench/`` model).

A case is one change to a repository with an expected outcome:

* positive kinds — ``intro`` (the commit that introduced a vulnerability),
  ``regress`` (the fix reversed), ``added`` (a new file in its vulnerable
  form): the review must report a finding that names the weakness;
* negative kinds — ``fix`` (the fix commit), ``benign`` (an ordinary commit),
  ``added-fixed`` (same file, fixed form): the review must report nothing.

An *arm* is one way to run the review (a skill revision, a model, a prompt
variant). ``evaluate_arm`` turns case predictions into detection rate, false
positive rate, precision and cost; ``compare_arms`` reports deltas so a skill
edit can be accepted only when numbers support it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

POSITIVE_KINDS = frozenset({"intro", "regress", "added"})
NEGATIVE_KINDS = frozenset({"fix", "benign", "added_fixed", "added-fixed"})
ALL_KINDS = POSITIVE_KINDS | NEGATIVE_KINDS | {"benign"}


@dataclass
class BenchCase:
    id: str
    group: str = ""
    kind: str = ""
    repo: str = ""
    summary: str = ""
    mechanism: str = ""
    locations: list[str] = field(default_factory=list)
    truth_keywords: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    @property
    def expected_finding(self) -> bool:
        return self.kind in POSITIVE_KINDS

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "group": self.group,
            "kind": self.kind,
            "repo": self.repo,
            "summary": self.summary,
            "mechanism": self.mechanism,
            "locations": list(self.locations),
            "truth_keywords": list(self.truth_keywords),
            "flags": list(self.flags),
        }


def _tokens(text: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9_]+", str(text or "").lower())
        if len(token) >= 3
    }


def case_matches(case: BenchCase, finding: Mapping[str, Any]) -> bool:
    """Whether ``finding`` identifies the weakness a positive case states.

    A match needs either a location hit (file path substring) plus one shared
    content word, or at least two shared truth keywords in title/description.
    """

    text = " ".join(
        str(finding.get(key) or "")
        for key in ("title", "description", "analysis", "root_cause", "file_path")
    )
    file_path = str(finding.get("file_path") or "").lower()
    location_hit = any(
        loc.lower() in file_path or file_path.endswith(loc.lower())
        for loc in case.locations
        if loc
    )
    keywords = [kw for kw in case.truth_keywords if kw]
    keyword_hits = sum(1 for kw in keywords if kw.lower() in text.lower())
    truth_overlap = len(
        _tokens(" ".join([case.summary, case.mechanism, " ".join(keywords)]))
        & _tokens(text)
    )
    if location_hit and truth_overlap >= 1:
        return True
    if keyword_hits >= 1 and truth_overlap >= 2:
        return True
    return truth_overlap >= 2 and bool(
        case.group and case.group.lower() in text.lower()
    )


def load_cases(directory: str | Path) -> list[BenchCase]:
    """Load case manifests (``*.json``) from ``directory``."""

    cases: list[BenchCase] = []
    base = Path(directory)
    for path in sorted(base.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, Mapping):
            continue
        if "cases" in data and isinstance(data["cases"], list):
            entries = data["cases"]
        else:
            entries = [data]
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            case_id = str(entry.get("id") or path.stem)
            truth = (
                entry.get("truth") if isinstance(entry.get("truth"), Mapping) else {}
            )
            locations = list(truth.get("locations") or entry.get("locations") or [])
            keywords = list(truth.get("keywords") or entry.get("truth_keywords") or [])
            if truth.get("summary"):
                keywords = keywords or [truth["summary"]]
            cases.append(
                BenchCase(
                    id=case_id,
                    group=str(entry.get("group") or ""),
                    kind=str(entry.get("kind") or ""),
                    repo=str(entry.get("repo") or ""),
                    summary=str(truth.get("summary") or entry.get("summary") or ""),
                    mechanism=str(
                        truth.get("mechanism") or entry.get("mechanism") or ""
                    ),
                    locations=[str(item) for item in locations],
                    truth_keywords=[str(item) for item in keywords],
                    flags=[str(item) for item in entry.get("flags") or []],
                )
            )
    return cases


def _summarize_arm(
    cases: list[BenchCase],
    predictions: Mapping[str, Iterable[Mapping[str, Any]]],
    *,
    cost: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    positives = [case for case in cases if case.expected_finding]
    negatives = [case for case in cases if not case.expected_finding]
    detected: list[str] = []
    missed: list[str] = []
    false_positives: list[str] = []
    true_negatives: list[str] = []
    for case in cases:
        found = [
            item for item in predictions.get(case.id, ()) if isinstance(item, Mapping)
        ]
        if case.expected_finding:
            if any(case_matches(case, item) for item in found):
                detected.append(case.id)
            else:
                missed.append(case.id)
        else:
            if found:
                false_positives.append(case.id)
            else:
                true_negatives.append(case.id)
    detection_rate = len(detected) / len(positives) if positives else 0.0
    fp_rate = len(false_positives) / len(negatives) if negatives else 0.0
    tp = len(detected)
    fp = len(false_positives)
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = detection_rate
    f1 = (
        (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    )
    return {
        "total": len(cases),
        "positives": len(positives),
        "negatives": len(negatives),
        "detected": detected,
        "missed": missed,
        "false_positives": false_positives,
        "true_negatives": true_negatives,
        "detection_rate": round(detection_rate, 4),
        "false_positive_rate": round(fp_rate, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "cost": dict(cost or {}),
    }


def evaluate_arm(
    cases: Iterable[BenchCase],
    predictions: Mapping[str, Iterable[Mapping[str, Any]]],
    *,
    cost: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute detection/FP/F1 metrics for one arm."""

    return _summarize_arm(list(cases), predictions, cost=cost)


def compare_arms(
    baseline: Mapping[str, Any], candidate: Mapping[str, Any]
) -> dict[str, Any]:
    """Deltas of candidate minus baseline for acceptance decisions."""

    keys = ("detection_rate", "false_positive_rate", "precision", "recall", "f1")
    deltas = {
        key: round(float(candidate.get(key, 0.0)) - float(baseline.get(key, 0.0)), 4)
        for key in keys
    }
    # A change is an improvement when detection does not drop, FP does not
    # rise, and at least one of detection/FP/F1 improved.
    better = (
        deltas["detection_rate"] >= 0
        and deltas["false_positive_rate"] <= 0
        and (
            deltas["detection_rate"] > 0
            or deltas["false_positive_rate"] < 0
            or deltas["f1"] > 0
        )
    )
    return {
        "baseline": {key: baseline.get(key) for key in keys},
        "candidate": {key: candidate.get(key) for key in keys},
        "deltas": deltas,
        "improved": bool(better),
    }


def evaluate_predictions_file(
    cases_dir: str | Path,
    predictions_path: str | Path,
) -> dict[str, Any]:
    """Convenience: load cases + a JSON predictions map and evaluate."""

    cases = load_cases(cases_dir)
    raw = json.loads(Path(predictions_path).read_text(encoding="utf-8"))
    if isinstance(raw, Mapping) and "predictions" in raw:
        raw = raw["predictions"]
    predictions = raw if isinstance(raw, Mapping) else {}
    return evaluate_arm(cases, predictions)


__all__ = [
    "ALL_KINDS",
    "NEGATIVE_KINDS",
    "POSITIVE_KINDS",
    "BenchCase",
    "case_matches",
    "compare_arms",
    "evaluate_arm",
    "evaluate_predictions_file",
    "load_cases",
]
