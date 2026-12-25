"""Hook bridge and hook-lifecycle mixin for AgentSession."""

from __future__ import annotations

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from time import monotonic
from typing import Any
from uuid import uuid4

from loguru import logger

from core.agent_runtime.hook import AgentHook, AgentHookContext
from core.agent_runtime.tools.base import ToolResult
from core.agent_runtime.tools.model_notes import without_error_hint
from core.agent_runtime.tools.registry import ToolRegistry
from core.events.protocol import (
    PLAN_TOOL_NAMES,
    AgentMessageCompleted,
    AgentMessageDelta,
    AgentMessagePhase,
    AgentReasoningCompleted,
    AgentReasoningDelta,
    AgentReasoningStarted,
    ModelUsageRecorded,
    ToolCompleted,
    ToolStarted,
    describe_tool_activity,
    parse_plan_update,
    summarize_call,
    summarize_result,
)
from core.reasoning import ReasoningAvailability, ReasoningChannel

_DEFAULT_MAX_TOOL_RESULT_CHARS = 25_000
_DEFAULT_TOOL_LOOP_TEMPERATURE = 0.1


def _one_line_detail(value: str, *, limit: int = 80) -> str:
    """Bound a tool-declared presentation value without inspecting its data."""

    if not isinstance(value, str):
        return ""
    text = value.strip().splitlines()[0] if value.strip() else ""
    return text[:limit] + ("…" if len(text) > limit else "")


def display_preview(result: Any, *, hook_context_at: int | None = None) -> str:
    """The bounded preview of a tool result that people see.

    It leaves out what only the model needs: the error hint, and hook context
    from ``hook_context_at`` on (see ``ToolEvent``). Used for a live Turn's
    tool items and for those rebuilt from the session file, so both read the
    same.
    """
    if hook_context_at is not None:
        result = result[:hook_context_at]
    if isinstance(result, str):
        # A ToolResult is a str too; the preview needs only its text.
        result = without_error_hint(str(result))
    return summarize_result(result)


def _is_error_result(result: Any) -> bool:
    if isinstance(result, ToolResult):
        return result.is_error
    text = result if isinstance(result, str) else str(result)
    stripped = text.lstrip()
    return stripped.startswith("Error") or "permission denied" in stripped[:40]


def _stop_continuation_reason(outcome: Any) -> str | None:
    if isinstance(outcome, str):
        reason = outcome.strip()
        return reason or None
    if outcome is None or not getattr(outcome, "block", False):
        return None
    reason = getattr(outcome, "block_reason", None)
    return reason.strip() if isinstance(reason, str) and reason.strip() else None


class _EventEmittingHook(AgentHook):
    """Bridge kernel hook callbacks onto the event queue in real time."""

    def __init__(
        self,
        emit,
        *,
        streaming: bool = False,
        emit_deltas: bool | None = None,
        usage_sink=None,
        reasoning_effort: str | None = None,
        tools: ToolRegistry | None = None,
    ) -> None:
        super().__init__()
        self._emit = emit
        self._streaming = streaming
        self._emit_deltas = streaming if emit_deltas is None else emit_deltas
        self._usage_sink = usage_sink
        self._reasoning_effort = reasoning_effort
        self._tools = tools
        self._reasoning_context_id: int | None = None
        self._reasoning_id: str | None = None
        self._reasoning_summary = ""
        self._reasoning_trace = ""
        self._reasoning_started_at: float | None = None
        self._message_id: str | None = None
        self._message_text = ""
        self._last_message_id: str | None = None
        self._last_message_text = ""

    def wants_streaming(self) -> bool:
        # Routes the kernel through chat_stream_with_retry so assistant text
        # arrives as deltas; each delta is forwarded onto the event queue.
        return self._streaming

    async def before_model_request(self, context: AgentHookContext) -> None:
        """Arm one displayable provider response.

        Internal compaction requests do not cross this boundary, so their
        reasoning never leaks into the user transcript.
        """

        self._reasoning_context_id = id(context)
        self._reasoning_id = None
        self._reasoning_summary = ""
        self._reasoning_trace = ""
        self._reasoning_started_at = monotonic()

    async def on_stream(self, context: AgentHookContext, delta: str) -> None:
        if not delta:
            return
        if self._message_id is None:
            self._message_id = uuid4().hex
            self._message_text = ""
        self._message_text += delta
        if self._emit_deltas:
            self._emit(
                AgentMessageDelta(
                    delta=delta,
                    message_id=self._message_id,
                )
            )

    def _ensure_reasoning_started(self) -> str:
        reasoning_id = self._reasoning_id
        if reasoning_id is None:
            reasoning_id = uuid4().hex
            self._reasoning_id = reasoning_id
            self._emit(
                AgentReasoningStarted(
                    reasoning_id=reasoning_id,
                    effort=self._reasoning_effort,
                )
            )
        return reasoning_id

    def _emit_reasoning_delta(
        self,
        channel: ReasoningChannel,
        delta: str,
    ) -> None:
        if not delta:
            return
        reasoning_id = self._ensure_reasoning_started()
        self._emit(
            AgentReasoningDelta(
                reasoning_id=reasoning_id,
                channel=channel,
                delta=delta,
            )
        )

    async def on_reasoning_stream(
        self,
        context: AgentHookContext,
        delta: str,
        channel: ReasoningChannel,
    ) -> None:
        if not delta or id(context) != self._reasoning_context_id:
            return
        if channel is ReasoningChannel.SUMMARY:
            self._reasoning_summary += delta
        else:
            self._reasoning_trace += delta
        if self._emit_deltas:
            self._emit_reasoning_delta(channel, delta)

    async def on_stream_end(
        self,
        context: AgentHookContext,
        *,
        resuming: bool,
    ) -> None:
        """Close one provider response item without deciding the final answer.

        Every response segment first completes as commentary. AgentSession
        upgrades the actual last segment to ``final_answer`` after all stop
        hooks and injections have settled.
        """

        if not self._emit_deltas:
            self._message_id = None
            self._message_text = ""
            return
        response_text = (
            context.response.content
            if context.response is not None
            and isinstance(context.response.content, str)
            else ""
        )
        text = response_text or self._message_text
        if not text:
            self._message_id = None
            self._message_text = ""
            return
        message_id = self._message_id or uuid4().hex
        self._emit(
            AgentMessageCompleted(
                message_id=message_id,
                text=text,
                phase=AgentMessagePhase.COMMENTARY,
            )
        )
        self._last_message_id = message_id
        self._last_message_text = text
        self._message_id = None
        self._message_text = ""

    async def on_model_response(self, context: AgentHookContext) -> None:
        usage = {
            str(key): value
            for key, value in context.usage.items()
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        }
        if usage:
            if self._usage_sink is not None:
                self._usage_sink(usage)
            self._emit(
                ModelUsageRecorded(
                    response_ordinal=context.response_ordinal,
                    usage=usage,
                )
            )
        if id(context) != self._reasoning_context_id or context.response is None:
            return

        response = context.response
        summary = response.reasoning_summary or self._reasoning_summary
        trace = response.reasoning_content or self._reasoning_trace
        if trace and trace == summary:
            trace = ""
        has_opaque_state = bool(response.provider_state or response.thinking_blocks)
        if not summary and not trace and not has_opaque_state:
            self._reasoning_context_id = None
            self._reasoning_started_at = None
            return

        if not self._emit_deltas:
            self._emit_reasoning_delta(ReasoningChannel.SUMMARY, summary)
            self._emit_reasoning_delta(ReasoningChannel.PROVIDER_TRACE, trace)
        else:
            if summary.startswith(self._reasoning_summary):
                self._emit_reasoning_delta(
                    ReasoningChannel.SUMMARY,
                    summary[len(self._reasoning_summary) :],
                )
            if trace.startswith(self._reasoning_trace):
                self._emit_reasoning_delta(
                    ReasoningChannel.PROVIDER_TRACE,
                    trace[len(self._reasoning_trace) :],
                )

        reasoning_id = self._ensure_reasoning_started()
        started_at = self._reasoning_started_at
        duration_ms = (
            max(0, int((monotonic() - started_at) * 1000))
            if started_at is not None
            else None
        )
        self._emit(
            AgentReasoningCompleted(
                reasoning_id=reasoning_id,
                summary_text=summary,
                trace_text=trace,
                availability=(
                    ReasoningAvailability.AVAILABLE
                    if summary or trace
                    else ReasoningAvailability.OPAQUE
                ),
                effort=self._reasoning_effort,
                duration_ms=duration_ms,
            )
        )
        self._reasoning_context_id = None
        self._reasoning_id = None
        self._reasoning_summary = ""
        self._reasoning_trace = ""
        self._reasoning_started_at = None

    def final_message_id(self, text: str) -> str:
        """Reuse the streamed item's ID only when its authoritative text matches."""

        if self._last_message_id is not None and self._last_message_text == text:
            return self._last_message_id
        return uuid4().hex

    async def before_execute_tools(self, context: AgentHookContext) -> None:
        for call in context.tool_calls:
            detail: str | None = None
            if self._tools is not None:
                tool = self._tools.get(call.name)
                if tool is not None:
                    try:
                        detail = tool.presentation_detail(call.arguments)
                    except Exception as exc:  # noqa: BLE001 - presentation boundary
                        logger.warning(
                            "Ignoring unsafe tool presentation detail ({})",
                            type(exc).__name__,
                        )
                        detail = ""
            if detail is None:
                detail = summarize_call(call.name, call.arguments)
            else:
                detail = _one_line_detail(detail)
            self._emit(
                ToolStarted(
                    call_id=call.id,
                    name=call.name,
                    detail=detail,
                    activity=describe_tool_activity(call.name, call.arguments),
                )
            )

    async def after_iteration(self, context: AgentHookContext) -> None:
        # The runner reports one event per call, in order.
        for call, result, event in zip(
            context.tool_calls, context.tool_results, context.tool_events
        ):
            is_error = _is_error_result(result)
            if call.name.lower() in PLAN_TOOL_NAMES and not is_error:
                try:
                    self._emit(parse_plan_update(call.arguments))
                except ValueError:
                    logger.warning(
                        "plan tool succeeded but its arguments could not be projected"
                    )
            self._emit(
                ToolCompleted(
                    call_id=call.id,
                    name=call.name,
                    is_error=is_error,
                    result_preview=display_preview(
                        result, hook_context_at=event.get("hook_context_at")
                    ),
                    denied=event.get("status") == "denied",
                )
            )


class SessionHookMixin:
    def add_shutdown_callback(self, callback: Callable[[], Any]) -> None:
        """Register a best-effort callback to run once during :meth:`aclose`.

        The callback may be sync or async; a failure is logged and never
        blocks session teardown.
        """

        self._shutdown_callbacks.append(callback)

    async def _run_shutdown_callbacks(self) -> None:
        callbacks = list(self._shutdown_callbacks)
        self._shutdown_callbacks.clear()
        for callback in callbacks:
            try:
                result = callback()
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - teardown is best-effort
                logger.exception("session shutdown callback failed")

    async def aclose(self) -> None:
        """Cancel active work and release session-owned tool processes."""

        task = self._active_turn_task or self._current_task
        if task is not None and not task.done():
            if task.cancelling() == 0:
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._run_end_hook(reason="other")
        await self._run_shutdown_callbacks()
        control = getattr(self, "_agent_control", None)
        if control is not None:
            await control.close()
        if self._mcp_runtime is not None:
            await self._mcp_runtime.aclose()
        await self._tools.aclose()
        if self._provider_cleanup is not None:
            await self._provider_cleanup()
            self._provider_cleanup = None
        try:
            from core.extension_api.runtime_bridge import flush_trace_if_configured

            flush_trace_if_configured()
        except Exception:  # noqa: BLE001 - trace export is best effort
            pass

    async def _cancel_turn_subagents(self) -> None:
        """Stop delegated work without letting repeated Stop interrupt teardown."""

        control = getattr(self, "_agent_control", None)
        if control is not None:
            cleanup_task = asyncio.create_task(control.cancel_running())
            while True:
                try:
                    await asyncio.shield(cleanup_task)
                    break
                except asyncio.CancelledError:
                    # Stop can race with the short finishing phase. It may
                    # cancel the parent Turn, but it must not cancel child
                    # teardown or suppress the terminal event. Further Stop
                    # requests see the parent task's cancelling state and do
                    # not inject another cancellation.
                    if cleanup_task.cancelled():
                        raise
                    if cleanup_task.done():
                        cleanup_task.result()
                        break

    async def _run_start_hook(self):
        """Run SessionStart, or SubagentStart when this is a sub-agent session.

        Returns the start outcome (context + optional block) or ``None`` if the
        event isn't configured / the hook failed (failures are logged, not fatal).
        """
        engine = self._hooks_engine
        try:
            if self._agent_context is not None:
                if not engine.has_event("SubagentStart"):
                    return None
                agent_id, agent_type = self._agent_context
                return await engine.run_subagent_start(agent_id, agent_type)
            if not engine.has_event("SessionStart"):
                return None
            return await engine.run_session_start("startup")
        except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            logger.exception("start hook failed")
            return None

    async def _run_end_hook(self, reason: str = "other") -> None:
        """Run SessionEnd hooks when the session itself terminates.

        Notification-only: a failure is logged and never crashes the
        shutdown. Fired exactly once from ``submit(Shutdown)`` or the actual
        resource teardown path, whichever comes first. ``other`` is the
        compatible exit reason for a DeepCode runtime shutdown; per-turn
        notifications belong to the Stop event, not SessionEnd.
        """
        async with self._session_end_lock:
            if self._session_end_fired:
                return
            self._session_end_fired = True
            engine = self._hooks_engine
            if engine is None:
                return
            try:
                if self._agent_context is None and engine.has_event("SessionEnd"):
                    await engine.run_session_end(reason=reason)
            except Exception:  # noqa: BLE001 - hooks never crash a shutdown
                logger.exception("session end hook failed")
            finally:
                drain = getattr(engine, "wait_for_background", None)
                if drain is not None:
                    try:
                        await drain(timeout=2.0)
                    except Exception:
                        logger.exception("draining background hooks failed")

    async def _run_model_hook(self, handler, payload_json: str):
        """Run a model-backed (``prompt``/``agent``) hook on this session's provider.

        The hook's ``prompt`` is the instruction. ``$ARGUMENTS`` is replaced by
        the hook payload; without it the payload is appended as context. The
        model's reply is returned as stdout so the ordinary per-event decoder
        applies unchanged.
        """
        import asyncio as _asyncio

        from core.harness.hooks.execution import CommandResult

        prompt = handler.prompt or ""
        if "$ARGUMENTS" in prompt:
            instruction = prompt.replace("$ARGUMENTS", payload_json)
        else:
            instruction = f"{prompt}\n\nHook input (JSON):\n{payload_json}"
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a hook judge for a coding agent. Follow the user's "
                    "hook instruction exactly and reply only with the JSON "
                    "decision it requests. Do not use tools."
                ),
            },
            {"role": "user", "content": instruction},
        ]
        try:
            response = await _asyncio.wait_for(
                self._provider.chat(
                    messages,
                    model=self._model or None,
                    max_tokens=1024,
                    temperature=0.0,
                ),
                timeout=handler.timeout_sec,
            )
        except _asyncio.TimeoutError:
            return CommandResult(
                None, "", "", f"hook timed out after {handler.timeout_sec}s", 0
            )
        except Exception as exc:  # noqa: BLE001 - hooks never crash a turn
            logger.debug("model-backed hook failed", exc_info=True)
            return CommandResult(None, "", "", f"hook model call failed: {exc}", 0)
        content = (response.content or "").strip()
        if response.error_status_code is not None or response.error_kind:
            return CommandResult(
                None,
                "",
                "",
                f"hook model call failed: {response.error_kind or response.error_status_code}",
                0,
            )
        # Tolerate a fenced JSON reply; the decoder expects bare JSON.
        if content.startswith("```"):
            lines = content.splitlines()
            if len(lines) >= 2 and lines[-1].strip().startswith("```"):
                content = "\n".join(lines[1:-1]).strip()
        return CommandResult(0, content, "", None, 0)

    async def run_notification_hook(
        self,
        message: str,
        *,
        title: str = "",
        notification_type: str = "general",
    ) -> None:
        """Best-effort Notification hook; never blocks the caller."""
        engine = self._hooks_engine
        if engine is None or not engine.has_event("Notification"):
            return
        try:
            await engine.run_notification(
                message, title=title, notification_type=notification_type
            )
        except Exception:  # noqa: BLE001 - notifications are observational
            logger.debug("notification hook failed", exc_info=True)

    async def _run_prompt_hooks(
        self, text: str, hook_contexts: list[str]
    ) -> str | None:
        """Run SessionStart (once) + UserPromptSubmit hooks.

        Appends any injected context to ``hook_contexts`` and returns a block
        message if UserPromptSubmit blocked the turn, else ``None``. A hook
        failure is logged and ignored — hooks never crash a turn.
        """
        engine = self._hooks_engine
        if not self._session_started:
            self._session_started = True
            out = await self._run_start_hook()
            if out is not None:
                hook_contexts.extend(out.additional_contexts)
                if out.block:
                    return out.block_reason or "Session blocked by a start hook."
        if engine.has_event("UserPromptSubmit"):
            try:
                out = await engine.run_user_prompt_submit(text)
            except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
                logger.exception("UserPromptSubmit hook failed")
                return None
            hook_contexts.extend(out.additional_contexts)
            if out.block:
                return out.block_reason or "Prompt blocked by a UserPromptSubmit hook."
        return None
