"""Continue a sub-agent run recorded by a previous process.

A sub-agent's in-memory conversation dies with its parent. The run journal
(``core.harness.agents.journal``) keeps the bounded user/assistant history
that a later process needs to pick the conversation back up, so `deepcode
agents resume` can start a *new* AgentSession seeded with it and continue the
task instead of starting over.

What cannot be resumed: a run whose owning process is still alive (its child
may be idle and waiting for `send_message`), a non-native backend (it answers
once and keeps no conversation), and any isolated worktree that was never
merged — resume works in the run's recorded workspace, which is where a
finished child's work landed.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from core.harness.agents.journal import AgentJournal, AgentRecord, JournalRun

NATIVE_BACKEND = "native"
DEFAULT_RESUME_MESSAGE = "Continue the task from where you stopped."


class ResumeError(RuntimeError):
    """The recorded run cannot be resumed (live, external, or not found)."""


@dataclass(frozen=True, slots=True)
class ResumeResult:
    agent_id: str
    run_id: str
    workspace: str
    reply: str
    turns: int


def find_resumable(
    agent_id: str,
    *,
    run_id: str | None = None,
    workspace: str | None = None,
    root: str | None = None,
) -> tuple[JournalRun, AgentRecord]:
    """Locate a recorded child and reject the states that cannot resume."""
    found = AgentJournal.find_agent(
        agent_id, root=root, workspace=workspace, run_id=run_id
    )
    if found is None:
        raise ResumeError(f"no recorded sub-agent named {agent_id!r}")
    run, record = found
    if record.backend != NATIVE_BACKEND:
        raise ResumeError(
            f"{agent_id} ran on the {record.backend} backend, which keeps no "
            "conversation; re-spawn the task instead of resuming it"
        )
    if run.live():
        raise ResumeError(
            f"{agent_id} belongs to a live process (pid {run.pid}); use the "
            "running session's send_message/wait_agent instead of resuming"
        )
    return run, record


def _seed_history(record: AgentRecord) -> list[dict[str, str]]:
    """The stored conversation, or the original task when none was recorded."""
    if record.history:
        return [dict(message) for message in record.history]
    return [{"role": "user", "content": record.task}]


async def _build_session(
    workspace: str,
    *,
    model: str | None,
    trust: bool,
) -> Any:
    """The one seam a test replaces: a session with tools over ``workspace``."""
    from core.agent_setup import SYSTEM_PROMPT, build_agent_session
    from core.harness.permissions import PermissionMode

    session, _resolved_model, _engine = build_agent_session(
        workspace=workspace,
        model=model,
        system_prompt=SYSTEM_PROMPT,
        allow_spawn=False,
        default_permission_mode=PermissionMode.FULL_AUTO,
        project_trusted=trust,
    )
    return session


def _persist(
    run: JournalRun,
    record: AgentRecord,
    *,
    reply: str,
    history: list[dict[str, Any]],
    model: str | None,
    root: str | None = None,
) -> None:
    """Write the continued conversation back so the next resume sees it."""
    journal = AgentJournal(run.workspace, run_id=run.run_id, root=root)
    journal.record(
        SimpleNamespace(
            id=record.agent_id,
            task=record.task,
            status="idle",
            backend=record.backend,
            isolate=False,
            result=reply or record.result,
            completed_turns=record.completed_turns + 1,
            seed_history=history,
            model=model or record.model,
        )
    )


async def resume_agent(
    agent_id: str,
    message: str = DEFAULT_RESUME_MESSAGE,
    *,
    run_id: str | None = None,
    workspace: str | None = None,
    model: str | None = None,
    trust: bool = False,
    root: str | None = None,
) -> ResumeResult:
    """Run one continuation turn for a recorded child, in a new session."""
    run, record = find_resumable(
        agent_id, run_id=run_id, workspace=workspace, root=root
    )
    prompt = str(message or "").strip()
    if not prompt:
        raise ResumeError("a resume message is required")

    from core.events import UserInput

    session = await _build_session(
        run.workspace, model=model or record.model or None, trust=trust
    )
    try:
        session.load_history(_seed_history(record))
        reply = ""
        async for event in session.run_stream(UserInput(text=prompt)):
            if event.msg.type == "task_complete":
                reply = event.msg.final_text or ""
        history = [dict(item) for item in getattr(session, "history", None) or ()]
    finally:
        await session.aclose()

    _persist(run, record, reply=reply, history=history, model=model, root=root)
    return ResumeResult(
        agent_id=record.agent_id,
        run_id=run.run_id,
        workspace=run.workspace,
        reply=reply,
        turns=record.completed_turns + 1,
    )


def resume(agent_id: str, message: str = DEFAULT_RESUME_MESSAGE, **kwargs: Any):
    """Blocking wrapper for the CLI."""
    return asyncio.run(resume_agent(agent_id, message, **kwargs))


__all__ = [
    "DEFAULT_RESUME_MESSAGE",
    "ResumeError",
    "ResumeResult",
    "find_resumable",
    "resume",
    "resume_agent",
]
