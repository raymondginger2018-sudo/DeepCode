"""Independent verification protocol, tiered reproduction, and patch gates.

Three Cloudflare / Mantis / Buttercup mechanisms:

* :mod:`independent verifier` — a verifier never sees the finder's prose: the
  input is the canonical finding record + source locations + a bounded
  threat-model slice. The prompt frames the default stance as "assume false
  positive; try to refute from source"; a verdict is one of
  ``confirmed`` / ``needs_validation`` / ``rejected``.
* :func:`tiered_reproduction` — Tier 0 structural reachability pre-check,
  Tier 1 micro-harness, Tier 2 subsystem/interface, Tier 3 full sandboxed
  service. **Only Tier 3 is authoritative**; Tier 1/2 are stepping stones
  and can never produce a VERIFIED verdict.
* :func:`patch_gate` — a patch passes only when (1) the original PoC held on
  the baseline, (2) the PoC no longer reproduces after the patch, and (3) the
  project's tests still pass.

The module is pure/offline where possible; execution hooks are injected so
tests and callers can choose the sandbox.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

VERDICTS = ("confirmed", "needs_validation", "rejected")

TIER_0_STRUCTURAL = "structural_precheck"
TIER_1_MICRO = "micro_harness"
TIER_2_SUBSYSTEM = "subsystem_interface"
TIER_3_SERVICE = "full_service"

AUTHORITATIVE_TIER = TIER_3_SERVICE
REPRO_TIERS = (TIER_0_STRUCTURAL, TIER_1_MICRO, TIER_2_SUBSYSTEM, TIER_3_SERVICE)

# Fields a verifier prompt must never carry from the finder.
FINDER_PROSE_FIELDS = ("analysis", "reasoning", "justification", "finder_notes", "explanation")

VERIFIER_PROMPT = """You did not write this candidate. Try to refute it from repository source and bounded local evidence.
Do not contact deployed endpoints or external/shared services. Run target-controlled code only inside the approved
OS-enforced sandbox: no external network, empty allowlisted environment, read-only target and tools, scratch-only
writes, and explicit low resource and wall-clock limits. If any control is unavailable, do not execute; retain the
exact missing capability as a needs_validation blocker.

1. Verify every trace and evidence file, positive line number, scope, and description. Confirm the first entry is
   a real lower-trust entrypoint and the last is the claimed sink or boundary effect.
2. Reconstruct the strongest source-visible validation, identity, authorization, normalization, lifecycle,
   framework, and containment controls on the path.
3. For a proposed confirmed candidate, independently reproduce the minimum observed result when possible.
4. Decide whether the blocker is genuinely outside source/local observation. If source refutes the trace, reject it.
5. Preserve the fingerprint for the same source-derived root cause across every state.

Return exactly one JSON object:
{"decision": "confirmed|needs_validation|rejected", "record": { ... }, "reason": "..."}
"""


@dataclass
class VerifierInput:
    """The only things an independent verifier is allowed to see."""

    candidate: dict[str, Any]
    source_paths: list[dict[str, Any]] = field(default_factory=list)
    threat_model_slice: dict[str, Any] = field(default_factory=dict)
    prior_confirmed: list[dict[str, Any]] = field(default_factory=list)
    prompt: str = VERIFIER_PROMPT

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate": self.candidate,
            "source_paths": self.source_paths,
            "threat_model_slice": self.threat_model_slice,
            "prior_confirmed": self.prior_confirmed,
        }


def prepare_verifier_input(
    candidate: Mapping[str, Any],
    *,
    threat_model: Mapping[str, Any] | None = None,
    prior_confirmed: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Strip the finder's prose; keep only facts the verifier may use.

    The candidate keeps its provenance fields (title, fingerprint, trace,
    evidence, severity, vuln_type, file_path, lines) and loses every free-text
    field that could anchor the verifier (``analysis``, ``reasoning`` …).

    Returns a dict with ``candidate``, ``source_paths``, ``threat_model``
    (only the Principals / Not wanted / Validation sections), ``prior`` and
    ``prompt``.
    """

    clean = dict(candidate or {})
    for field_name in FINDER_PROSE_FIELDS:
        clean.pop(field_name, None)
    source_paths: list[dict[str, Any]] = []
    for step in clean.get("trace") or []:
        if isinstance(step, Mapping):
            source_paths.append(
                {
                    "kind": step.get("kind"),
                    "file": step.get("file"),
                    "line": step.get("line"),
                }
            )
    for item in clean.get("evidence") or []:
        if isinstance(item, Mapping):
            source_paths.append({"kind": "evidence", "file": item.get("file"), "line": item.get("line")})

    tm_slice: dict[str, Any] = {}
    if isinstance(threat_model, Mapping):
        for key in ("principals", "not_wanted", "validation"):
            if key in threat_model:
                tm_slice[key] = threat_model[key]

    prior = []
    for item in prior_confirmed:
        if isinstance(item, Mapping):
            prior.append(
                {
                    "fingerprint": item.get("fingerprint"),
                    "title": item.get("title"),
                    "root_cause": item.get("root_cause"),
                }
            )
    return {
        "candidate": clean,
        "source_paths": source_paths,
        "threat_model": tm_slice,
        "prior": prior,
        "prompt": VERIFIER_PROMPT,
    }


def parse_verifier_verdict(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalise a verifier's JSON reply; unknown decisions fail closed."""

    data = dict(payload or {})
    decision = str(data.get("decision", "")).strip().lower()
    if decision not in VERDICTS:
        return {
            "ok": False,
            "decision": "needs_validation",
            "record": data.get("record") if isinstance(data.get("record"), Mapping) else {},
            "reason": f"unrecognized verifier decision {decision!r}; retained as needs_validation",
        }
    record = data.get("record") if isinstance(data.get("record"), Mapping) else {}
    reason = str(data.get("reason") or "")
    if decision == "rejected" and not reason.strip():
        return {
            "ok": False,
            "decision": "rejected",
            "record": dict(record),
            "reason": "rejection requires a reason",
        }
    return {"ok": True, "decision": decision, "record": dict(record), "reason": reason}


def verdict_to_status(decision: str) -> str:
    """Map verifier decision to the finding status vocabulary."""

    return {
        "confirmed": "VERIFIED",
        "needs_validation": "NEEDS_VALIDATION",
        "rejected": "DISMISSED",
    }.get(str(decision or "").lower(), "NEEDS_VALIDATION")


# ---------------------------------------------------------------------------
# Tiered reproduction
# ---------------------------------------------------------------------------


@dataclass
class TierRun:
    tier: str
    ran: bool
    succeeded: bool
    detail: str = ""
    authoritative: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "ran": self.ran,
            "succeeded": self.succeeded,
            "detail": self.detail,
            "authoritative": self.authoritative,
        }


@dataclass
class TieredResult:
    runs: list[TierRun] = field(default_factory=list)
    verdict: str = "INCONCLUSIVE"
    authoritative: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "authoritative": self.authoritative,
            "reason": self.reason,
            "runs": [run.to_dict() for run in self.runs],
        }


def tiered_reproduction(
    *,
    structural_reachable: bool | None = None,
    run_micro: Callable[[], bool] | None = None,
    run_subsystem: Callable[[], bool] | None = None,
    run_service: Callable[[], bool] | None = None,
) -> TieredResult:
    """Execute the Tier 0-3 ladder; only Tier 3 can CONFIRM.

    A missing runner for a tier means the tier was not attempted (a blocker).
    If Tier 3 does not run or fails, the verdict is never ``VERIFIED`` — it is
    ``NEEDS_VALIDATION`` (not attempted) or ``EXPLOIT_FAILED`` (ran, failed).
    """

    result = TieredResult()
    if structural_reachable is False:
        result.runs.append(
            TierRun(TIER_0_STRUCTURAL, True, False, "target not statically reachable", False)
        )
        result.verdict = "EXPLOIT_FAILED"
        result.reason = "structural pre-check says the path is not reachable"
        return result
    if structural_reachable is not None:
        result.runs.append(
            TierRun(TIER_0_STRUCTURAL, True, bool(structural_reachable), "structural pre-check", False)
        )

    for tier, runner in (
        (TIER_1_MICRO, run_micro),
        (TIER_2_SUBSYSTEM, run_subsystem),
        (TIER_3_SERVICE, run_service),
    ):
        if runner is None:
            result.runs.append(TierRun(tier, False, False, "tier runner not available", tier == TIER_3_SERVICE))
            continue
        try:
            ok = bool(runner())
            detail = "succeeded" if ok else "failed"
        except Exception as exc:  # noqa: BLE001 - a failed tier is data
            ok = False
            detail = f"error: {exc}"
        result.runs.append(TierRun(tier, True, ok, detail, tier == TIER_3_SERVICE))

    service = next((run for run in result.runs if run.tier == TIER_3_SERVICE), None)
    if service is not None and service.ran:
        result.authoritative = True
        if service.succeeded:
            result.verdict = "VERIFIED"
            result.reason = "Tier 3 full service reproduction succeeded"
        else:
            result.verdict = "EXPLOIT_FAILED"
            result.reason = "Tier 3 reproduction failed"
    else:
        lower = [run for run in result.runs if run.ran and run.succeeded]
        result.verdict = "NEEDS_VALIDATION"
        result.reason = (
            "only lower-tier reproduction succeeded; Tier 3 (authoritative) is missing"
            if lower
            else "no authoritative (Tier 3) reproduction attempted"
        )
    return result


# ---------------------------------------------------------------------------
# Patch gate: baseline PoC -> patched PoC -> tests
# ---------------------------------------------------------------------------


@dataclass
class PatchGateResult:
    ok: bool
    gates: dict[str, bool]
    blocking: list[str]
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "gates": self.gates,
            "blocking": self.blocking,
            "reason": self.reason,
        }


def patch_gate(
    *,
    baseline_reproduced: bool,
    patched_reproduced: bool,
    tests_passed: bool,
    build_passed: bool = True,
    source_unchanged_outside_patch: bool = True,
) -> PatchGateResult:
    """Three-gate patch verification.

    ``baseline_reproduced`` — original PoC fires on the unpatched build;
    ``patched_reproduced`` — the same PoC must NOT fire after the patch;
    ``tests_passed`` / ``build_passed`` — no regression.

    A patch with ``baseline_reproduced=False`` cannot be called a fix (the
    finding was not real or the PoC was wrong): the result is ``ok=False``
    with the baseline gate blocking.
    """

    gates = {
        "baseline_reproduced": bool(baseline_reproduced),
        "patched_reproduced": bool(patched_reproduced),
        "tests_passed": bool(tests_passed),
        "build_passed": bool(build_passed),
        "source_unchanged_outside_patch": bool(source_unchanged_outside_patch),
    }
    blocking: list[str] = []
    if not gates["baseline_reproduced"]:
        blocking.append("baseline_not_reproduced")
    if gates["patched_reproduced"]:
        blocking.append("poc_still_reproduces")
    if not gates["tests_passed"]:
        blocking.append("tests_failed")
    if not gates["build_passed"]:
        blocking.append("build_failed")
    if not gates["source_unchanged_outside_patch"]:
        blocking.append("unexpected_source_change")
    ok = not blocking
    reason = "patch verified: baseline reproduced, patched blocked, tests pass" if ok else (
        "blocked: " + ", ".join(blocking)
    )
    return PatchGateResult(ok=ok, gates=gates, blocking=blocking, reason=reason)


def patch_status(gate: PatchGateResult) -> str:
    """``VERIFIED_SECURE`` only when every gate passes; else ``NEEDS_FIX``."""

    return "VERIFIED_SECURE" if gate.ok else "NEEDS_FIX"


# ---------------------------------------------------------------------------
# Budget / role accounting (FBv3 role caps + Mantis budget)
# ---------------------------------------------------------------------------


@dataclass
class RoleBudget:
    """Per-role caps; a role cannot exceed its share."""

    name: str
    max_turns: int = 30
    max_tokens: int = 200_000
    timeout_s: int = 600
    turns_used: int = 0
    tokens_used: int = 0
    elapsed_s: float = 0.0

    def remaining(self) -> dict[str, int]:
        return {
            "turns": max(0, self.max_turns - self.turns_used),
            "tokens": max(0, self.max_tokens - self.tokens_used),
            "seconds": max(0, int(self.timeout_s - self.elapsed_s)),
        }

    def charge(self, *, turns: int = 0, tokens: int = 0, seconds: float = 0.0) -> bool:
        self.turns_used += int(turns)
        self.tokens_used += int(tokens)
        self.elapsed_s += float(seconds)
        return (
            self.turns_used <= self.max_turns
            and self.tokens_used <= self.max_tokens
            and self.elapsed_s <= self.timeout_s
        )

    def exhausted(self) -> bool:
        return (
            self.turns_used >= self.max_turns
            or self.tokens_used >= self.max_tokens
            or self.elapsed_s >= self.timeout_s
        )


DEFAULT_ROLE_BUDGETS: dict[str, dict[str, int]] = {
    "program_analyst": {"max_turns": 20, "max_tokens": 150_000, "timeout_s": 600},
    "researcher": {"max_turns": 40, "max_tokens": 400_000, "timeout_s": 900},
    "verifier": {"max_turns": 20, "max_tokens": 200_000, "timeout_s": 600},
    "poc": {"max_turns": 30, "max_tokens": 300_000, "timeout_s": 900},
    "breaker": {"max_turns": 15, "max_tokens": 150_000, "timeout_s": 600},
    "triager": {"max_turns": 10, "max_tokens": 80_000, "timeout_s": 300},
}


def make_role_budget(role: str, **overrides: int) -> RoleBudget:
    defaults = DEFAULT_ROLE_BUDGETS.get(role, {"max_turns": 20, "max_tokens": 150_000, "timeout_s": 600})
    return RoleBudget(name=role, **{**defaults, **overrides})


# ---------------------------------------------------------------------------
# Bridges to the multi-lens panel and the three-claim patch review
# ---------------------------------------------------------------------------


def evaluate_verification_panel(
    candidate: Mapping[str, Any],
    votes: Iterable[Mapping[str, Any]],
    *,
    root: Any = None,
    submitted_severity: str = "",
    submitted_confidence: str = "",
) -> dict[str, Any]:
    """Tally lens votes and grade the finding in code (see ``deepcode_security.finding_panel``)."""

    from deepcode_security.finding_panel import grade_finding, tally_panel

    panel = tally_panel(list(votes), root=root)
    graded = grade_finding(
        submitted_severity=submitted_severity or str(candidate.get("severity") or ""),
        submitted_confidence=submitted_confidence or str(candidate.get("confidence") or "medium"),
        panel=panel,
    )
    return {"panel": panel, "graded": graded}


def derive_candidate_verdict(
    answers: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    root: Any = None,
) -> dict[str, Any]:
    """Four-question verdict derived in code; any submitted verdict is ignored."""

    from deepcode_security.finding_panel import derive_verdict

    return derive_verdict(answers, root=root)


def patch_three_claim_gate(
    *,
    finding_confirmed: bool,
    exploit_closed: bool,
    staged: bool,
    tests_passed: bool | None,
    untested: bool = False,
    unrelated_changes: bool = False,
    security_weakening: bool = False,
    claims: Mapping[str, Any] | None = None,
    revision_rounds: int = 0,
    objections: Sequence[str] = (),
) -> dict[str, Any]:
    """Three-claim patch review gate (see ``core.patch_claims``)."""

    from core.patch_claims import evaluate_patch_review

    return evaluate_patch_review(
        finding_confirmed=finding_confirmed,
        exploit_closed=exploit_closed,
        staged=staged,
        tests_passed=tests_passed,
        untested=untested,
        unrelated_changes=unrelated_changes,
        security_weakening=security_weakening,
        claims=claims,
        revision_rounds=revision_rounds,
        objections=objections,
    )


__all__ = [
    "AUTHORITATIVE_TIER",
    "DEFAULT_ROLE_BUDGETS",
    "FINDER_PROSE_FIELDS",
    "REPRO_TIERS",
    "TIER_0_STRUCTURAL",
    "TIER_1_MICRO",
    "TIER_2_SUBSYSTEM",
    "TIER_3_SERVICE",
    "VERDICTS",
    "VERIFIER_PROMPT",
    "PatchGateResult",
    "RoleBudget",
    "TierRun",
    "TieredResult",
    "VerifierInput",
    "derive_candidate_verdict",
    "evaluate_verification_panel",
    "make_role_budget",
    "parse_verifier_verdict",
    "patch_gate",
    "patch_status",
    "patch_three_claim_gate",
    "prepare_verifier_input",
    "tiered_reproduction",
    "verdict_to_status",
]
