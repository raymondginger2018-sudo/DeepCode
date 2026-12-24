"""Wiring: the router pins judged claims, and replay reads them back."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.agent_runtime.evidence_pin import (
    CheckOutcome,
    EvidenceSubject,
    PinLedger,
    pin_completion,
)
from core.agent_runtime.goal_runtime import GoalRuntimeRouter
from core.agent_runtime.goal_verifier import GoalVerdict, RequirementFinding
from core.application.goal_pin_replay import replay_goal_pin, subject_from_review
from core.domain.thread_goal import ThreadGoal
from core.sessions.store import SessionStore
from core.sessions.thread_goal_store import ThreadGoalStore
from tests.test_goal_completion_verifier import (
    ConfirmingVerifier,
    FakeGoalHandler,
    RejectingVerifier,
    _context,
)


class RequirementVerifier:
    """Confirm with one requirement and one check outcome, like a real review."""

    async def __call__(self, request):
        return GoalVerdict(
            confirmed=True,
            justification="Everything checks out.",
            stage="reviewer",
            requirements=(RequirementFinding("handles empty input", "proved"),),
        )


class CheckedHandler(FakeGoalHandler):
    """A handler whose claim carries one check run (exit 0)."""

    def completion_request(self, context, *, reason):
        claim = super().completion_request(context, reason=reason)
        from dataclasses import replace

        from core.agent_runtime.goal_checks import GoalCheckRun

        return replace(
            claim,
            checks=(),
            check_runs=(
                GoalCheckRun(
                    requirement="tests",
                    command=("pytest", "-q"),
                    exit_code=0,
                    output="ok",
                    seconds=1.0,
                ),
            ),
        )


def _run_pin(tmp_path: Path, verifier=None, handler=None):
    ledger_path = tmp_path / "pins.jsonl"
    router = GoalRuntimeRouter()
    handler = handler or CheckedHandler()
    router.configure(handler)
    router.configure_completion_verifier(verifier or RequirementVerifier())
    router.configure_evidence_pins(ledger_path)
    router.activate(_context())
    result = asyncio.run(router.request(status="complete", reason="done"))
    return result, ledger_path


def test_a_judged_claim_writes_one_pin(tmp_path: Path):
    result, ledger_path = _run_pin(tmp_path)
    assert result["status"] == "complete"
    pins = PinLedger(ledger_path).read_all()
    assert len(pins) == 1
    pin = pins[0]
    assert pin.goal_id == "goal_1"
    assert pin.thread_id == "session"
    assert pin.confirmed is True
    assert pin.stage == "reviewer"


def test_a_rejected_claim_is_pinned_too(tmp_path: Path):
    result, ledger_path = _run_pin(tmp_path, verifier=RejectingVerifier())
    assert result["updated"] is False
    pins = PinLedger(ledger_path).read_all()
    assert len(pins) == 1 and pins[0].confirmed is False


def test_no_ledger_configured_writes_nothing(tmp_path: Path):
    router = GoalRuntimeRouter()
    router.configure(CheckedHandler())
    router.configure_completion_verifier(ConfirmingVerifier())
    router.activate(_context())
    asyncio.run(router.request(status="complete", reason="done"))
    assert not (tmp_path / "pins.jsonl").exists()


def test_a_broken_ledger_never_blocks_the_decision(tmp_path: Path):
    target = tmp_path / "pins.jsonl"
    target.mkdir()  # a directory where a file is expected: append will fail
    result, _ = _run_pin(tmp_path)
    assert result["status"] == "complete"


def _stored_goal(tmp_path: Path) -> tuple[SessionStore, str, ThreadGoal]:
    sessions = SessionStore(tmp_path / "sessions", use_index=False)
    session = sessions.create_session(title="pin replay")
    store = ThreadGoalStore(sessions)
    goal = store.create(
        ThreadGoal(thread_id=session.session_id, objective="Fix the parser.")
    )
    return sessions, session.session_id, goal


def _review(**overrides):
    base = {
        "goalId": "goal_x",
        "turnId": "turn_1",
        "recordedAt": "2026-12-06T00:00:00Z",
        "stage": "reviewer",
        "result": "passed",
        "faithfulness": "supported",
        "justification": "ok",
        "summary": "ok",
        "requirements": [
            {
                "requirement": "handles empty input",
                "finding": "proved",
                "evidence": "read",
            }
        ],
        "checks": [
            {
                "requirement": "tests",
                "command": ["pytest", "-q"],
                "exitCode": 0,
                "problem": "",
                "seconds": 1.0,
                "output": "ok",
            }
        ],
        "checked": [],
        "tokens": 0,
    }
    base.update(overrides)
    return base


def _pin_for(goal: ThreadGoal, review: dict, tmp_path: Path) -> Path:
    ledger_path = tmp_path / f"{goal.thread_id}-pins.jsonl"
    subject = EvidenceSubject(
        objective=goal.objective,
        requirements=(("handles empty input", "proved"),),
        checks=((("pytest", "-q"), 0),),
    )
    PinLedger(ledger_path).append(
        pin_completion(
            goal_id=goal.id,
            subject=subject,
            confirmed=True,
            stage="reviewer",
            thread_id=goal.thread_id,
        )
    )
    return Path(ledger_path)


def test_replay_reads_the_stored_review(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sessions, _thread, goal = _stored_goal(tmp_path)
    store = ThreadGoalStore(sessions)
    store.append_review(goal.thread_id, _review(goalId=goal.id))
    ledger_path = _pin_for(goal, _review(goalId=goal.id), tmp_path)

    result = replay_goal_pin(goal.id, ledger_path=ledger_path, sessions=sessions)
    assert result.ok, result.detail
    assert result.thread_id == goal.thread_id


def test_a_review_changed_after_the_pin_is_drifted(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sessions, _thread, goal = _stored_goal(tmp_path)
    store = ThreadGoalStore(sessions)
    store.append_review(goal.thread_id, _review(goalId=goal.id))
    ledger_path = _pin_for(goal, _review(goalId=goal.id), tmp_path)
    # A later review changes a finding; the newest review is read.
    store.append_review(
        goal.thread_id,
        _review(
            goalId=goal.id,
            requirements=[
                {
                    "requirement": "handles empty input",
                    "finding": "contradicted",
                    "evidence": "read",
                }
            ],
        ),
    )
    result = replay_goal_pin(goal.id, ledger_path=ledger_path, sessions=sessions)
    assert result.status == "drifted"


def test_run_checks_requires_a_workspace(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sessions, _thread, goal = _stored_goal(tmp_path)
    ThreadGoalStore(sessions).append_review(goal.thread_id, _review(goalId=goal.id))
    ledger_path = _pin_for(goal, _review(goalId=goal.id), tmp_path)
    result = replay_goal_pin(
        goal.id,
        ledger_path=ledger_path,
        sessions=sessions,
        run_checks=True,
    )
    assert result.status == "unknown"
    assert "workspace" in result.detail


def test_run_checks_uses_the_goals_confirmed_commands(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sessions, _thread, goal = _stored_goal(tmp_path)
    store = ThreadGoalStore(sessions)
    store.append_review(goal.thread_id, _review(goalId=goal.id))
    # Without a confirmed check, the command is not approved: never executed.
    ledger_path = _pin_for(goal, _review(goalId=goal.id), tmp_path)
    calls: list[tuple[str, ...]] = []
    result = replay_goal_pin(
        goal.id,
        ledger_path=ledger_path,
        sessions=sessions,
        run_checks=True,
        workspace=tmp_path,
        runner=lambda command: calls.append(command) or CheckOutcome(0),
    )
    assert result.status == "unknown"
    assert "approved" in result.detail
    assert calls == []


def test_a_missing_pin_is_unknown(tmp_path: Path):
    result = replay_goal_pin("goal_missing", ledger_path=tmp_path / "none.jsonl")
    assert result.status == "unknown"
    assert "no pin" in result.detail


def test_subject_from_review_skips_malformed_entries(tmp_path: Path):
    _sessions, _thread, goal = _stored_goal(tmp_path)
    review = _review(
        goalId=goal.id,
        requirements=[
            {"requirement": "ok", "finding": "proved"},
            {"requirement": 3},
            "not a dict",
        ],
        checks=[
            {"command": ["pytest"], "exitCode": 0},
            {"command": []},
            {"command": "pytest"},
        ],
    )
    subject = subject_from_review(goal, review)
    assert subject.requirements == (("ok", "proved"),)
    assert subject.checks == ((("pytest",), 0),)


def test_cli_lists_and_replays(tmp_path: Path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from cli import goal_cli

    sessions, _thread, goal = _stored_goal(tmp_path)
    ThreadGoalStore(sessions).append_review(goal.thread_id, _review(goalId=goal.id))
    ledger_path = _pin_for(goal, _review(goalId=goal.id), tmp_path)

    assert goal_cli.main(["pins", "--ledger", str(ledger_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["goalId"] == goal.id

    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path))
    assert goal_cli.main(["replay", goal.id, "--ledger", str(ledger_path)]) == 0
    text = capsys.readouterr().out
    assert "status   supported" in text
