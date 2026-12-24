"""Replay a completion evidence pin against the stored Goal and its review.

The runtime writes a pin when a verifier judges a completion claim: a digest
of the objective, each requirement's finding and each check's exit code. This
module is the read side. It rebuilds the subject from what the Session still
holds (the Goal's objective and the latest review) and reports one of the
four states from :mod:`core.agent_runtime.evidence_pin`.

Default is read-only: the digest comparison answers "is the stored review
still the one that was pinned?". ``run_checks=True`` additionally re-runs the
checks, and only commands on the Goal's user-confirmed checklist are
eligible — a pin is data from a file, never an execution permission.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.agent_runtime.evidence_pin import (
    STATUS_UNKNOWN,
    CheckOutcome,
    EvidencePin,
    EvidenceSubject,
    PinLedger,
    ReplayResult,
    replay,
    replay_subject,
)
from core.agent_runtime.goal_checks import GoalCheckSpec, run_checks
from core.domain.thread_goal import ThreadGoal
from core.sessions.store import SessionStore
from core.sessions.thread_goal_store import ThreadGoalStore

__all__ = [
    "GoalPinReplay",
    "replay_goal_pin",
    "subject_from_review",
]

CheckRunner = Callable[[tuple[str, ...]], CheckOutcome]


@dataclass(frozen=True, slots=True)
class GoalPinReplay:
    goal_id: str
    status: str
    detail: str = ""
    thread_id: str = ""
    pin: EvidencePin | None = None
    subject: EvidenceSubject | None = None
    executed: tuple[tuple[tuple[str, ...], int | None], ...] = field(
        default_factory=tuple
    )

    @property
    def ok(self) -> bool:
        return self.status == "supported"

    def to_dict(self) -> dict[str, Any]:
        return {
            "goalId": self.goal_id,
            "status": self.status,
            "detail": self.detail,
            "threadId": self.thread_id,
            "pin": self.pin.to_dict() if self.pin is not None else None,
            "subject": self.subject.normalized() if self.subject is not None else None,
            "executed": [
                {"command": list(command), "exitCode": exit_code}
                for command, exit_code in self.executed
            ],
        }


def _strings(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [str(value) for value in values if isinstance(value, str)]


def subject_from_review(goal: ThreadGoal, review: dict[str, Any]) -> EvidenceSubject:
    """Rebuild the pinned subject from the Goal and one stored review.

    Only the fields the pin covers are read. A malformed entry is skipped, so
    the digest then reads ``drifted`` rather than the replay crashing.
    """

    requirements: list[tuple[str, str]] = []
    raw_requirements = review.get("requirements")
    if isinstance(raw_requirements, list):
        for entry in raw_requirements:
            if not isinstance(entry, dict):
                continue
            name = entry.get("requirement")
            finding = entry.get("finding")
            if isinstance(name, str) and isinstance(finding, str):
                requirements.append((name, finding))

    checks: list[tuple[tuple[str, ...], int | None]] = []
    raw_checks = review.get("checks")
    if isinstance(raw_checks, list):
        for entry in raw_checks:
            if not isinstance(entry, dict):
                continue
            command = entry.get("command")
            if not isinstance(command, list) or not command:
                continue
            exit_code = entry.get("exitCode")
            if isinstance(exit_code, bool) or not isinstance(exit_code, int):
                exit_code = None
            checks.append((tuple(str(part) for part in command), exit_code))

    return EvidenceSubject(
        objective=goal.objective,
        requirements=tuple(requirements),
        checks=tuple(checks),
    )


def _subprocess_runner(workspace: Path, timeout_seconds: float) -> CheckRunner:
    """Run one confirmed check through the Goal check machinery, no shell."""

    def run(command: tuple[str, ...]) -> CheckOutcome:
        runs = asyncio.run(
            run_checks(
                (GoalCheckSpec(requirement="pin replay", command=command),),
                cwd=str(workspace),
                timeout_seconds=timeout_seconds,
            )
        )
        if not runs:
            return CheckOutcome(None, "the check produced no run")
        return CheckOutcome(runs[0].exit_code, runs[0].problem)

    return run


def _approved_commands(goal: ThreadGoal) -> tuple[tuple[str, ...], ...]:
    return tuple(check.command for check in goal.checks if check.command)


def _resolve(
    *,
    goal_id: str,
    ledger_path: str | Path,
    sessions: SessionStore | None,
) -> tuple[EvidencePin | None, ThreadGoal | None, dict[str, Any] | None, str]:
    """Load (pin, goal, latest review, problem). One problem string explains failures."""

    ledger = PinLedger(ledger_path)
    try:
        pin = ledger.latest_for(goal_id)
    except Exception as exc:  # noqa: BLE001 - a broken ledger is a report, not a crash
        return None, None, None, f"the pin ledger could not be read: {exc}"
    if pin is None:
        return None, None, None, "no pin was recorded for this Goal"
    if not pin.thread_id:
        return (
            pin,
            None,
            None,
            "the pin does not name the Session that holds the reviews",
        )

    store = ThreadGoalStore(sessions or SessionStore())
    try:
        goal = store.read(pin.thread_id)
        reviews = store.read_reviews(pin.thread_id, goal_id=goal_id, limit=1)
    except Exception as exc:  # noqa: BLE001
        return pin, None, None, f"the Session could not be read: {exc}"
    if goal is None:
        return pin, None, None, "the Session holds no Goal"
    if not reviews:
        return pin, goal, None, "the Session holds no review for this Goal"
    return pin, goal, reviews[-1], ""


def replay_goal_pin(
    goal_id: str,
    *,
    ledger_path: str | Path,
    sessions: SessionStore | None = None,
    run_checks: bool = False,
    workspace: str | Path | None = None,
    timeout_seconds: float = 600.0,
    runner: CheckRunner | None = None,
) -> GoalPinReplay:
    """Replay the latest pin of one Goal.

    ``runner`` is for tests and for callers that already have a sandboxed
    executor; production replay uses the Goal check machinery. Checks run only
    when ``run_checks`` is true and the workspace is given.
    """

    pin, goal, review, problem = _resolve(
        goal_id=goal_id,
        ledger_path=ledger_path,
        sessions=sessions,
    )
    if pin is None:
        return GoalPinReplay(goal_id, STATUS_UNKNOWN, problem)
    if goal is None or review is None:
        return GoalPinReplay(
            goal_id,
            STATUS_UNKNOWN,
            problem,
            thread_id=pin.thread_id,
            pin=pin,
        )

    subject = subject_from_review(goal, review)
    if not run_checks:
        result: ReplayResult = replay_subject(pin, subject)
        return GoalPinReplay(
            goal_id,
            result.status,
            result.detail,
            thread_id=pin.thread_id,
            pin=pin,
            subject=subject,
        )

    if workspace is None:
        return GoalPinReplay(
            goal_id,
            STATUS_UNKNOWN,
            "run_checks needs the workspace the checks should run in",
            thread_id=pin.thread_id,
            pin=pin,
            subject=subject,
        )
    approved: Sequence[tuple[str, ...]] = _approved_commands(goal)
    executor = runner or _subprocess_runner(Path(workspace), timeout_seconds)
    result = replay(pin, subject, approved=approved, runner=executor)
    return GoalPinReplay(
        goal_id,
        result.status,
        result.detail,
        thread_id=pin.thread_id,
        pin=pin,
        subject=subject,
        executed=subject.checks,
    )
