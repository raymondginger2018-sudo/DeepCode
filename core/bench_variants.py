"""Prompt-ablation benchmark helpers: variant builder, cached judge, panel.

Borrowed from Cloudflare ``bench/README.md``: variants are edits against exact
anchors (``assert text.count(anchor) == 1``); metrics separate ``recall`` from
``full+noted`` (difference = reporting-rule cost); a multi-checker panel
confirms only if all confirm, refutes on one refute, and takes the lowest
severity; judge results are cached by content key; rate-limit budget shrink
recovers over time.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

SEVERITY_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


def apply_variant(
    text: str, edits: list[tuple[str, str]], *, anchor: str | None = None
) -> str:
    """Apply exact-once replacements to a prompt/skill copy."""

    if anchor is not None and text.count(anchor) != 1:
        raise ValueError(f"anchor must appear exactly once, found {text.count(anchor)}")
    out = text
    for old, new in edits:
        count = out.count(old)
        if count != 1:
            raise ValueError(f"edit anchor must appear exactly once, found {count}: {old[:40]!r}")
        out = out.replace(old, new)
    return out


def judge_cache_key(*parts: Any) -> str:
    """Generic varargs cache key (``bench_protocol.judge_cache_key`` is the
    truth/findings-specific sibling from R4)."""

    h = hashlib.sha256()
    for part in parts:
        h.update(str(part).encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()[:24]


# R4 consolidation: one JudgeCache implementation for both bench rounds.
from core.bench_protocol import JudgeCache


def panel_verdict(verdicts: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine checker verdicts: all confirm -> confirmed; one refute -> refuted."""

    if not verdicts:
        return {"verdict": "unverified", "severity": "", "checkers": 0}
    decisions = [str(v.get("verdict", "")).lower() for v in verdicts]
    if any(d in {"refute", "refuted", "reject", "false_positive"} for d in decisions):
        verdict = "refuted"
    elif all(d in {"confirm", "confirmed", "true_positive"} for d in decisions):
        verdict = "confirmed"
    else:
        verdict = "unverified"
    severities = [str(v.get("severity", "info")).lower() for v in verdicts]
    severity = min(severities, key=lambda s: SEVERITY_ORDER.get(s, 0))
    return {"verdict": verdict, "severity": severity, "checkers": len(verdicts)}


def reporting_cost_metrics(
    *, recall: int, full_or_noted: int, total_truth: int, cost: float = 0.0
) -> dict[str, Any]:
    """Separate recall from full+noted to expose reporting-rule cost."""

    return {
        "recall": round(recall / total_truth, 4) if total_truth else 0.0,
        "full_plus_noted": round(full_or_noted / total_truth, 4) if total_truth else 0.0,
        "reporting_rule_cost": max(0, full_or_noted - recall),
        "cost": cost,
    }


def budget_after_429(current_tpm: float, *, floor_fraction: float = 0.25) -> float:
    """Cut shared TPM budget to 70% on a 429, never below the 25% floor."""

    return max(current_tpm * floor_fraction, current_tpm * 0.7)


@dataclass
class SharedBudget:
    tpm: float = 600_000.0
    floor_fraction: float = 0.25
    recover_per_hour: float = 0.1

    def on_rate_limit(self) -> float:
        self.tpm = budget_after_429(self.tpm, floor_fraction=self.floor_fraction)
        return self.tpm

    def recover(self, hours: float) -> float:
        self.tpm = min(self.tpm * (1 + self.recover_per_hour * hours), 600_000.0)
        return self.tpm


def evaluate_variant(
    *,
    name: str,
    predictions: list[dict[str, Any]],
    truth: list[dict[str, Any]],
    judge: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    cache: JudgeCache | None = None,
    prompt_version: str = "v1",
    grader_model: str = "judge",
) -> dict[str, Any]:
    """Score one arm with cached judging and panel-style severity."""

    cache = cache or JudgeCache()
    recall = 0
    full_or_noted = 0
    cost = 0.0
    for t in truth:
        key = judge_cache_key(t.get("id"), "ALL", prompt_version, grader_model)
        cached = cache.get(key)
        matching = [p for p in predictions if p.get("id") == t.get("id")]
        if cached is not None:
            verdict = cached
        else:
            verdicts = [judge(t, p) for p in matching]
            verdict = panel_verdict(verdicts) if verdicts else {"verdict": "refuted", "severity": "info"}
            cache.put(key, verdict)
        if verdict["verdict"] == "confirmed":
            recall += 1
        if verdict["verdict"] in {"confirmed", "noted"}:
            full_or_noted += 1
        cost += float(verdict.get("cost", 0.0))
    metrics = reporting_cost_metrics(
        recall=recall, full_or_noted=full_or_noted, total_truth=len(truth), cost=cost
    )
    metrics["arm"] = name
    return metrics
