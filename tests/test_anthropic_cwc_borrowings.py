"""Goal handoff, steering and kill-switch (cwc-long-running-agents patterns)."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.application.goal_extension import GoalExtension
from core.application.goal_handoff import (
    GOAL_CONTROL_DIR,
    STEER_CONSUMED_FILENAME,
    STEER_FILENAME,
    STOP_FILENAME,
    consume_steer,
    control_dir,
    read_handoff,
    read_steer,
    stop_requested,
    write_handoff,
    write_handoff_snapshot,
)
from core.domain.item import Item
from core.domain.message_provenance import ClientSurface
from core.domain.thread_goal import ThreadGoalStatus
from core.domain.turn import Turn, TurnStatus
from core.sessions import SessionStore
from core.sessions.thread_goal_store import ThreadGoalStore


@dataclass(frozen=True)
class _Snapshot:
    turn: Turn
    items: tuple[Item, ...] = ()


class _Turns:
    def __init__(self) -> None:
        self.active: Turn | None = None
        self.snapshots: dict[str, _Snapshot] = {}
        self.started: list[str] = []
        self.start_options: list[dict] = []

    def start(self, thread_id: str, *, prompt: str, **kwargs) -> _Snapshot:
        self.started.append(prompt)
        self.start_options.append(kwargs)
        turn = Turn(thread_id=thread_id, ordinal=len(self.started), prompt=prompt)
        self.active = turn
        snapshot = _Snapshot(turn)
        self.snapshots[turn.id] = snapshot
        return snapshot

    def read(self, turn_id: str) -> _Snapshot:
        return self.snapshots[turn_id]

    def active_for_thread(self, _thread_id: str) -> Turn | None:
        return self.active

    def executing_for_thread(self, _thread_id: str) -> Turn | None:
        if self.active is not None and self.active.status in {
            TurnStatus.RUNNING,
            TurnStatus.WAITING_APPROVAL,
        }:
            return self.active
        return None

    def list_for_goal(self, thread_id: str, goal_id: str) -> tuple[Turn, ...]:
        return tuple(
            snapshot.turn
            for snapshot in sorted(
                self.snapshots.values(),
                key=lambda candidate: candidate.turn.ordinal,
            )
            if snapshot.turn.thread_id == thread_id
            and snapshot.turn.goal_id == goal_id
        )


def _extension(
    tmp_path: Path,
    *,
    workspace: Path | None = None,
) -> tuple[GoalExtension, _Turns, str]:
    sessions = SessionStore(tmp_path / "sessions", use_index=False)
    session = sessions.create_session(title="Goal handoff test")
    turns = _Turns()
    goals = GoalExtension(
        ThreadGoalStore(sessions),
        turns,
        workspace_resolver=(lambda _thread: workspace) if workspace else None,
    )
    return goals, turns, session.session_id


def test_handoff_module_reads_writes_steers_and_stops(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()

    assert read_handoff(workspace) == ""
    assert read_steer(workspace) == ""
    assert stop_requested(workspace) is None
    assert consume_steer(workspace) == ""

    written = write_handoff(workspace, "done: checks\nnext: patch")
    assert written == control_dir(workspace) / "PROGRESS.md"
    assert read_handoff(workspace) == "done: checks\nnext: patch"

    write_handoff(workspace, "x" * 100, max_chars=20)
    assert read_handoff(workspace, max_chars=200) == "x" * 20
    clipped = read_handoff(workspace, max_chars=10)
    assert clipped.endswith("… (truncated)")
    assert len(clipped) < 100

    write_handoff(workspace, "agent notes")
    write_handoff_snapshot(
        workspace,
        goal_id="g1",
        objective="Ship it",
        status="blocked",
        reason="stalled",
    )
    snapshot = read_handoff(workspace, max_chars=2000)
    assert "agent notes" in snapshot
    assert "Harness snapshot" in snapshot
    assert "stalled" in snapshot

    steer_path = control_dir(workspace) / STEER_FILENAME
    steer_path.write_text("use the narrow fix", encoding="utf-8")
    assert read_steer(workspace) == "use the narrow fix"
    assert consume_steer(workspace) == "use the narrow fix"
    assert not steer_path.exists()
    assert (control_dir(workspace) / STEER_CONSUMED_FILENAME).is_file()
    assert consume_steer(workspace) == ""

    stop_path = control_dir(workspace) / STOP_FILENAME
    stop_path.write_text("", encoding="utf-8")
    assert stop_requested(workspace) == "AGENT_STOP is present"
    stop_path.write_text("maintenance window", encoding="utf-8")
    assert stop_requested(workspace) == "maintenance window"
    assert GOAL_CONTROL_DIR == Path(".deepcode") / "goal"


def test_continuation_prompt_injects_handoff_and_consumes_steer_once(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    goals, _turns, session_id = _extension(tmp_path, workspace=workspace)
    goal = goals.create(session_id, objective="Ship the fix", start=False)
    write_handoff(workspace, "verified: unit tests pass\nnext: run e2e")
    (control_dir(workspace) / STEER_FILENAME).write_text(
        "prefer the minimal diff", encoding="utf-8"
    )

    prompt = goals._continuation_prompt(goal, consume_steer=True)

    assert "Ship the fix" in prompt
    assert ".deepcode/goal/PROGRESS.md" in prompt
    assert "verified: unit tests pass" in prompt
    assert "prefer the minimal diff" in prompt
    assert "Treat completion as unproven" in prompt
    assert not (control_dir(workspace) / STEER_FILENAME).exists()

    second = goals._continuation_prompt(goal, consume_steer=True)
    assert "prefer the minimal diff" not in second
    assert "verified: unit tests pass" in second


def test_continuation_without_workspace_resolver_has_no_handoff_section(
    tmp_path: Path,
) -> None:
    goals, _turns, session_id = _extension(tmp_path)
    goal = goals.create(session_id, objective="Plain goal", start=False)

    prompt = goals._continuation_prompt(goal)

    assert "Plain goal" in prompt
    assert ".deepcode/goal/PROGRESS.md" not in prompt


def test_agent_stop_file_blocks_automatic_continuation(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    events: list[tuple[str, str, dict]] = []
    sessions = SessionStore(tmp_path / "sessions", use_index=False)
    session = sessions.create_session(title="Goal stop test")
    turns = _Turns()
    goals = GoalExtension(
        ThreadGoalStore(sessions),
        turns,
        lifecycle_sink=lambda tid, kind, payload: events.append((tid, kind, payload)),
        workspace_resolver=lambda _thread: workspace,
    )
    goals.create(session.session_id, objective="Keep working", start=False)
    stop_file = control_dir(workspace) / STOP_FILENAME
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    stop_file.write_text("operator requested halt", encoding="utf-8")

    goals.continue_if_idle(session.session_id)

    assert turns.started == []
    current = goals.read(session.session_id)
    assert current is not None
    assert current.status is ThreadGoalStatus.BLOCKED
    blocked = [payload for _, kind, payload in events if kind == "goal.blocked"]
    assert blocked and "AGENT_STOP" in blocked[-1]["reason"]
    assert "operator requested halt" in blocked[-1]["reason"]
    handoff = read_handoff(workspace, max_chars=2000)
    assert "Harness snapshot" in handoff
    assert "AGENT_STOP" in handoff


def test_non_automatic_continuation_is_not_blocked_by_agent_stop(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    goals, turns, session_id = _extension(tmp_path, workspace=workspace)
    goal = goals.create(session_id, objective="Keep working", start=False)
    stop_file = control_dir(workspace) / STOP_FILENAME
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    stop_file.write_text("halt", encoding="utf-8")

    result = goals._start_continuation_locked(
        goal,
        client_surface=ClientSurface.CLI,
    )

    assert result.disposition.value == "started"
    assert len(turns.started) == 1
    assert goals.read(session_id).status is ThreadGoalStatus.ACTIVE

