"""AgentControl — the coordination state for model-driven delegation (C2).

Faithful to the reference agent's multi-agent design, adapted to DeepCode:

- **spawn is non-blocking** — it starts a sub-agent as a background task and
  returns its id immediately; several run *concurrently*, bounded by a per-session
  limit (``max_threads``);
- **results flow through the active Turn inbox** — application-backed sessions
  use the same atomic input boundary as user steering; direct CLI sessions use
  a local compatibility mailbox owned by that Agent runtime;
- **wait_agent parks on mailbox activity** (:meth:`wait_for_activity`) rather
  than joining a future — so the parent can keep working and collect results as
  they arrive.

Isolation is DeepCode's own guarantee: each sub-agent may run in its own git
worktree whose result is merged back with 3-way-merge conflict detection; base
git ops are serialised (``_git_lock``) while the sub-agents build in parallel.

Depth is capped at one: a sub-agent session is built with ``allow_spawn=False``
so it gets no delegation tools and cannot recurse.
"""

from __future__ import annotations

from .control_common import (
    DEFAULT_NATIVE_MAX_ITERATIONS,
    SubAgent,
)

import asyncio
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from loguru import logger
from core.agent_runtime.injections import SubagentMessage, TurnInputSink
from core.harness.agents.journal import AgentJournal
from core.harness.permissions import PermissionMode


class AgentControlOps:
    async def _run_subagent(self, sub: SubAgent, workspace: str) -> str:
        from core.agent_runtime.agent_prompts import SYSTEM_PROMPT
        from core.harness.agents.session_contract import build_agent_session
        from core.events import UserInput

        # Per-child composition. The persona and the capture contract ride the
        # system prompt as ADDITIONAL sections — the base prompt stays, so the
        # child keeps the ordinary tool discipline it was trained on.
        prompt_sections = [SYSTEM_PROMPT]
        if sub.persona:
            prompt_sections.append(f"## Persona\n{sub.persona}")
        if sub.skills:
            prompt_sections.append(
                "## Required skills\nLoad and follow these skills before acting: "
                + ", ".join(sub.skills)
            )
        servers = list(dict.fromkeys((*sub.mcp_servers, *sub.required_mcp_servers)))
        if servers:
            prompt_sections.append(
                "## MCP servers\nThis role depends on these MCP servers: "
                + ", ".join(servers)
                + ". Deferred servers must be activated with the runtime activation "
                "tool before the first call."
            )
        if sub.isolate and sub.base_dirty_at_spawn:
            prompt_sections.append(
                "## Isolated worktree note\nAt spawn time the base workspace had "
                "uncommitted changes. This isolated worktree is branched from HEAD "
                "and does not contain them."
            )
        if sub.completion_requirement is not None:
            prompt_sections.append(
                "## Completion requirement\nBefore ending your turn you MUST call `"
                + sub.completion_requirement.tool
                + "`. The turn cannot finish until that tool has been called."
            )
        capture = None
        extra_tools: tuple = ()
        if sub.output_schema is not None:
            from core.harness.agents.structured_result import (
                StructuredResultCapture,
            )

            capture = StructuredResultCapture(sub.output_schema)
            extra_tools = (capture.make_tool(),)
            prompt_sections.append(capture.prompt_addendum())
        tool_filter = None
        denied = frozenset(sub.disallowed_tools)
        if sub.tool_names is not None or denied:
            from core.harness.agents.structured_result import CAPTURE_TOOL_NAME

            allowed = frozenset(sub.tool_names) if sub.tool_names is not None else None
            if capture is not None:
                # The allowlist must never lock out the mandatory submission
                # channel — that would be a self-contradictory composition.
                if allowed is not None:
                    allowed |= {CAPTURE_TOOL_NAME}
                denied = denied - {CAPTURE_TOOL_NAME}

            def tool_filter(names: tuple[str, ...]) -> tuple[str, ...]:
                return tuple(
                    n
                    for n in names
                    if (allowed is None or n in allowed) and n not in denied
                )

        # A child on the shared workspace writes through the parent Turn's
        # capture directly. An isolated child writes into a throwaway
        # worktree, where per-write snapshots could never be restored; its
        # merged files are captured in the BASE by _capture_merge_base.
        checkpoint_capture = None
        if self._checkpoint_capture is not None:
            try:
                shared = os.path.realpath(workspace) == os.path.realpath(
                    self._workspace
                )
            except (OSError, ValueError):
                shared = False
            if shared:
                checkpoint_capture = self._checkpoint_capture

        session = sub.session
        if session is None:
            session, _model, _engine = build_agent_session(
                workspace=workspace,
                model=sub.model or self._model,
                reasoning_effort=sub.reasoning_effort,
                subagent_auto_compact_window=sub.auto_compact_window,
                completion_requirement=sub.completion_requirement,
                max_iterations=(
                    sub.max_iterations
                    if sub.max_iterations is not None
                    else DEFAULT_NATIVE_MAX_ITERATIONS
                ),
                system_prompt="\n\n".join(prompt_sections),
                execution_profile=self._execution_profile,
                allow_spawn=False,  # depth cap: sub-agents cannot spawn again
                injection_callback=self._make_inbox_drainer(sub),
                agent_context=(sub.id, "subagent"),  # fires SubagentStart/Stop hooks
                agent_role=sub.role,
                approval_callback=self._approval_callback,
                permission_mode_override=(
                    PermissionMode(sub.permission_mode)
                    if sub.permission_mode
                    else (
                        self._permission_mode
                        if self._execution_security_profile is None
                        else None
                    )
                ),
                execution_security_profile=self._execution_security_profile,
                runtime=self._runtime,
                checkpoint_capture=checkpoint_capture,
                project_trusted=self._project_trusted,
                project_hook_approval=self._project_hook_approval,
                additional_directories=self._additional_directories,
                extra_tools=extra_tools,
                tool_filter=tool_filter,
                cost_budget=self._cost_budget,
            )
            sub.session = session
            if sub.seed_history:
                # fork_turns seed on the first turn; the session is then reused
                # for follow-up turns, so later turns continue in place.
                session.load_history(sub.seed_history)
        try:
            final = ""
            async for event in session.run_stream(UserInput(text=sub.task)):
                if event.msg.type == "task_complete":
                    final = event.msg.final_text or ""
            # Carry the finished conversation forward (journal / resume / a
            # rebuilt session after a soft interrupt).
            history = getattr(session, "history", None)
            if history is not None:
                sub.seed_history = [dict(m) for m in history]
            audit = self._audit_child_tool_calls(sub, history)
            from core.event_schema import TaskObservation

            observation = TaskObservation(
                content=(final or "")[:2000], task_id=sub.id
            ).to_dict()
            self.task_observations.append(observation)
            logger.bind(subagent_observation=observation).info(
                "subagent observation task_id={} turns={}",
                sub.id,
                sub.completed_turns,
            )
            if capture is not None:
                structured = capture.render()
                if structured is None:
                    # dsh's rule: a structured delegation without a submission
                    # is a failure, not a prose answer quietly standing in.
                    raise RuntimeError(
                        "sub-agent finished without submitting a structured "
                        f"result; its last message: {final.strip()[:400]!r}"
                    )
                if audit:
                    structured = f"{structured}\n\n{audit}"
                return structured
            result = final.strip() or "(sub-agent produced no summary)"
            return f"{result}\n\n{audit}" if audit else result
        except BaseException:
            # Interrupt/timeout/failure: close the session so the next turn
            # rebuilds it from seed_history (a clean conversation).
            await self._close_child_session(sub)
            raise
        finally:
            self._dump_transcript(sub, session)


    @staticmethod
    def _audit_child_tool_calls(sub: SubAgent, history: Any) -> str:
        """Post-hoc audit: flag tool calls outside the child's declared allowlist.

        A child's allowlist narrowing is enforced by the registry filter; this
        audit turns any silent bypass (e.g. a tool added by a hook) into a
        visible warning on the result the parent receives.
        """

        if history is None:
            return ""
        if sub.tool_names is None and not sub.disallowed_tools:
            return ""
        from core.fanout_guard import forbidden_calls

        calls: list[dict[str, Any]] = []
        for message in history:
            if not isinstance(message, dict):
                continue
            for raw in message.get("tool_calls") or []:
                if not isinstance(raw, dict):
                    continue
                fn = (
                    raw.get("function") if isinstance(raw.get("function"), dict) else {}
                )
                name = fn.get("name") or raw.get("name") or ""
                if name:
                    calls.append({"tool": str(name)})
        allowed = sub.tool_names if sub.tool_names is not None else None
        if allowed is None:
            banned = set(sub.disallowed_tools)
            offenders = [c for c in calls if c["tool"] in banned]
        else:
            offenders = forbidden_calls(calls, list(allowed))
        if not offenders:
            return ""
        names = ", ".join(sorted({str(c["tool"]) for c in offenders}))
        return (
            f"[tool-call audit] {len(offenders)} call(s) outside the sub-agent's "
            f"allowlist: {names}"
        )


    def _dump_transcript(self, sub: SubAgent, session: Any) -> None:
        """Report the child's full conversation to the host's transcript sink.

        The autopsy channel (dsh children are session-backed; DeepCode's were
        invisible): every finished or failed turn hands the host the complete
        message list, so a parent Session can keep a per-child transcript its
        user can actually inspect. Absent sink or failure never disturbs the
        run — visibility must not break the thing it observes.
        """
        if self._transcript_sink is None:
            return
        history = getattr(session, "history", None)
        if history is None:
            return
        self._write_transcript(sub, history)


    def _write_transcript(self, sub: SubAgent, messages: Any) -> None:
        if self._transcript_sink is None:
            return
        try:
            self._transcript_sink(
                sub.id,
                sub.task,
                sub.status,
                [dict(m) for m in messages],
            )
        except Exception:  # noqa: BLE001 - observability must not kill the run
            logger.exception("sub-agent transcript could not be written: {}", sub.id)


    def _persist(self, sub: SubAgent, *, created: bool = False) -> None:
        """Best-effort durable record so the run outlives this process."""
        if self._journal is None:
            return
        try:
            self._journal.record(sub, created=created)
        except Exception:  # noqa: BLE001 - history must not kill the child
            logger.exception("sub-agent run record could not be written: {}", sub.id)


    def _post(self, agent_id: str, message: str) -> None:
        self._mailbox_sequence += 1
        message_id = f"subagent:{agent_id}:{self._mailbox_sequence}"
        target_turn_id = (
            self._active_turn_id_provider()
            if self._active_turn_id_provider is not None
            else None
        )
        if self._runtime_input_sink is not None:
            delivered = False
            if target_turn_id:
                delivered = bool(
                    self._runtime_input_sink(
                        SubagentMessage(
                            message_id=message_id,
                            target_turn_id=target_turn_id,
                            agent_id=agent_id,
                            payload=message,
                        )
                    )
                )
            if not delivered and self._context_note_sink is not None:
                # The result lost the active-Turn race (the Turn closed before
                # the sub-agent finished, or the mailbox refused it). Append
                # it straight to the canonical Session as a between-turns
                # message: the next acquire reloads visible history and the
                # model sees it at the start of its next Turn — instead of
                # the result surviving only on SubAgent.result, unread.
                try:
                    self._context_note_sink(
                        message, "subagent", already_in_history=False
                    )
                except Exception:  # noqa: BLE001 - persistence must not kill _run
                    logger.exception(
                        "late sub-agent result could not be persisted: {}",
                        agent_id,
                    )
        else:
            self._mailbox.append(
                (
                    message_id,
                    agent_id,
                    message,
                )
            )
        self._activity.set()


    async def wait_for_activity(self, timeout: float | None) -> str:
        """Park until a sub-agent posts to the mailbox, or timeout. Returns a
        short outcome; the messages themselves reach the model via injection."""
        if self._mailbox:
            return "One or more sub-agents have results waiting."
        if self.active_count() == 0:
            return "No sub-agents are running."
        self._activity.clear()
        # Re-check after clearing: a result posted in the check→clear window set
        # the event we just reset, but its message is safe in the mailbox.
        if self._mailbox:
            return "One or more sub-agents have results waiting."
        try:
            await asyncio.wait_for(self._activity.wait(), timeout=timeout)
        except TimeoutError:
            return "Wait timed out; sub-agents are still running."
        return "One or more sub-agents finished."


    async def drain_injections(
        self,
        limit: int | None = None,
    ) -> list[SubagentMessage]:
        """Pop pending mailbox messages as user-role injections for the parent's
        next turn. Wired as the run's ``injection_callback``."""
        if not self._mailbox:
            return []
        target_turn_id = (
            self._active_turn_id_provider()
            if self._active_turn_id_provider is not None
            else self._local_runtime_id
        )
        if not target_turn_id:
            return []
        take = self._mailbox if limit is None else self._mailbox[:limit]
        self._mailbox = self._mailbox[len(take) :]
        if not self._mailbox:
            self._activity.clear()
        return [
            SubagentMessage(
                message_id=message_id,
                target_turn_id=target_turn_id,
                agent_id=agent_id,
                payload=payload,
            )
            for message_id, agent_id, payload in take
        ]


    async def close(self) -> None:
        """Release all running sub-agents before session teardown returns."""

        await self.cancel_running()


    async def cancel_running(self) -> None:
        """Cancel and join every child task owned by the active parent Turn.

        Cancellation is not complete when :meth:`asyncio.Task.cancel` returns;
        child cleanup runs while the resulting ``CancelledError`` unwinds.  The
        parent therefore joins each task so no sub-agent can keep using tools,
        network access, or its worktree after the Turn becomes terminal.
        """

        handles = tuple(
            sub.handle
            for sub in self._agents.values()
            if sub.handle is not None and not sub.handle.done()
        )
        for handle in handles:
            # A second cancel while the child is unwinding would interrupt its
            # AgentSession.aclose() finally block. One cancellation request is
            # sufficient; all callers still join the same task below.
            if handle.cancelling() == 0:
                handle.cancel()
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)
