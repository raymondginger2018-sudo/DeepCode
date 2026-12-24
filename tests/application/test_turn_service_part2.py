
from __future__ import annotations

try:
    from .test_turn_service import (
        DuplicateUsageFactory,
        FailedCommandFactory,
        InterleavedFactory,
        LegacyUsageFactory,
        PlannedFactory,
        RefusedPlanFactory,
        ScriptedFactory,
        StreamingReasoningHangFactory,
        UsageThenHangFactory,
        _application,
        _wait_for,
    )
except ImportError:
    from test_turn_service import (
        DuplicateUsageFactory,
        FailedCommandFactory,
        InterleavedFactory,
        LegacyUsageFactory,
        PlannedFactory,
        RefusedPlanFactory,
        ScriptedFactory,
        StreamingReasoningHangFactory,
        UsageThenHangFactory,
        _application,
        _wait_for,
    )

import asyncio
import os
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
import pytest
from core.application import DeepCodeApplication
from core.application.errors import ConflictError, InvalidArgumentError
from core.application.turn_service import (
    TurnTransactionContext,
    TurnTransactionContribution,
)
from core.domain import TrustState
from core.domain.approval import Approval, ApprovalCategory, ApprovalStatus
from core.domain.execution_permission import ExecutionPermissionMode
from core.domain.execution_security import ExecutionAccessPreset
from core.domain.item import Item, ItemKind, ItemStatus
from core.domain.message_provenance import (
    ClientSurface,
    GoalPrompt,
    TurnInputSource,
    goal_prompt,
)
from core.domain.thread import ThreadStatus
from core.domain.turn import Turn, TurnStatus
from core.events import (
    AgentMessage,
    AgentMessageCompleted,
    AgentMessageDelta,
    AgentMessagePhase,
    AgentReasoningCompleted,
    AgentReasoningDelta,
    AgentReasoningStarted,
    Event,
    ModelUsageRecorded,
    PlanStep,
    PlanStepStatus,
    PlanUpdated,
    TaskComplete,
    ToolActivity,
    ToolActivityKind,
    ToolCompleted,
    ToolStarted,
    TurnStarted,
)
from core.persistence.event_repository import EventRepository
from core.persistence.execution_repository import (
    ApprovalRepository,
    ItemRepository,
    TurnRepository,
)
from core.persistence.thread_repository import ThreadRepository
from core.reasoning import ReasoningAvailability, ReasoningChannel, ReasoningPayload


def test_interrupted_reasoning_preserves_partial_text_and_closes_live_item(
    tmp_path: Path,
) -> None:
    application, thread_id = _application(
        tmp_path,
        StreamingReasoningHangFactory(),
    )
    try:
        started = application.turns.start(thread_id, prompt="Think for a while")
        deadline = time.monotonic() + 2
        reasoning = None
        while reasoning is None:
            assert time.monotonic() < deadline
            snapshot = application.turns.read(started.turn.id)
            reasoning = next(
                (
                    item
                    for item in snapshot.items
                    if item.kind is ItemKind.REASONING
                    and ReasoningPayload.from_dict(item.payload).summary_text
                ),
                None,
            )
            if reasoning is None:
                time.sleep(0.01)

        accepted, _ = application.turns.interrupt(thread_id, started.turn.id)
        interrupted = _wait_for(
            application,
            started.turn.id,
            TurnStatus.INTERRUPTED,
        )
        reasoning = next(item for item in interrupted.items if item.id == reasoning.id)

        assert accepted is True
        assert reasoning.status is ItemStatus.FAILED
        assert ReasoningPayload.from_dict(reasoning.payload).summary_text == (
            "Partial reasoning"
        )
        assert reasoning.payload["interrupted"] is True
    finally:
        application.close()


def test_projection_preserves_interleaved_message_and_tool_order(
    tmp_path: Path,
) -> None:
    application, thread_id = _application(tmp_path, InterleavedFactory())
    try:
        started = application.turns.start(thread_id, prompt="Inspect it")
        snapshot = _wait_for(application, started.turn.id, TurnStatus.COMPLETED)

        assert [item.kind for item in snapshot.items] == [
            ItemKind.USER_MESSAGE,
            ItemKind.ASSISTANT_MESSAGE,
            ItemKind.TOOL_CALL,
            ItemKind.ASSISTANT_MESSAGE,
            ItemKind.COMPLETION,
        ]
        commentary, tool, final = snapshot.items[1:4]
        assert commentary.payload["phase"] == "commentary"
        assert commentary.payload["messageId"] == "commentary-1"
        assert tool.payload["activity"] == {
            "kind": "read",
            "label": "Read",
            "subject": "src/app.py",
        }
        assert final.payload["phase"] == "final_answer"
        assert final.payload["messageId"] == "final-1"
        assert [item.ordinal for item in snapshot.items] == [1, 2, 3, 4, 5]
    finally:
        application.close()


def test_plan_updates_replay_without_creating_transcript_items(
    tmp_path: Path,
) -> None:
    application, thread_id = _application(tmp_path, PlannedFactory())
    try:
        started = application.turns.start(thread_id, prompt="Plan it")
        snapshot = _wait_for(application, started.turn.id, TurnStatus.COMPLETED)

        assert ItemKind.PLAN not in {item.kind for item in snapshot.items}
        events = application.events.replay(thread_id, limit=1000)
        plan_event = next(
            event for event in events if event.type == "turn.plan.updated"
        )
        assert plan_event.turn_id == started.turn.id
        assert plan_event.payload == {
            "plan": {
                "explanation": "Starting",
                "steps": [
                    {"step": "Inspect", "status": "in_progress"},
                    {"step": "Verify", "status": "pending"},
                ],
            }
        }
    finally:
        application.close()


def test_failed_command_event_projects_a_failed_desktop_item(
    tmp_path: Path,
) -> None:
    application, thread_id = _application(tmp_path, FailedCommandFactory())
    try:
        started = application.turns.start(thread_id, prompt="Run tests")
        snapshot = _wait_for(application, started.turn.id, TurnStatus.COMPLETED)

        command = next(
            item for item in snapshot.items if item.kind is ItemKind.COMMAND_EXECUTION
        )
        assert command.status is ItemStatus.FAILED
        assert command.payload["isError"] is True
        assert command.payload["resultPreview"].startswith("[exit 1]")
    finally:
        application.close()


def test_turns_reuse_one_agent_session_until_application_close(tmp_path: Path) -> None:
    factory = ScriptedFactory()
    application, thread_id = _application(tmp_path, factory)
    try:
        first = application.turns.start(thread_id, prompt="first")
        _wait_for(application, first.turn.id, TurnStatus.COMPLETED)
        second = application.turns.start(thread_id, prompt="second")
        _wait_for(application, second.turn.id, TurnStatus.COMPLETED)

        assert len(factory.sessions) == 1
        assert factory.sessions[0].history == [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "done"},
        ]
        assert factory.sessions[0].closed is False
    finally:
        application.close()
    assert factory.sessions[0].closed is True


def test_approval_round_trip_resumes_the_same_turn(tmp_path: Path) -> None:
    factory = ScriptedFactory(approval=True)
    application, thread_id = _application(tmp_path, factory)
    try:
        started = application.turns.start(thread_id, prompt="Write it")
        waiting = _wait_for(application, started.turn.id, TurnStatus.WAITING_APPROVAL)
        approval = waiting.approvals[0]

        resolved = application.approvals.respond(
            approval.id, decision=ApprovalStatus.APPROVED_ONCE
        )
        completed = _wait_for(application, started.turn.id, TurnStatus.COMPLETED)

        assert resolved.status is ApprovalStatus.APPROVED_ONCE
        assert completed.approvals[0].status is ApprovalStatus.APPROVED_ONCE
        tool = next(
            item for item in completed.items if item.kind is ItemKind.FILE_CHANGE
        )
        assert tool.status is ItemStatus.COMPLETED
    finally:
        application.close()


def test_a_refused_plan_update_is_no_error(tmp_path: Path) -> None:
    application, thread_id = _application(tmp_path, RefusedPlanFactory())
    try:
        started = application.turns.start(thread_id, prompt="Plan it")
        snapshot = _wait_for(application, started.turn.id, TurnStatus.COMPLETED)

        assert ItemKind.ERROR not in {item.kind for item in snapshot.items}
    finally:
        application.close()


def test_a_call_the_user_denies_is_declined_not_failed(tmp_path: Path) -> None:
    factory = ScriptedFactory(approval=True)
    application, thread_id = _application(tmp_path, factory)
    try:
        started = application.turns.start(thread_id, prompt="Write it")
        waiting = _wait_for(application, started.turn.id, TurnStatus.WAITING_APPROVAL)

        application.approvals.respond(
            waiting.approvals[0].id, decision=ApprovalStatus.DENIED
        )
        completed = _wait_for(application, started.turn.id, TurnStatus.COMPLETED)

        tool = next(
            item for item in completed.items if item.kind is ItemKind.FILE_CHANGE
        )
        assert tool.status is ItemStatus.DECLINED
        assert tool.payload["isError"] is True
    finally:
        application.close()


def test_interrupt_cancels_background_turn_and_leaves_terminal_state(
    tmp_path: Path,
) -> None:
    factory = ScriptedFactory(hang=True)
    application, thread_id = _application(tmp_path, factory)
    try:
        started = application.turns.start(thread_id, prompt="Wait")
        _wait_for(application, started.turn.id, TurnStatus.RUNNING)

        accepted, _turn = application.turns.interrupt(thread_id, started.turn.id)
        interrupted = _wait_for(application, started.turn.id, TurnStatus.INTERRUPTED)

        assert accepted is True
        assert _turn.status is TurnStatus.INTERRUPTED
        assert interrupted.turn.stop_reason == "interrupted"
        assert factory.sessions[0].closed is False
        assert all(
            item.status not in {ItemStatus.PENDING, ItemStatus.IN_PROGRESS}
            for item in interrupted.items
        )
        canonical = application.session_store.get_session(thread_id)
        assert canonical is not None
        marker = next(
            message
            for message in canonical.messages
            if message.metadata.get("source") == "turn_interrupt"
        )
        assert marker.metadata["turnId"] == started.turn.id
        assert marker.metadata["modelVisible"] is True
        assert any(
            event.type == "turn.completed" and event.turn_id == started.turn.id
            for event in application.events.replay(thread_id)
        )
    finally:
        application.close()
    assert factory.sessions[0].closed is True


def test_interrupted_turn_persists_usage_and_accounts_it_to_active_goal(
    tmp_path: Path,
) -> None:
    application, thread_id = _application(tmp_path, UsageThenHangFactory())
    try:
        goal = application.goals.create(
            thread_id,
            objective="Finish the task",
            start=False,
        )
        started = application.turns.start(thread_id, prompt="Begin")
        deadline = time.monotonic() + 2
        while not any(
            event.type == "turn.usage.recorded" and event.turn_id == started.turn.id
            for event in application.events.replay(thread_id, limit=1000)
        ):
            assert time.monotonic() < deadline
            time.sleep(0.01)

        application.turns.interrupt(thread_id, started.turn.id)
        snapshot = _wait_for(
            application,
            started.turn.id,
            TurnStatus.INTERRUPTED,
        )

        completion = next(
            item for item in snapshot.items if item.kind is ItemKind.COMPLETION
        )
        assert completion.payload["usage"] == {
            "prompt_tokens": 17,
            "completion_tokens": 8,
            "total_tokens": 25,
        }
        updated_goal = application.goals.read(thread_id)
        deadline = time.monotonic() + 2
        while updated_goal is not None and updated_goal.tokens_used != 25:
            assert time.monotonic() < deadline
            time.sleep(0.01)
            updated_goal = application.goals.read(thread_id)
        assert updated_goal is not None
        assert updated_goal.id == goal.id
        assert updated_goal.tokens_used == 25
        assert updated_goal.status.value == "active"
    finally:
        application.close()


def test_duplicate_response_usage_is_idempotent(tmp_path: Path) -> None:
    application, thread_id = _application(tmp_path, DuplicateUsageFactory())
    try:
        started = application.turns.start(thread_id, prompt="Count once")
        snapshot = _wait_for(application, started.turn.id, TurnStatus.COMPLETED)

        completion = next(
            item for item in snapshot.items if item.kind is ItemKind.COMPLETION
        )
        assert completion.payload["usage"]["total_tokens"] == 10
        usage_events = [
            event
            for event in application.events.replay(thread_id, limit=1000)
            if event.type == "turn.usage.recorded"
        ]
        assert len(usage_events) == 1
    finally:
        application.close()


def test_legacy_session_usage_remains_compatible_without_incremental_events(
    tmp_path: Path,
) -> None:
    application, thread_id = _application(tmp_path, LegacyUsageFactory())
    try:
        started = application.turns.start(thread_id, prompt="Legacy adapter")
        snapshot = _wait_for(application, started.turn.id, TurnStatus.COMPLETED)

        completion = next(
            item for item in snapshot.items if item.kind is ItemKind.COMPLETION
        )
        assert completion.payload["usage"] == {
            "prompt_tokens": 6,
            "completion_tokens": 4,
            "total_tokens": 10,
        }
    finally:
        application.close()


def test_interrupt_cancels_pending_approval(tmp_path: Path) -> None:
    factory = ScriptedFactory(approval=True)
    application, thread_id = _application(tmp_path, factory)
    try:
        started = application.turns.start(thread_id, prompt="Write, then stop")
        _wait_for(application, started.turn.id, TurnStatus.WAITING_APPROVAL)

        application.turns.interrupt(thread_id, started.turn.id)
        interrupted = _wait_for(application, started.turn.id, TurnStatus.INTERRUPTED)

        assert interrupted.approvals[0].status is ApprovalStatus.CANCELLED
        approval_item = next(
            item for item in interrupted.items if item.kind is ItemKind.APPROVAL_REQUEST
        )
        assert approval_item.status is ItemStatus.DECLINED
    finally:
        application.close()


def test_open_recovers_incomplete_turn_and_pending_approval(tmp_path: Path) -> None:
    factory = ScriptedFactory()
    first, thread_id = _application(tmp_path, factory)
    database_path = first.database.path
    goal = first.goals.create(
        thread_id,
        objective="Survive a restart",
        start=False,
    )
    first.close()
    now = datetime.now(UTC)
    with first.database.transaction() as connection:
        threads = ThreadRepository(connection)
        thread = threads.get(thread_id)
        assert thread is not None
        threads.update(replace(thread, status=ThreadStatus.WAITING, updated_at=now))
        turns = TurnRepository(connection)
        turn = Turn(
            thread_id=thread_id,
            ordinal=turns.next_ordinal(thread_id),
            prompt="Interrupted by crash",
            goal_id=goal.id,
            status=TurnStatus.WAITING_APPROVAL,
            started_at=now,
        )
        turns.add(turn)
        items = ItemRepository(connection)
        approval_item = Item(
            thread_id=thread_id,
            turn_id=turn.id,
            ordinal=1,
            kind=ItemKind.APPROVAL_REQUEST,
            status=ItemStatus.PENDING,
            summary="Approval required",
            created_at=now,
            updated_at=now,
        )
        items.add(approval_item)
        ApprovalRepository(connection).add(
            Approval(
                thread_id=thread_id,
                turn_id=turn.id,
                item_id=approval_item.id,
                category=ApprovalCategory.FILE_WRITE,
                request={"toolName": "write"},
                requested_at=now,
            )
        )
        EventRepository(connection).append(
            thread_id=thread_id,
            turn_id=turn.id,
            type="turn.usage.recorded",
            payload={
                "responseOrdinal": 1,
                "usage": {
                    "prompt_tokens": 31,
                    "completion_tokens": 9,
                    "total_tokens": 40,
                },
            },
        )

    recovered = DeepCodeApplication.open(database_path, session_factory=factory)
    try:
        snapshot = recovered.turns.read(turn.id)
        assert snapshot.turn.status is TurnStatus.INTERRUPTED
        assert snapshot.turn.stop_reason == "application_restarted"
        assert snapshot.approvals[0].status is ApprovalStatus.CANCELLED
        assert snapshot.items[0].status is ItemStatus.DECLINED
        assert snapshot.items[-1].kind is ItemKind.COMPLETION
        assert snapshot.items[-1].payload["usage"]["total_tokens"] == 40
        recovered_goal = recovered.goals.read(thread_id)
        assert recovered_goal is not None
        assert recovered_goal.tokens_used == 40
        # Nobody may be watching after a restart: the Goal waits for the user.
        assert recovered_goal.status.value == "paused"
        assert recovered.threads.read(thread_id).status is ThreadStatus.IDLE
        event_types = [event.type for event in recovered.events.replay(thread_id)]
        assert "turn.recovered" in event_types
        assert "thread.status_changed" in event_types
        assert event_types[-2:] == ["goal.updated", "goal.paused"]
    finally:
        recovered.close()


def test_execution_registry_bounds_concurrent_turns(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    factory = ScriptedFactory(hang=True)
    application = DeepCodeApplication.open(
        tmp_path / "state.sqlite3",
        session_factory=factory,
        max_concurrent_turns=1,
    )
    project = application.projects.add(str(workspace), trust_state=TrustState.TRUSTED)
    first_thread = application.threads.start(project.id, title="First")
    second_thread = application.threads.start(project.id, title="Second")
    third_thread = application.threads.start(project.id, title="Third")
    try:
        first = application.turns.start(first_thread.id, prompt="first")
        second = application.turns.start(second_thread.id, prompt="second")
        third = application.turns.start(third_thread.id, prompt="third")
        _wait_for(application, first.turn.id, TurnStatus.RUNNING)
        time.sleep(0.05)
        assert application.turns.read(second.turn.id).turn.status is TurnStatus.QUEUED
        assert application.turns.read(third.turn.id).turn.status is TurnStatus.QUEUED

        assert application.turns.interrupt(third_thread.id, third.turn.id)[0] is True
        _wait_for(application, third.turn.id, TurnStatus.INTERRUPTED)

        application.turns.interrupt(first_thread.id, first.turn.id)
        _wait_for(application, first.turn.id, TurnStatus.INTERRUPTED)
        _wait_for(application, second.turn.id, TurnStatus.RUNNING)
        application.turns.interrupt(second_thread.id, second.turn.id)
        _wait_for(application, second.turn.id, TurnStatus.INTERRUPTED)
    finally:
        application.close()


def test_application_close_drains_running_and_queued_turns(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    database_path = tmp_path / "state.sqlite3"
    factory = ScriptedFactory(hang=True)
    application = DeepCodeApplication.open(
        database_path,
        session_factory=factory,
        max_concurrent_turns=1,
    )
    project = application.projects.add(str(workspace), trust_state=TrustState.TRUSTED)
    first_thread = application.threads.start(project.id, title="Running")
    second_thread = application.threads.start(project.id, title="Queued")
    first = application.turns.start(first_thread.id, prompt="run")
    second = application.turns.start(second_thread.id, prompt="queue")
    _wait_for(application, first.turn.id, TurnStatus.RUNNING)
    assert application.turns.read(second.turn.id).turn.status is TurnStatus.QUEUED

    application.close()

    reopened = DeepCodeApplication.open(database_path, session_factory=factory)
    try:
        assert reopened.turns.read(first.turn.id).turn.status is TurnStatus.INTERRUPTED
        assert reopened.turns.read(second.turn.id).turn.status is TurnStatus.INTERRUPTED
        event_types = [event.type for event in reopened.events.replay(second_thread.id)]
        assert "turn.completed" in event_types
        assert "turn.recovered" not in event_types
    finally:
        reopened.close()


def test_image_turn_is_refused_at_admission_when_model_is_text_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A text-only model must not be sent an image and then retried blind.

    The provider used to accept the request, 400 on the image, strip it and
    retry — a doomed round-trip the user pays for. Admission now refuses the
    turn before it is persisted, naming the model and the remedy.
    """
    application, thread_id = _application(tmp_path, ScriptedFactory())
    llm = application.turns.llm_configuration
    original_resolve = llm.resolve

    def text_only_resolve(workspace, selection):
        profile = original_resolve(workspace, selection)
        return replace(
            profile,
            model_id="deepseek-v4-pro",
            input_modalities=("text",),
        )

    monkeypatch.setattr(llm, "resolve", text_only_resolve)
    try:
        with pytest.raises(InvalidArgumentError, match="does not accept image input"):
            application.turns.start(
                thread_id,
                prompt="what is in this picture?",
                images=("data:image/png;base64,AAAA",),
            )
        assert application.turns.list_for_thread(thread_id) == ()
    finally:
        application.close()
