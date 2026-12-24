"""Event schema for agent runs: actions, observations, hooks, condensation,
goal verdicts, and sub-agent task isolation.

Borrowed from OpenHands' event model: typed events with backlinks so runs are
replayable and auditable; hook blocks and compaction are first-class events;
goal completion is judged by an independent probability score; child tasks
carry resume ids and explicit isolation.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

ISOLATION_WORKTREE = "worktree"
ISOLATION_SHARED = "shared"
ISOLATION_MODES = frozenset({ISOLATION_WORKTREE, ISOLATION_SHARED})

GOAL_RUNNING = "running"
GOAL_COMPLETE = "complete"
GOAL_CAPPED = "capped"
GOAL_INTERRUPTED = "interrupted"

CRITIC_CATEGORIES = (
    "agent_behavioral_issues",
    "user_followup_patterns",
    "infrastructure_issues",
)


def new_event_id() -> str:
    return uuid.uuid4().hex[:16]


@dataclass
class ActionEvent:
    tool_name: str
    action: dict[str, Any] = field(default_factory=dict)
    thought: str = ""
    reasoning_content: str = ""
    tool_call_id: str = ""
    llm_response_id: str = ""
    security_risk: str = ""
    critic_result: dict[str, Any] | None = None
    event_id: str = field(default_factory=new_event_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "action",
            "event_id": self.event_id,
            "tool_name": self.tool_name,
            "action": self.action,
            "thought": self.thought,
            "reasoning_content": self.reasoning_content,
            "tool_call_id": self.tool_call_id,
            "llm_response_id": self.llm_response_id,
            "security_risk": self.security_risk,
            "critic_result": self.critic_result,
        }


@dataclass
class ObservationEvent:
    action_id: str
    content: str
    is_error: bool = False
    event_id: str = field(default_factory=new_event_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "observation",
            "event_id": self.event_id,
            "action_id": self.action_id,
            "content": self.content,
            "is_error": self.is_error,
        }


@dataclass
class HookExecutionEvent:
    tool_name: str
    hook: str = ""
    success: bool = True
    blocked: bool = False
    exit_code: int = 0
    reason: str = ""
    stdout: str = ""
    stderr: str = ""
    additional_context: str = ""
    event_id: str = field(default_factory=new_event_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "hook",
            "event_id": self.event_id,
            "tool_name": self.tool_name,
            "hook": self.hook,
            "success": self.success,
            "blocked": self.blocked,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "additional_context": self.additional_context,
        }


@dataclass
class CondensationEvent:
    forgotten_event_ids: list[str] = field(default_factory=list)
    summary: str = ""
    summary_offset: int = 0
    event_id: str = field(default_factory=new_event_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "condensation",
            "event_id": self.event_id,
            "forgotten_event_ids": list(self.forgotten_event_ids),
            "summary": self.summary,
            "summary_offset": self.summary_offset,
        }


@dataclass
class GoalVerdict:
    score: float  # probability 0..1 that the objective is provably done
    status: str = GOAL_RUNNING
    iteration: int = 0
    max_iterations: int = 10
    objective: str = ""
    threshold: float = 0.85

    def is_done(self) -> bool:
        return self.score >= self.threshold

    def step_status(self) -> str:
        if self.iteration >= self.max_iterations:
            return GOAL_CAPPED
        if self.is_done():
            return GOAL_COMPLETE
        return self.status

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "goal",
            "score": self.score,
            "status": self.step_status(),
            "iteration": self.iteration,
            "max_iterations": self.max_iterations,
            "objective": self.objective,
        }


@dataclass
class CriticFeature:
    name: str
    probability: float
    category: str = "agent_behavioral_issues"

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "probability": self.probability, "category": self.category}


@dataclass
class CriticResult:
    score: float
    message: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"score": self.score, "message": self.message, "metadata": self.metadata}


@dataclass
class TaskAction:
    prompt: str
    subagent_type: str = "general"
    description: str = ""
    resume: str = ""
    task_id: str = field(default_factory=new_event_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "task_action",
            "task_id": self.task_id,
            "prompt": self.prompt,
            "subagent_type": self.subagent_type,
            "description": self.description,
            "resume": self.resume,
        }


@dataclass
class TaskObservation:
    content: str
    task_id: str
    is_error: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "task_observation",
            "task_id": self.task_id,
            "content": self.content,
            "is_error": self.is_error,
        }


@dataclass
class LaunchChildConversationAction:
    target: str
    task: str
    title: str = ""
    repository: str = ""
    branch: str = ""
    isolation: str = ISOLATION_WORKTREE
    child_id: str = field(default_factory=new_event_id)
    parent_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "launch_child_conversation",
            "child_id": self.child_id,
            "parent_id": self.parent_id,
            "target": self.target,
            "task": self.task,
            "title": self.title,
            "repository": self.repository,
            "branch": self.branch,
            "isolation": self.isolation if self.isolation in ISOLATION_MODES else ISOLATION_WORKTREE,
        }


def honest_parent_link(
    persisted: bool, *, min_version: str = "1.37.1", actual_version: str = ""
) -> dict[str, Any]:
    """Report unsupported parent linkage instead of pretending it was saved."""

    if persisted:
        return {"persisted": True, "message": "parent-child link persisted"}
    return {
        "persisted": False,
        "min_version": min_version,
        "actual_version": actual_version,
        "message": (
            "parent link was NOT persisted"
            + (f" (agent server {actual_version} < {min_version})" if actual_version and actual_version < min_version else "")
        ),
    }


class EventLog:
    """Append-only typed event log with simple queries."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def append(self, event: Any) -> str:
        data = event.to_dict() if hasattr(event, "to_dict") else dict(event)
        self.events.append(data)
        return str(data.get("event_id") or data.get("task_id") or "")

    def by_kind(self, kind: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("kind") == kind]

    def observations_for(self, action_id: str) -> list[dict[str, Any]]:
        return [
            e
            for e in self.events
            if e.get("kind") == "observation" and e.get("action_id") == action_id
        ]

    def failed_hooks(self) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("kind") == "hook" and (e.get("blocked") or not e.get("success"))]

    def last_condensation(self) -> dict[str, Any] | None:
        items = self.by_kind("condensation")
        return items[-1] if items else None
