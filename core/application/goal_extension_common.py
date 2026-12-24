"""Shared constants/types for goal_extension and its split modules."""

from __future__ import annotations

from __future__ import annotations
import logging
import threading
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator
from core.agent_runtime.goal_runtime import (
    GOAL_TOOL_NAMES,
    GoalRuntimeContext,
    GoalRuntimeHandler,
)
from core.application.errors import (
    ConflictError,
    GoalNotFoundError,
    InvalidArgumentError,
    TurnAlreadyRunningError,
    TurnNotFoundError,
)
from core.application.goal_handoff import (
    handoff_prompt_section,
    stop_requested,
    write_handoff_snapshot,
)
from core.application.goal_turn_port import GoalTurnAssociation, GoalTurnPort
from core.application.views import thread_goal_view
from core.domain.item import Item, ItemKind, ItemStatus
from core.domain.message_provenance import (
    ClientSurface,
    GoalPrompt,
    TurnInputSource,
    goal_prompt,
)
from core.domain.thread_goal import (
    GOAL_OBJECTIVE_INPUT_MAX_CHARS,
    GOAL_OUTCOME_EVIDENCE_MAX_ITEMS,
    GOAL_OUTCOME_EVIDENCE_SUMMARY_MAX_CHARS,
    GOAL_OUTCOME_REASON_MAX_CHARS,
    KEEP_TIME_BUDGET,
    GoalCheck,
    GoalEvidenceRef,
    GoalOutcome,
    ThreadGoal,
    ThreadGoalStatus,
    validate_goal_checks,
)
from core.domain.turn import Turn, TurnStatus
from core.sessions.thread_goal_store import (
    ThreadGoalConflictError,
    ThreadGoalIdentityRetiredError,
    ThreadGoalRecord,
    ThreadGoalStore,
)
from core.skills.models import MAX_SELECTED_SKILLS, SkillSelection


GOAL_STALLED_TURN_LIMIT = 3


GOAL_UNATTENDED_CONTINUATION_LIMIT = 20


class GoalContinuationRejected(ConflictError):
    """A durable owner or settlement invariant prevents continuation."""


class GoalContinueDisposition(StrEnum):
    STARTED = "started"
    ALREADY_RUNNING = "alreadyRunning"


@dataclass(frozen=True, slots=True)
class GoalContinueResult:
    goal: ThreadGoal
    disposition: GoalContinueDisposition
    turn_id: str


def _checklist_section(goal: ThreadGoal) -> str:
    """What the continuation prompt says about the Goal's checklist."""

    if goal.checks:
        lines = [
            "The user confirmed this checklist. When you claim completion, "
            "DeepCode runs each command itself in the workspace, with your "
            "command rights, and turns the claim back if one does not exit 0:"
        ]
        for check in goal.checks:
            command = (
                f" — `{' '.join(check.command)}`"
                if check.command
                else " — no command: show it in your own audit"
            )
            lines.append(f"- {check.requirement}{command}")
        lines.append(
            "Make the work pass them; never change a check or what it tests "
            "to make it pass."
        )
        return "\n".join(lines)
    if goal.proposed_checks:
        return (
            "Your proposed checklist is waiting for the user to confirm it. "
            "Keep working meanwhile; propose again only if the Goal changed."
        )
    if goal.checks_dismissed:
        return (
            "The user dismissed your proposed checklist. Do not propose "
            "another unless the user asks for one."
        )
    return (
        "The Goal has no checklist yet. Early in this Turn, once you know the "
        "project, call propose_goal_checks with the Goal's requirements, each "
        "with the command that proves it where one exists (an argument list "
        "run in the workspace without a shell, such as "
        '["python", "-m", "pytest", "-q", "tests/test_cart.py"]). The user '
        "confirms the list; then DeepCode runs those commands whenever you "
        "claim completion. Keep working on the Goal after proposing."
    )


def _goal_work(items: Iterable[Item]) -> list[Item]:
    """A Turn's work that can back a Goal decision, oldest first.

    Items of the evidence kinds, without the Goal tools' own calls: reading
    or updating the Goal is bookkeeping, not work.
    """
    return [
        item
        for item in sorted(items, key=lambda candidate: candidate.ordinal)
        if item.kind in _EVIDENCE_KINDS and not _is_goal_bookkeeping(item)
    ]


logger = logging.getLogger(__name__)


_EVIDENCE_KINDS = frozenset(
    {
        ItemKind.TOOL_CALL,
        ItemKind.COMMAND_EXECUTION,
        ItemKind.FILE_CHANGE,
        ItemKind.DIFF,
        ItemKind.TEST_RESULT,
        ItemKind.ARTIFACT,
    }
)


def _is_goal_bookkeeping(item: Item) -> bool:
    name = str(item.payload.get("name") or "").strip().lower()
    return item.kind is ItemKind.TOOL_CALL and name in GOAL_TOOL_NAMES
