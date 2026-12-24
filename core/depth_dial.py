"""Single 1-100 depth dial mapped to an effort profile.

Borrowed from Mantis ``depth.py``: one integer monotonically selects reasoning
effort, severity aperture, batch size and pass count via interpolation between
anchors, and renders a deterministic instruction string for a prompt.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

MIN_DEPTH = 1
MAX_DEPTH = 100
DEFAULT_DEPTH = 30

# Anchor points: depth -> profile values.
_ANCHORS: tuple[tuple[int, int, int, int, str], ...] = (
    # depth, batch_files, pass_count, severity_rank, reasoning_effort
    (1, 24, 1, 1, "low"),
    (15, 16, 1, 1, "low"),
    (45, 8, 2, 2, "medium"),
    (75, 4, 3, 3, "high"),
    (100, 2, 4, 4, "high"),
)

SEVERITY_APERTURES = {1: "critical_high", 2: "standard_fullstack", 3: "standard_fullstack", 4: "all_including_hygiene"}


def clamp_depth(depth: float | None) -> int:
    if depth is None:
        return DEFAULT_DEPTH
    try:
        value = round(depth)
    except (TypeError, ValueError):
        return DEFAULT_DEPTH
    return max(MIN_DEPTH, min(MAX_DEPTH, value))


def _lerp_int(a: int, b: int, t: float) -> int:
    return round(a + (b - a) * t)


def _interp_anchor(depth: int) -> tuple[int, int, int, str]:
    previous = _ANCHORS[0]
    following = _ANCHORS[-1]
    for idx in range(len(_ANCHORS) - 1):
        if _ANCHORS[idx][0] <= depth <= _ANCHORS[idx + 1][0]:
            previous, following = _ANCHORS[idx], _ANCHORS[idx + 1]
            break
    span = max(1, following[0] - previous[0])
    t = (depth - previous[0]) / span
    batch = _lerp_int(previous[1], following[1], t)
    passes = _lerp_int(previous[2], following[2], t)
    severity = _lerp_int(previous[3], following[3], t)
    effort = previous[4] if t < 0.5 else following[4]
    return batch, passes, severity, effort


@dataclass(frozen=True)
class DepthProfile:
    depth: int
    batch_files: int
    pass_count: int
    severity_aperture: str
    reasoning_effort: str
    label: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "depth": self.depth,
            "batch_files": self.batch_files,
            "pass_count": self.pass_count,
            "severity_aperture": self.severity_aperture,
            "reasoning_effort": self.reasoning_effort,
            "label": self.label,
        }


def resolve_depth_profile(depth: int | None = None) -> DepthProfile:
    value = clamp_depth(depth)
    batch, passes, severity, effort = _interp_anchor(value)
    if value <= 15:
        label = "quick"
    elif value <= 45:
        label = "standard"
    elif value <= 75:
        label = "deep"
    else:
        label = "exhaustive"
    return DepthProfile(
        depth=value,
        batch_files=max(1, batch),
        pass_count=max(1, passes),
        severity_aperture=SEVERITY_APERTURES.get(max(1, min(4, severity)), "standard_fullstack"),
        reasoning_effort=effort,
        label=label,
    )


def render_depth_directive(profile: DepthProfile | int | None = None) -> str:
    prof = profile if isinstance(profile, DepthProfile) else resolve_depth_profile(profile)
    return (
        f"Audit depth {prof.depth}/100 ({prof.label}): examine up to "
        f"{prof.batch_files} files per batch, run {prof.pass_count} pass(es), "
        f"severity aperture '{prof.severity_aperture}', reasoning effort "
        f"'{prof.reasoning_effort}'."
    )


def plan_depth_batches(files: list[str], profile: DepthProfile | int | None = None) -> list[list[str]]:
    prof = profile if isinstance(profile, DepthProfile) else resolve_depth_profile(profile)
    size = max(1, prof.batch_files)
    return [files[i : i + size] for i in range(0, len(files), size)]


# ---------------------------------------------------------------------------
# Deep-scan convergence controls
# ---------------------------------------------------------------------------
# Borrowed (Apache-2.0) from openai/codex-security deep-scan defaults
# (mcp-app/src/deep-scan-settings.ts) and coordinator stop logic
# (deep-scan/coordinator.ts): stop after N passes with no new findings, N
# consecutive errors, a discovery-run cap or a wall-clock deadline; a policy
# refusal is terminal and cancels sibling workers.  Reaching the run cap
# without any accepted complete discovery is a failure, not a clean result.

DEFAULT_DEEP_SCAN_WORKERS = 4
DEFAULT_SUBAGENTS_PER_WORKER = 3
DEFAULT_STOP_AFTER_NO_NEW = 4
DEFAULT_MAX_CONSECUTIVE_ERRORS = 3
DEFAULT_MAX_DISCOVERY_RUNS = 40
DEFAULT_MAX_HOURS = 96.0


@dataclass(frozen=True)
class DeepScanLimits:
    workers: int = DEFAULT_DEEP_SCAN_WORKERS
    subagents_per_worker: int = DEFAULT_SUBAGENTS_PER_WORKER
    stop_after_no_new: int = DEFAULT_STOP_AFTER_NO_NEW
    max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS
    max_discovery_runs: int = DEFAULT_MAX_DISCOVERY_RUNS
    max_hours: float = DEFAULT_MAX_HOURS

    def to_dict(self) -> dict[str, Any]:
        return {
            "workers": self.workers,
            "subagents_per_worker": self.subagents_per_worker,
            "stop_after_no_new": self.stop_after_no_new,
            "max_consecutive_errors": self.max_consecutive_errors,
            "max_discovery_runs": self.max_discovery_runs,
            "max_hours": self.max_hours,
        }


class ConvergenceTracker:
    """Deterministic stop decision for repeated deep-scan batches."""

    def __init__(self, limits: DeepScanLimits | None = None, *, started_at: float | None = None) -> None:
        self.limits = limits or DeepScanLimits()
        self.started_at = None if started_at is None else float(started_at)
        self.discovery_runs = 0
        self.accepted_complete_runs = 0
        self.no_new_streak = 0
        self.consecutive_errors = 0
        self.policy_refused = False

    def check_time(self, now: float | None = None) -> dict[str, Any]:
        if now is None or self.started_at is None:
            return {"stop": False, "reason": ""}
        elapsed_h = (float(now) - self.started_at) / 3600.0
        if elapsed_h >= self.limits.max_hours:
            return {"stop": True, "reason": "deadline", "elapsed_hours": round(elapsed_h, 3)}
        return {"stop": False, "reason": "", "elapsed_hours": round(elapsed_h, 3)}

    def record_batch(
        self,
        *,
        dispatched: int = 0,
        accepted: int = 0,
        new_findings: int = 0,
        errors: int = 0,
        policy_refusal: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        lim = self.limits
        self.discovery_runs += max(0, int(dispatched))
        self.accepted_complete_runs += max(0, int(accepted))
        if policy_refusal:
            self.policy_refused = True
        if int(accepted) > 0 and int(new_findings) == 0:
            self.no_new_streak += 1
        elif int(new_findings) > 0:
            self.no_new_streak = 0
        if int(accepted) > 0 and int(errors) == 0:
            self.consecutive_errors = 0
        elif int(errors) > 0:
            self.consecutive_errors += int(errors)

        decision, reason = "continue", ""
        if self.policy_refused:
            decision, reason = "stop", "policy_refusal"
        else:
            time_check = self.check_time(now)
            if time_check["stop"]:
                decision, reason = "stop", "deadline"
            elif self.consecutive_errors >= lim.max_consecutive_errors:
                decision, reason = "stop", "consecutive_errors"
            elif self.no_new_streak >= lim.stop_after_no_new:
                decision, reason = "stop", "saturated"
            elif self.discovery_runs >= lim.max_discovery_runs:
                if self.accepted_complete_runs == 0:
                    decision, reason = "stop", "capped_no_accepted"
                else:
                    decision, reason = "stop", "capped"
        return {
            "decision": decision,
            "reason": reason,
            "cancel_siblings": self.policy_refused,
            "state": self.state(),
        }

    def state(self) -> dict[str, Any]:
        return {
            "discovery_runs": self.discovery_runs,
            "accepted_complete_runs": self.accepted_complete_runs,
            "no_new_streak": self.no_new_streak,
            "consecutive_errors": self.consecutive_errors,
            "policy_refused": self.policy_refused,
            "limits": self.limits.to_dict(),
        }
