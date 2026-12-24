"""Tool batch execution mixin for AgentRunner."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from core.agent_runtime.hook import ToolEvent
from core.agent_runtime.runner_support import (
    _ApprovalGateToken,
    _BatchApprovalGate,
)
from core.agent_runtime.streaming_tools import EarlyToolPrefetch
from core.agent_runtime.tools.base import ToolResult
from core.agent_runtime.tools.model_notes import ERROR_HINT
from core.agent_runtime.tools.registry import ToolRegistry
from core.agent_runtime.tools.semantic_hint import build_miss_message
from core.providers.base import ToolCallRequest
from core.agent_runtime.runtime import repeated_external_lookup_error
from core.secret_placeholders import is_enabled as secret_placeholders_enabled

if TYPE_CHECKING:
    from core.agent_runtime.runner_spec import AgentRunSpec


class RunnerToolsMixin:
    async def _execute_tools(
        self,
        spec: AgentRunSpec,
        tool_calls: list[ToolCallRequest],
        external_lookup_counts: dict[str, int],
        *,
        prestarted: dict[int, asyncio.Task[Any]] | None = None,
    ) -> tuple[list[Any], list[ToolEvent], BaseException | None]:
        batches = self._partition_tool_batches(spec, tool_calls)
        tool_results: list[tuple[Any, ToolEvent, BaseException | None]] = []
        # Prefetch tasks are keyed by response index; batches are slices of
        # the same list, so carry the index alongside each call.
        by_key: dict[str, asyncio.Task[Any]] = {}
        for index, task in (prestarted or {}).items():
            if 0 <= index < len(tool_calls):
                call = tool_calls[index]
                by_key[EarlyToolPrefetch.key(call.name, call.arguments)] = task

        async def run_one(
            tool_call: ToolCallRequest,
            gate: _ApprovalGateToken | None = None,
        ):
            try:
                task = by_key.pop(
                    EarlyToolPrefetch.key(tool_call.name, tool_call.arguments), None
                )
                if task is not None:
                    return await task
                return await self._run_tool(
                    spec,
                    tool_call,
                    external_lookup_counts,
                    approval_gate=gate,
                )
            finally:
                if gate is not None:
                    await gate.close()

        for batch in batches:
            if spec.concurrent_tools and len(batch) > 1:
                tool_results.extend(
                    await self._run_tool_batch(
                        spec, batch, external_lookup_counts, run_one
                    )
                )
            else:
                for tool_call in batch:
                    tool_results.append(await run_one(tool_call))

        results: list[Any] = []
        events: list[ToolEvent] = []
        fatal_error: BaseException | None = None
        for result, event, error in tool_results:
            results.append(result)
            events.append(event)
            if error is not None and fatal_error is None:
                fatal_error = error
        return results, events, fatal_error

    @staticmethod
    def _batch_abort_detail(
        tool: Any,
        result: tuple[Any, ToolEvent, BaseException | None],
    ) -> str | None:
        """Why this result should cancel the rest of its batch, if it should.

        Only tools that declare ``cancels_siblings_on_error`` may stop a
        batch. Permission denials and "not available" results are decisions,
        not failures: the sibling calls were never given a chance to run, so
        cancelling them would turn one policy decision into many.
        """
        if not getattr(tool, "cancels_siblings_on_error", False):
            return None
        event = result[1] if len(result) > 1 and isinstance(result[1], dict) else {}
        if event.get("status") not in {"error", "timeout"}:
            return None
        detail = str(event.get("detail") or "failed").strip() or "failed"
        return detail[:120]

    @staticmethod
    def _sibling_cancel_result(
        tool_call: ToolCallRequest,
        failed_name: str,
        reason: str,
    ) -> tuple[Any, ToolEvent, BaseException | None]:
        message = (
            f"Error: cancelled because parallel shell call {failed_name!r} "
            f"failed ({reason}). The call did not run."
        )
        return (
            message + ERROR_HINT,
            {
                "name": tool_call.name,
                "status": "cancelled",
                "detail": f"sibling {failed_name} failed",
            },
            None,
        )

    async def _run_tool_batch(
        self,
        spec: AgentRunSpec,
        batch: list[ToolCallRequest],
        external_lookup_counts: dict[str, int],
        run_one: Callable[[ToolCallRequest, _ApprovalGateToken | None], Awaitable[Any]],
    ) -> list[tuple[Any, ToolEvent, BaseException | None]]:
        """Run one concurrency-safe batch, cancelling siblings on shell failure.

        ``asyncio.gather`` has no notion of a batch-level abort: every call
        runs to completion even after the one that made the rest pointless
        failed. Here the tasks are observed as they finish, and the first
        tool that declares ``cancels_siblings_on_error`` and fails cancels
        the pending ones. A cancelled call still gets a synthetic
        ``tool_result`` so the assistant→tool pairing the provider requires
        is never broken.
        """
        gate = _BatchApprovalGate(len(batch))
        tasks: dict[asyncio.Task[Any], int] = {
            asyncio.create_task(run_one(tool_call, gate.token())): index
            for index, tool_call in enumerate(batch)
        }
        results: list[tuple[Any, ToolEvent, BaseException | None] | None] = [
            None
        ] * len(batch)
        pending: set[asyncio.Task[Any]] = set(tasks)
        aborted_by: tuple[str, str] | None = None

        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                index = tasks[task]
                try:
                    result = task.result()
                except asyncio.CancelledError:
                    # A tool may cancel itself, or the batch may be cancelled
                    # below. Either way the model still needs a result for
                    # this call; a later sibling abort replaces this generic
                    # text with one that names the failing shell call.
                    result = (
                        "Error: tool call was cancelled." + ERROR_HINT,
                        {
                            "name": batch[index].name,
                            "status": "cancelled",
                            "detail": "cancelled",
                        },
                        None,
                    )
                except BaseException as exc:  # noqa: BLE001 - _run_tool is errors-as-data; this is a last resort
                    result = (
                        f"Error: {type(exc).__name__}: {exc}" + ERROR_HINT,
                        {
                            "name": batch[index].name,
                            "status": "error",
                            "detail": str(exc)[:120],
                        },
                        None,
                    )
                results[index] = result
                if aborted_by is None:
                    detail = self._batch_abort_detail(
                        spec.tools.get(batch[index].name), result
                    )
                    if detail is not None:
                        aborted_by = (batch[index].name, detail)
            if aborted_by is not None:
                break

        if aborted_by is not None:
            failed_name, reason = aborted_by
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in pending:
                index = tasks[task]
                if results[index] is None:
                    results[index] = self._sibling_cancel_result(
                        batch[index], failed_name, reason
                    )

        return [
            result
            if result is not None
            else (
                "Error: tool call was cancelled." + ERROR_HINT,
                {
                    "name": batch[index].name,
                    "status": "cancelled",
                    "detail": "cancelled",
                },
                None,
            )
            for index, result in enumerate(results)
        ]

    async def _run_tool(
        self,
        spec: AgentRunSpec,
        tool_call: ToolCallRequest,
        external_lookup_counts: dict[str, int],
        *,
        approval_gate: _ApprovalGateToken | None = None,
    ) -> tuple[Any, ToolEvent, BaseException | None]:
        allowed = spec.allowed_tool_names()
        if allowed is not None and tool_call.name not in allowed:
            visible = [
                ToolRegistry._schema_name(schema) for schema in spec.tool_definitions()
            ]
            available = ", ".join(visible) or "none"
            registered = set(spec.tools.tool_names)
            if tool_call.name not in registered:
                # A misspelled name is not a policy decision. Answer it as the
                # registry does, but offer only the tools this turn may call.
                message = (
                    f"Error: {build_miss_message(tool_call.name, visible)} "
                    f"Available: {available}"
                )
                return (
                    message + ERROR_HINT,
                    {
                        "name": tool_call.name,
                        "status": "error",
                        "detail": message.split(": ", 1)[-1][:120],
                    },
                    RuntimeError(message) if spec.fail_on_tool_error else None,
                )
            # Registered but not disclosed: the model is naming a deferred
            # tool whose schema it has not loaded. Running it would work at
            # the registry level, but the model has never seen its parameter
            # contract, so the call is almost certainly shape-guessed. Ask
            # for a schema load first, exactly as Claude Code does.
            if (
                spec.defer_tool_schemas
                and getattr(spec.tools.get(tool_call.name), "deferred", False)
                and tool_call.name not in spec.tools.discovered_deferred_names()
            ):
                message = (
                    f"Error: tool {tool_call.name!r} is deferred and its schema "
                    "has not been loaded. Call `tool_search` with "
                    f'"select:{tool_call.name}" first, then retry.'
                )
                return (
                    message + ERROR_HINT,
                    {
                        "name": tool_call.name,
                        "status": "denied",
                        "detail": "deferred tool schema not loaded",
                    },
                    None,
                )
            # A Skill, the Goal runtime and a preset or sub-agent definition
            # can each narrow the tools; the composed filter does not say which
            # one dropped this, so the message names them without guessing.
            message = (
                f"Error: tool {tool_call.name!r} is not available in this turn; "
                "an active Skill, Goal or agent definition limits its tools. "
                f"Available: {available}"
            )
            return (
                message + ERROR_HINT,
                {
                    "name": tool_call.name,
                    "status": "denied",
                    "detail": "not available in this turn",
                },
                None,
            )
        lookup_error = repeated_external_lookup_error(
            tool_call.name,
            tool_call.arguments,
            external_lookup_counts,
        )
        if lookup_error:
            event = {
                "name": tool_call.name,
                "status": "error",
                "detail": "repeated external lookup blocked",
            }
            if spec.fail_on_tool_error:
                return lookup_error + ERROR_HINT, event, RuntimeError(lookup_error)
            return lookup_error + ERROR_HINT, event, None

        # PreToolUse hook (C3). Fires before the permission gate — it may block
        # the call (errors-as-data, tool never runs), rewrite its arguments, or
        # attach context the model reads with the result.
        pre_contexts: list[str] = []
        forced_ask: str | None = None
        if spec.pre_tool_hook is not None:
            pre = await self._call_tool_hook(
                spec.pre_tool_hook, tool_call.name, tool_call.arguments
            )
            if pre is not None:
                if getattr(pre, "block", False):
                    reason = getattr(pre, "block_reason", None) or "blocked by hook"
                    event = {
                        "name": tool_call.name,
                        "status": "denied",
                        "detail": reason.replace("\n", " ").strip()[:120],
                    }
                    return (
                        f"Error: blocked by PreToolUse hook: {reason}" + ERROR_HINT,
                        event,
                        None,
                    )
                updated = getattr(pre, "updated_input", None)
                if isinstance(updated, dict):
                    tool_call.arguments = updated
                pre_contexts = list(getattr(pre, "additional_contexts", None) or [])
                if getattr(pre, "ask", False):
                    forced_ask = (
                        getattr(pre, "ask_reason", None)
                        or "requires approval by PreToolUse hook"
                    )

        # Permission gate (P1 security base). Denials and unresolved asks
        # become errors-as-data results the model can read and react to,
        # never exceptions — a blocked tool must not abort the run.
        refusal = await self._check_permission(spec, tool_call, forced_ask=forced_ask)
        if refusal is not None:
            if approval_gate is not None:
                # Record the denial first so the sibling that is still waiting
                # is released into a cancelled result instead of executing.
                await approval_gate.resolve(False)
            event = {
                "name": tool_call.name,
                # A check that broke is a fault to see, not a decision.
                "status": "error" if refusal.errored else "denied",
                "detail": refusal.reason.replace("\n", " ").strip()[:120],
            }
            result = self._compose_hook_context(
                f"Error: permission denied: {refusal.reason}" + ERROR_HINT,
                pre_contexts,
                event,
            )
            return result, event, None

        if approval_gate is not None and not await approval_gate.resolve(True):
            event = {
                "name": tool_call.name,
                "status": "cancelled",
                "detail": "a sibling call in this batch was denied",
            }
            return (
                "Error: cancelled because another tool call in this batch was "
                "denied or failed its permission check. This call did not run."
                + ERROR_HINT,
                event,
                None,
            )

        prepare_call = getattr(spec.tools, "prepare_call", None)
        tool, params, prep_error = None, tool_call.arguments, None
        if callable(prepare_call):
            try:
                prepared = prepare_call(tool_call.name, tool_call.arguments)
                if isinstance(prepared, tuple) and len(prepared) == 3:
                    tool, params, prep_error = prepared
            except Exception:  # noqa: S110, BLE001 - best-effort cleanup; nothing actionable to log
                pass
        if prep_error:
            event = {
                "name": tool_call.name,
                "status": "error",
                "detail": prep_error.split(": ", 1)[-1][:120],
            }
            # Tool never ran (bad args) — surface pre-hook context, no PostToolUse.
            return (
                self._compose_hook_context(
                    prep_error + ERROR_HINT, pre_contexts, event
                ),
                event,
                RuntimeError(prep_error) if spec.fail_on_tool_error else None,
            )
        if secret_placeholders_enabled() and len(self._ph):
            # The model only ever saw markers; the tool receives the real
            # values, exactly as it would have without this layer.
            params = self._ph.restore_arguments(params)
        # Per-tool deadline (declared on Tool.timeout_s, enforced here so
        # every tool gets one implementation). ``asyncio.timeout`` gives the
        # attribution this needs for free: only OUR expired deadline becomes
        # ``TimeoutError`` with ``expired()`` true — an outer cancellation
        # passes through as ``CancelledError`` (re-raised below, unchanged),
        # and a ``TimeoutError`` the tool raised itself fails ``expired()``
        # and falls to the ordinary error path. Both mis-attributions would
        # otherwise blame this deadline for a stop it did not cause.
        declared = tool
        if declared is None:
            # ``spec.tools`` is a duck-typed seam (see ``prepare_call`` above):
            # a minimal registry without ``get`` simply declares no budgets.
            getter = getattr(spec.tools, "get", None)
            declared = getter(tool_call.name) if callable(getter) else None
        from core.extension_api.runtime_bridge import report_error, trace_span

        timeout_s = getattr(declared, "timeout_s", None)
        with trace_span("tool.call", tool=tool_call.name) as _trace_span:
            try:
                if timeout_s is not None:
                    deadline = asyncio.timeout(timeout_s)
                    try:
                        async with deadline:
                            if tool is not None:
                                result = await tool.execute(**params)
                            else:
                                result = await spec.tools.execute(
                                    tool_call.name, params
                                )
                    except TimeoutError:
                        if not deadline.expired():
                            raise
                        if _trace_span is not None:
                            _trace_span.finish("error")
                            _trace_span.set_attribute("error_code", "TOOL_TIMEOUT")
                        message = (
                            f"Error: tool call timed out after {timeout_s:g}s. "
                            "The call was cancelled; nothing further ran."
                        )
                        event = {
                            "name": tool_call.name,
                            "status": "timeout",
                            "detail": f"exceeded declared budget of {timeout_s:g}s",
                        }
                        return await self._finish_tool(
                            spec,
                            tool_call,
                            ToolResult(
                                message + ERROR_HINT,
                                is_error=True,
                                metadata={
                                    "error_code": "TOOL_TIMEOUT",
                                    "timeout_s": timeout_s,
                                },
                            ),
                            event,
                            None,
                            pre_contexts,
                        )
                elif tool is not None:
                    result = await tool.execute(**params)
                else:
                    result = await spec.tools.execute(tool_call.name, params)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
                if _trace_span is not None:
                    _trace_span.finish("error")
                    _trace_span.set_attribute("error_type", type(exc).__name__)
                report_error(
                    exc,
                    tags={"component": "runner", "tool": tool_call.name},
                )
                event = {
                    "name": tool_call.name,
                    "status": "error",
                    "detail": str(exc),
                }
                message = f"Error: {type(exc).__name__}: {exc}"
                return await self._finish_tool(
                    spec,
                    tool_call,
                    message,
                    event,
                    exc if spec.fail_on_tool_error else None,
                    pre_contexts,
                )

            if isinstance(result, str) and result.startswith("Error"):
                if _trace_span is not None:
                    _trace_span.finish("error")
                event = {
                    "name": tool_call.name,
                    "status": "error",
                    "detail": result.replace("\n", " ").strip()[:120],
                }
                return await self._finish_tool(
                    spec,
                    tool_call,
                    result + ERROR_HINT,
                    event,
                    RuntimeError(result) if spec.fail_on_tool_error else None,
                    pre_contexts,
                )

            if isinstance(result, ToolResult) and result.is_error:
                if _trace_span is not None:
                    _trace_span.finish("error")
                detail = str(result).replace("\n", " ").strip()[:120]
                event = {
                    "name": tool_call.name,
                    "status": "error",
                    "detail": detail,
                }
                return await self._finish_tool(
                    spec,
                    tool_call,
                    result,
                    event,
                    RuntimeError(str(result)) if spec.fail_on_tool_error else None,
                    pre_contexts,
                )

            detail = "" if result is None else str(result)
            detail = detail.replace("\n", " ").strip()
            if not detail:
                detail = "(empty)"
            elif len(detail) > 120:
                detail = detail[:120] + "..."
            event = {"name": tool_call.name, "status": "ok", "detail": detail}
            return await self._finish_tool(
                spec, tool_call, result, event, None, pre_contexts
            )

    async def _finish_tool(
        self,
        spec: AgentRunSpec,
        tool_call: ToolCallRequest,
        result: Any,
        event: ToolEvent,
        error: BaseException | None,
        pre_contexts: list[str],
    ) -> tuple[Any, ToolEvent, BaseException | None]:
        """Apply PostToolUse (the tool ran) and fold hook context into the result."""
        contexts = list(pre_contexts)
        if spec.post_tool_hook is not None:
            post = await self._call_tool_hook(
                spec.post_tool_hook, tool_call.name, tool_call.arguments, result
            )
            if post is not None:
                contexts.extend(getattr(post, "additional_contexts", None) or [])
                if getattr(post, "block", False):
                    reason = getattr(post, "block_reason", None)
                    if reason:
                        contexts.append(f"PostToolUse hook feedback: {reason}")
        return self._compose_hook_context(result, contexts, event), event, error
