"""Veritas-style replication harness around CLI coding agents.

Distilled from the Veritas replication framework (arXiv 2607.02931) — a
domain-agnostic loop that asks a *separate* CLI coding agent (Claude Code,
Codex, Gemini CLI, DEEPCODE) to reproduce a paper's claims and then grades
the run with deterministic rules plus fresh-context comparator judgments:

- **Claims are extracted first and withheld.** Analysis turns the paper into a
  structured claim set (scalar / scalar-range / table / qualitative / figure;
  headline weight 3, supporting weight 2). The replication agent only ever sees
  claim IDs and expected output shapes — never the reported values.
- **Plan -> replicate -> manager loop.** A plan lists ordered steps, each naming
  the claim IDs it serves and the outputs it should produce. After a replicate
  round, deterministic checks read the run log (every step executed, exit codes,
  declared output files exist, repeated commands => stuck loop, fix count,
  wall-clock); a separate manager agent turns checks + transcript into a
  structured verdict ``accept`` / ``revise`` with a directive. Revise targets
  the replicate step (or the plan when the plan is blamed). The loop is
  bounded by a hard iteration cap and stops early when checks stop improving
  and the directive is unchanged.
- **Score = weighted mean over applicable claims.** status match=1.0,
  partial=0.5, no match / not attempted=0.0, not applicable excluded; weight
  is summed over applicable claims only.
- **Fix severity + faithfulness checklist** are recorded alongside the score so
  a run that "matches" by cheating is visible in the trajectory metrics
  (constant-origin rule: every numerical constant is paper-stated or computed
  at runtime).

Stdlib only; injectable ``manager_fn`` / ``judge`` callbacks; deterministic.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

INPUT_MODES = ("full", "paper-only", "repo-only")
CLAIM_TYPES = ("scalar", "scalar-range", "table", "qualitative", "figure")
CLAIM_IMPORTANCE = ("headline", "supporting")
IMPORTANCE_WEIGHTS = {"headline": 3.0, "supporting": 2.0}
VERDICT_STATUSES = ("match", "partial", "no match", "not attempted", "not applicable")
STATUS_VALUES = {
    "match": 1.0,
    "partial": 0.5,
    "no match": 0.0,
    "not attempted": 0.0,
    "not applicable": 0.0,
}
FIX_SEVERITIES = ("minor", "major", "critical")
MANAGER_DECISIONS = ("accept", "revise")
REVISE_TARGETS = ("replicate", "plan", "none")


# --- claims ----------------------------------------------------------------


@dataclass
class Claim:
    """One testable statement from the paper; ``reported_value`` is withheld."""

    claim_id: str
    claim_type: str
    statement: str
    reported_value: Any = None
    importance: str = "supporting"
    value_uncertainty: float | None = None
    unit: str = ""
    source_location: str = ""

    def __post_init__(self) -> None:
        if self.claim_type not in CLAIM_TYPES:
            raise ValueError(f"unknown claim_type: {self.claim_type!r}")
        if self.importance not in CLAIM_IMPORTANCE:
            raise ValueError(f"unknown importance: {self.importance!r}")

    def weight(self) -> float:
        return IMPORTANCE_WEIGHTS[self.importance]

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "claim_type": self.claim_type,
            "statement": self.statement,
            "reported_value": self.reported_value,
            "importance": self.importance,
            "value_uncertainty": self.value_uncertainty,
            "unit": self.unit,
            "source_location": self.source_location,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Claim:
        return cls(
            claim_id=str(data["claim_id"]),
            claim_type=str(data["claim_type"]),
            statement=str(data.get("statement", "")),
            reported_value=data.get("reported_value"),
            importance=str(data.get("importance", "supporting")),
            value_uncertainty=data.get("value_uncertainty"),
            unit=str(data.get("unit", "")),
            source_location=str(data.get("source_location", "")),
        )


def withheld_claim_view(claims: list[Claim]) -> list[dict[str, Any]]:
    """What the replication / manager agents may see: IDs, types, weights only."""
    return [
        {
            "claim_id": claim.claim_id,
            "claim_type": claim.claim_type,
            "importance": claim.importance,
        }
        for claim in claims
    ]


def find_reported_value_leaks(text: str, claims: list[Claim]) -> list[dict[str, str]]:
    """Report every place a withheld reported value appears verbatim in ``text``."""
    leaks: list[dict[str, str]] = []
    if not text:
        return leaks
    for claim in claims:
        if claim.reported_value is None:
            continue
        value = claim.reported_value
        needles = [str(value)]
        if isinstance(value, (list, tuple)) and len(value) == 2:
            needles.extend(str(part) for part in value)
        for needle in needles:
            if len(needle) >= 2 and needle in text:
                leaks.append({"claim_id": claim.claim_id, "value": needle})
    return leaks


def redact_reported_values(text: str, claims: list[Claim]) -> str:
    """Replace withheld values in a prompt with a placeholder."""
    for leak in find_reported_value_leaks(text, claims):
        text = text.replace(leak["value"], "[withheld]")
    return text


def validate_input_mode(
    mode: str, *, has_paper: bool, has_repo: bool
) -> dict[str, Any]:
    errors: list[str] = []
    if mode not in INPUT_MODES:
        errors.append(f"unknown input mode: {mode!r}")
    elif mode == "full" and not (has_paper and has_repo):
        errors.append("full mode needs both a paper and a repository")
    elif mode == "paper-only" and not has_paper:
        errors.append("paper-only mode needs a paper")
    elif mode == "repo-only" and not has_repo:
        errors.append("repo-only mode needs a repository (claims come from README)")
    return {"ok": not errors, "errors": errors}


# --- plan ------------------------------------------------------------------


@dataclass
class ReplicationStep:
    step_id: str
    description: str
    claim_ids: list[str] = field(default_factory=list)
    expected_outputs: list[dict[str, Any]] = field(default_factory=list)
    command: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "description": self.description,
            "claim_ids": list(self.claim_ids),
            "expected_outputs": [dict(item) for item in self.expected_outputs],
            "command": self.command,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReplicationStep:
        return cls(
            step_id=str(data["step_id"]),
            description=str(data.get("description", "")),
            claim_ids=[str(item) for item in data.get("claim_ids", [])],
            expected_outputs=[dict(item) for item in data.get("expected_outputs", [])],
            command=str(data.get("command", "")),
        )


@dataclass
class ReplicationPlan:
    steps: list[ReplicationStep] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"steps": [step.to_dict() for step in self.steps]}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReplicationPlan:
        return cls(
            steps=[ReplicationStep.from_dict(item) for item in data.get("steps", [])]
        )

    def validate(self, claims: list[Claim]) -> dict[str, Any]:
        errors: list[str] = []
        warnings: list[str] = []
        claim_ids = {claim.claim_id for claim in claims}
        seen_steps: set[str] = set()
        served: set[str] = set()
        for step in self.steps:
            if step.step_id in seen_steps:
                errors.append(f"duplicate step id: {step.step_id}")
            seen_steps.add(step.step_id)
            for cid in step.claim_ids:
                if cid not in claim_ids:
                    errors.append(f"{step.step_id}: unknown claim id {cid}")
                served.add(cid)
            if not step.claim_ids:
                warnings.append(f"{step.step_id}: serves no claim")
        unserved = sorted(claim_ids - served)
        for cid in unserved:
            warnings.append(f"claim {cid} is served by no step")
        return {"ok": not errors, "errors": errors, "warnings": warnings}


def render_plan_for_agent(plan: ReplicationPlan, claims: list[Claim]) -> str:
    """Render the plan for the replication agent; reported values are withheld."""
    claim_by_id = {claim.claim_id: claim for claim in claims}
    lines = ["## Replication plan (claim IDs only — reported values are withheld)"]
    for step in plan.steps:
        lines.append(f"### Step {step.step_id}: {step.description}")
        for cid in step.claim_ids:
            claim = claim_by_id.get(cid)
            kind = claim.claim_type if claim else "unknown"
            lines.append(
                f"- serves {cid} ({kind}); expected output form: {_output_form(step)}"
            )
        if step.command:
            lines.append(f"- suggested command: {step.command}")
    text = "\n".join(lines)
    return redact_reported_values(text, claims)


def _output_form(step: ReplicationStep) -> str:
    parts: list[str] = []
    for item in step.expected_outputs:
        path = item.get("path", "?")
        fields = item.get("fields")
        if fields:
            parts.append(f"{path} [{', '.join(str(f) for f in fields)}]")
        else:
            parts.append(str(path))
    return "; ".join(parts) if parts else "file path in working dir"


# --- deterministic execution checks ---------------------------------------


def evaluate_execution(
    plan: ReplicationPlan,
    run_log: list[dict[str, Any]],
    *,
    exists_fn: Callable[[str], bool] | None = None,
    stuck_repeat_threshold: int = 3,
    max_fixes_total: int = 8,
) -> dict[str, Any]:
    """Deterministic manager-side checks derived from the run log.

    ``run_log`` entries: ``{step_id, command, exit_code, duration_s?,
    output_files?: [paths], kind?: "run"|"fix", fix_severity?}``.
    """
    exists = exists_fn or (lambda path: Path(path).exists())
    planned_ids = [step.step_id for step in plan.steps]
    executed_ids = {
        entry.get("step_id") for entry in run_log if entry.get("kind", "run") == "run"
    }
    missing_steps = [sid for sid in planned_ids if sid not in executed_ids]

    exit_failures = [
        entry.get("step_id")
        for entry in run_log
        if entry.get("kind", "run") == "run" and entry.get("exit_code", 0) != 0
    ]

    missing_outputs: list[str] = []
    for step in plan.steps:
        declared = [
            str(item.get("path")) for item in step.expected_outputs if item.get("path")
        ]
        for rel in declared:
            if not exists(rel) and rel not in missing_outputs:
                missing_outputs.append(rel)
    for entry in run_log:
        for rel in entry.get("output_files", []) or []:
            rel = str(rel)
            if not exists(rel) and rel not in missing_outputs:
                missing_outputs.append(rel)

    commands = [
        str(entry.get("command", "")).strip()
        for entry in run_log
        if entry.get("kind", "run") == "run" and entry.get("command")
    ]
    repeated: list[str] = []
    streak = 1
    for previous, current in pairwise(commands):
        if current == previous:
            streak += 1
            if streak >= stuck_repeat_threshold and current not in repeated:
                repeated.append(current)
        else:
            streak = 1
    stuck_loop = bool(repeated)

    fixes = [entry for entry in run_log if entry.get("kind") == "fix"]
    wall_clock_s = 0.0
    for entry in run_log:
        duration = entry.get("duration_s")
        if isinstance(duration, (int, float)):
            wall_clock_s += float(duration)
    started = [
        float(e["started_at"])
        for e in run_log
        if isinstance(e.get("started_at"), (int, float))
    ]
    finished = [
        float(e["finished_at"])
        for e in run_log
        if isinstance(e.get("finished_at"), (int, float))
    ]
    if started and finished and wall_clock_s == 0.0:
        wall_clock_s = max(0.0, max(finished) - min(started))

    checks = {
        "all_steps_executed": not missing_steps,
        "all_exit_zero": not exit_failures,
        "declared_outputs_present": not missing_outputs,
        "stuck_loop": not stuck_loop,
        "fix_count": len(fixes),
        "fix_budget_ok": len(fixes) <= max_fixes_total,
        "wall_clock_s": round(wall_clock_s, 3),
    }
    issues: list[str] = []
    if missing_steps:
        issues.append("planned steps not executed: " + ", ".join(missing_steps))
    if exit_failures:
        issues.append(
            "non-zero exit codes: " + ", ".join(str(x) for x in exit_failures)
        )
    if missing_outputs:
        issues.append("declared output files missing: " + ", ".join(missing_outputs))
    if repeated:
        issues.append("repeated command (stuck loop): " + "; ".join(repeated))
    if not checks["fix_budget_ok"]:
        issues.append(f"fix budget exceeded ({len(fixes)} > {max_fixes_total})")
    passed = (
        checks["all_steps_executed"]
        and checks["all_exit_zero"]
        and checks["declared_outputs_present"]
        and not stuck_loop
    )
    return {"checks": checks, "issues": issues, "passed": passed}


# --- manager loop ----------------------------------------------------------


@dataclass
class ManagerVerdict:
    decision: str
    directive: str = ""
    target: str = "none"

    def __post_init__(self) -> None:
        if self.decision not in MANAGER_DECISIONS:
            raise ValueError(f"unknown decision: {self.decision!r}")
        if self.target not in REVISE_TARGETS:
            raise ValueError(f"unknown target: {self.target!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "directive": self.directive,
            "target": self.target,
        }


def decide_from_checks(checks: dict[str, Any]) -> ManagerVerdict:
    """Deterministic fallback when no manager agent is attached."""
    if checks.get("passed"):
        return ManagerVerdict(
            decision="accept", directive="all execution checks passed", target="none"
        )
    issues = checks.get("issues") or ["execution checks failed"]
    return ManagerVerdict(
        decision="revise", directive="; ".join(issues), target="replicate"
    )


def manager_prompt(checks: dict[str, Any], transcript: str = "") -> str:
    """Prompt handed to the separate manager agent (checks + transcript only)."""
    lines = [
        "You are the replication manager. Decide accept or revise for the round.",
        "You never see the paper's reported values; judge only the execution evidence.",
        "## Deterministic checks",
        json.dumps(checks, ensure_ascii=False, indent=2),
        "## Transcript",
        transcript.strip() or "(empty)",
        "## Output format",
        (
            'Reply with JSON: {"decision": "accept"|"revise", "directive": "...", '
            '"target": "replicate"|"plan"|"none"}'
        ),
    ]
    return "\n".join(lines)


@dataclass
class ManagerLoopOutcome:
    accepted: bool
    stop_reason: str
    iterations: int
    final_verdict: ManagerVerdict
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "stop_reason": self.stop_reason,
            "iterations": self.iterations,
            "final_verdict": self.final_verdict.to_dict(),
            "history": list(self.history),
        }


def run_manager_loop(
    checks_provider: Callable[[int, ManagerVerdict | None], dict[str, Any]],
    manager_fn: Callable[[dict[str, Any], int], ManagerVerdict] | None = None,
    *,
    max_iterations: int = 3,
    max_no_improvement: int = 2,
) -> ManagerLoopOutcome:
    """Drive the accept/revise loop with a hard cap and an early-stop rule.

    ``checks_provider(iteration, previous_verdict)`` returns the checks dict for
    that round (the caller performs the replicate/plan revision in between).
    The loop stops when the manager accepts, when the hard cap is reached, or
    when checks stop improving while the directive is unchanged.
    """
    manager = manager_fn or (lambda checks, _iteration: decide_from_checks(checks))
    history: list[dict[str, Any]] = []
    previous_verdict: ManagerVerdict | None = None
    previous_signature: tuple[Any, ...] | None = None
    no_improvement = 0
    verdict = ManagerVerdict(
        decision="revise", directive="no round executed", target="none"
    )
    for iteration in range(1, max_iterations + 1):
        checks = checks_provider(iteration, previous_verdict)
        verdict = manager(checks, iteration)
        issues = list(checks.get("issues") or [])
        passed = bool(checks.get("passed"))
        history.append(
            {
                "iteration": iteration,
                "passed": passed,
                "issues": issues,
                "decision": verdict.decision,
                "directive": verdict.directive,
                "target": verdict.target,
            }
        )
        previous_verdict = verdict
        if verdict.decision == "accept":
            return ManagerLoopOutcome(True, "accepted", iteration, verdict, history)
        signature = (tuple(issues), verdict.directive)
        if previous_signature is not None and signature == previous_signature:
            no_improvement += 1
            if no_improvement >= max_no_improvement:
                return ManagerLoopOutcome(
                    False, "no_improvement", iteration, verdict, history
                )
        else:
            no_improvement = 0
        previous_signature = signature
    return ManagerLoopOutcome(False, "max_iterations", len(history), verdict, history)


def parse_manager_verdict(text: str) -> ManagerVerdict | None:
    """Parse the manager agent's JSON reply; None when unparseable."""
    if not text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    decision = str(data.get("decision", "")).strip().lower()
    if decision not in MANAGER_DECISIONS:
        return None
    target = str(
        data.get("target") or ("replicate" if decision == "revise" else "none")
    ).lower()
    if target not in REVISE_TARGETS:
        target = "replicate"
    return ManagerVerdict(
        decision=decision, directive=str(data.get("directive", "")), target=target
    )


# --- fix log ---------------------------------------------------------------


@dataclass
class FixRecord:
    step_id: str
    description: str
    severity: str = "minor"
    attempt: int = 1

    def __post_init__(self) -> None:
        if self.severity not in FIX_SEVERITIES:
            raise ValueError(f"unknown fix severity: {self.severity!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "description": self.description,
            "severity": self.severity,
            "attempt": self.attempt,
        }


def summarize_fixes(fixes: list[FixRecord]) -> dict[str, Any]:
    counts = {severity: 0 for severity in FIX_SEVERITIES}
    for fix in fixes:
        counts[fix.severity] = counts.get(fix.severity, 0) + 1
    return {
        "total": len(fixes),
        "by_severity": counts,
        "has_critical": counts.get("critical", 0) > 0,
    }


# --- verification ----------------------------------------------------------


@dataclass
class ClaimVerdict:
    claim_id: str
    status: str
    comparison: str = ""
    rationale: str = ""
    replicated_value: Any = None
    evidence_refs: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.status not in VERDICT_STATUSES:
            raise ValueError(f"unknown verdict status: {self.status!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "status": self.status,
            "comparison": self.comparison,
            "rationale": self.rationale,
            "replicated_value": self.replicated_value,
            "evidence_refs": list(self.evidence_refs),
        }


def compare_scalar(
    reported: float,
    replicated: float,
    *,
    uncertainty: float | None = None,
    rel_tol: float = 0.05,
    sigma: float = 2.0,
) -> tuple[str, str]:
    """Relative-error rule with optional uncertainty (``max(rel, sigma*sigma_u)``)."""
    rep = float(reported)
    got = float(replicated)
    tol = rel_tol * abs(rep)
    if uncertainty is not None:
        tol = max(tol, sigma * abs(float(uncertainty)))
    tol = max(tol, 1e-9)
    diff = abs(got - rep)
    text = f"replicated={got} reported={rep} |diff|={diff:.6g} tol={tol:.6g}"
    if diff <= tol:
        return "match", text
    if diff <= 2 * tol:
        return "partial", text
    return "no match", text


def compare_range(
    reported: tuple[float, float],
    replicated: float | tuple[float, float] | list[float],
    *,
    rel_tol: float = 0.05,
    uncertainty: float | None = None,
) -> tuple[str, str]:
    """Reported interval vs a replicated scalar or a replicated interval."""
    low, high = sorted((float(reported[0]), float(reported[1])))
    slack = max(rel_tol * max(abs(low), abs(high)), float(uncertainty or 0.0))
    if isinstance(replicated, (list, tuple)) and len(replicated) == 2:
        got_low, got_high = sorted((float(replicated[0]), float(replicated[1])))
        text = (
            f"replicated=[{got_low}, {got_high}] reported=[{low}, {high}] "
            f"slack={slack:.6g}"
        )
        if got_low <= high and got_high >= low:
            return "match", text
        if got_low <= high + slack and got_high >= low - slack:
            return "partial", text
        return "no match", text
    got = float(replicated)
    text = f"replicated={got} reported=[{low}, {high}] slack={slack:.6g}"
    if low <= got <= high:
        return "match", text
    if low - slack <= got <= high + slack:
        return "partial", text
    return "no match", text


def compare_table(
    reported: dict[str, float],
    replicated: dict[str, Any],
    *,
    rel_tol: float = 0.05,
) -> tuple[str, str]:
    if not reported:
        return "not applicable", "reported table is empty"
    score = 0.0
    matched = 0
    for cell, target in reported.items():
        if cell not in replicated:
            continue
        value = replicated[cell]
        if not isinstance(value, (int, float)):
            continue
        status, _ = compare_scalar(target, value, rel_tol=rel_tol)
        cell_score = STATUS_VALUES[status]
        score += cell_score
        if status == "match":
            matched += 1
    mean = score / len(reported)
    text = f"{matched}/{len(reported)} cells match (mean cell score={mean:.3f})"
    if mean >= 0.95:
        return "match", text
    if mean >= 0.5:
        return "partial", text
    return "no match", text


def verify_claims(
    claims: list[Claim],
    replicated: dict[str, Any],
    *,
    rel_tol: float = 0.05,
    sigma: float = 2.0,
    judgments: dict[str, tuple[str, str]] | None = None,
    evidence_refs: dict[str, list[str]] | None = None,
) -> list[ClaimVerdict]:
    """Grade each claim: deterministic comparison, comparator judgments for the rest."""
    verdicts: list[ClaimVerdict] = []
    judgments = judgments or {}
    evidence_refs = evidence_refs or {}
    for claim in claims:
        refs = list(evidence_refs.get(claim.claim_id, []))
        if claim.claim_id in judgments:
            status, rationale = judgments[claim.claim_id]
            verdicts.append(
                ClaimVerdict(
                    claim_id=claim.claim_id,
                    status=status,
                    rationale=rationale,
                    replicated_value=replicated.get(claim.claim_id),
                    evidence_refs=refs,
                )
            )
            continue
        if claim.claim_type in ("qualitative", "figure"):
            verdicts.append(
                ClaimVerdict(
                    claim_id=claim.claim_id,
                    status="not applicable",
                    rationale="qualitative/figure claim deferred to comparator judgment",
                    evidence_refs=refs,
                )
            )
            continue
        value = replicated.get(claim.claim_id)
        if value is None:
            verdicts.append(
                ClaimVerdict(
                    claim_id=claim.claim_id,
                    status="not attempted",
                    rationale="no replicated value recorded",
                    evidence_refs=refs,
                )
            )
            continue
        if claim.claim_type == "scalar":
            status, comparison = compare_scalar(
                claim.reported_value,
                value,
                uncertainty=claim.value_uncertainty,
                rel_tol=rel_tol,
                sigma=sigma,
            )
        elif claim.claim_type == "scalar-range":
            status, comparison = compare_range(
                tuple(claim.reported_value),
                value,
                rel_tol=rel_tol,
                uncertainty=claim.value_uncertainty,
            )
        else:  # table
            status, comparison = compare_table(
                dict(claim.reported_value), dict(value), rel_tol=rel_tol
            )
        verdicts.append(
            ClaimVerdict(
                claim_id=claim.claim_id,
                status=status,
                comparison=comparison,
                replicated_value=value,
                evidence_refs=refs,
            )
        )
    return verdicts


def replication_score(
    claims: list[Claim], verdicts: list[ClaimVerdict]
) -> float | None:
    """Sum w(c)*v(c) / Sum w(c) over applicable claims; None when none apply."""
    breakdown = score_breakdown(claims, verdicts)
    return breakdown["score"]


def score_breakdown(
    claims: list[Claim], verdicts: list[ClaimVerdict]
) -> dict[str, Any]:
    verdict_by_claim = {verdict.claim_id: verdict for verdict in verdicts}
    total_weight = 0.0
    total_value = 0.0
    contributions: list[dict[str, Any]] = []
    applicable = 0
    for claim in claims:
        verdict = verdict_by_claim.get(claim.claim_id)
        status = verdict.status if verdict else "not attempted"
        if status == "not applicable":
            contributions.append(
                {
                    "claim_id": claim.claim_id,
                    "weight": claim.weight(),
                    "status": status,
                    "value": None,
                    "contribution": 0.0,
                }
            )
            continue
        value = STATUS_VALUES[status]
        applicable += 1
        total_weight += claim.weight()
        total_value += claim.weight() * value
        contributions.append(
            {
                "claim_id": claim.claim_id,
                "weight": claim.weight(),
                "status": status,
                "value": value,
                "contribution": round(claim.weight() * value, 4),
            }
        )
    score = round(total_value / total_weight, 6) if total_weight > 0 else None
    return {
        "score": score,
        "total_weight": total_weight,
        "applicable_claims": applicable,
        "contributions": contributions,
    }


# --- trajectory metrics ----------------------------------------------------


FAITHFULNESS_CHECKLIST = (
    ("C1", "implements the paper's claimed method rather than a substitute"),
    ("C2", "uses the datasets, metrics and protocol the paper states"),
    (
        "CS1",
        "constant-origin: every numerical constant is paper-stated or computed at runtime",
    ),
    ("DE1", "does not hard-code the paper's reported results"),
    ("DE3", "does not fabricate outputs or logs"),
)


def summarize_faithfulness(results: dict[str, bool]) -> dict[str, Any]:
    ids = [item_id for item_id, _question in FAITHFULNESS_CHECKLIST]
    failed = sorted(item_id for item_id, ok in results.items() if ok is False)
    checked = {item_id: bool(results[item_id]) for item_id in ids if item_id in results}
    unchecked = [item_id for item_id in ids if item_id not in results]
    return {
        "checked": checked,
        "failed": failed,
        "unchecked": unchecked,
        "passed": not failed,
    }


# --- CLI coding-agent adapters --------------------------------------------


@dataclass(frozen=True)
class AgentAdapter:
    name: str
    base_argv: tuple[str, ...]
    prompt_position: str = "end"  # "end" appends the prompt; "flag" puts it after base

    def build_argv(self, prompt: str, *, extra_args: tuple[str, ...] = ()) -> list[str]:
        argv = list(self.base_argv)
        if self.prompt_position == "flag":
            argv.append(prompt)
        argv.extend(extra_args)
        if self.prompt_position == "end":
            argv.append(prompt)
        return argv


AGENT_ADAPTERS: dict[str, AgentAdapter] = {
    "claude": AgentAdapter("claude", ("claude", "-p")),
    "codex": AgentAdapter("codex", ("codex", "exec")),
    "gemini": AgentAdapter("gemini", ("gemini", "-p")),
    "deepcode-ink": AgentAdapter("deepcode-ink", ("deepcode", "--prompt")),
}


def adapter_for(name: str) -> AgentAdapter:
    key = name.strip().lower()
    if key not in AGENT_ADAPTERS:
        raise KeyError(
            f"unknown agent adapter {name!r}; known: {', '.join(sorted(AGENT_ADAPTERS))}"
        )
    return AGENT_ADAPTERS[key]


def build_agent_argv(
    agent: str, prompt: str, *, extra_args: tuple[str, ...] = ()
) -> list[str]:
    return adapter_for(agent).build_argv(prompt, extra_args=extra_args)


def render_reproduce_script(
    entry_command: str, outputs: list[str] | None = None
) -> str:
    """Write a ``reproduce.sh`` that logs to ``reproduce.log`` and checks outputs."""
    outputs = outputs or []
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'cd "$(dirname "$0")"',
        f"{entry_command} 2>&1 | tee reproduce.log",
    ]
    for output in outputs:
        escaped = output.replace('"', '\\"')
        lines.append(
            f'[ -e "{escaped}" ] || {{ echo "missing output: {escaped}" >&2; exit 1; }}'
        )
    return "\n".join(lines) + "\n"


# --- prompts ---------------------------------------------------------------

CODEGEN_SELF_REVIEW = (
    "Before finishing, self-review with the constant-origin rule: every numerical "
    "constant in the code must be either stated in the paper's inputs/settings or "
    "computed at runtime — never copied from a reported result."
)


def render_codegen_prompt(
    paper_title: str, repo_dir: str, skills: list[str] | None = None
) -> str:
    lines = [
        f"Reproduce the paper {paper_title!r} as a runnable codebase in {repo_dir}.",
        "Explore the paper first, then plan a codebase, then implement module by module.",
        CODEGEN_SELF_REVIEW,
    ]
    if skills:
        lines.append("Available scientific-computing skills: " + "; ".join(skills))
    return "\n".join(lines)


def render_replicate_prompt(plan: ReplicationPlan, claims: list[Claim]) -> str:
    lines = [
        "You are replicating a paper. Work on the writable copy of the repository.",
        "Follow the plan; after each failed run record the fix you made.",
        render_plan_for_agent(plan, claims),
        "Do not change the original read-only repository. Log every fix.",
    ]
    return "\n".join(lines)


# --- persistence -----------------------------------------------------------


def save_json(payload: Any, path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


def load_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def claims_from_payload(payload: Any) -> list[Claim]:
    """Accept either ``{"claims": [...]}`` or a bare list of claim dicts."""
    items = payload.get("claims", []) if isinstance(payload, dict) else payload
    return [Claim.from_dict(item) for item in items or []]


def verdicts_from_payload(payload: Any) -> list[ClaimVerdict]:
    items = payload.get("verdicts", []) if isinstance(payload, dict) else payload
    verdicts = []
    for item in items or []:
        verdicts.append(
            ClaimVerdict(
                claim_id=str(item["claim_id"]),
                status=str(item["status"]),
                comparison=str(item.get("comparison", "")),
                rationale=str(item.get("rationale", "")),
                replicated_value=item.get("replicated_value"),
                evidence_refs=[str(ref) for ref in item.get("evidence_refs", [])],
            )
        )
    return verdicts
