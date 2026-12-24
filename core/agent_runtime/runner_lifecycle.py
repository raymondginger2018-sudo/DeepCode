"""AgentRunner lifecycle and injection-drain mixin."""

from __future__ import annotations

from __future__ import annotations

import inspect
from typing import Any

from loguru import logger

from core.agent_runtime.compaction import (
    SUMMARIZATION_PROMPT as _SUMMARIZATION_PROMPT,  # noqa: F401 - re-exported for callers
)
from core.agent_runtime.helpers import (
    CONTEXT_NOTE_KEY,
)
from core.agent_runtime.injections import (
    GoalObjectiveUpdated,
    SubagentMessage,
    UserSteer,
    runtime_input_to_provider_message,
)
from core.agent_runtime.runner_spec import (
    AgentRunSpec,
)
from core.agent_runtime.runner_support import (
    _BatchApprovalGate,  # noqa: F401 - re-exported for callers
    _Refusal,  # noqa: F401 - re-exported for callers
)
from core.agent_runtime.runner_types import (
    _PRECOMPACT_CHECKPOINT_PREFIX,  # noqa: F401 - re-exported for callers
    _PRECOMPACT_CONTEXT_LIMIT,  # noqa: F401 - re-exported for callers
    _PRECOMPACT_TOTAL_LIMIT,  # noqa: F401 - re-exported for callers
    AgentRunResult,
    _build_precompact_checkpoint,  # noqa: F401 - re-exported for callers
)


class RunnerLifecycleMixin:
    @staticmethod
    def _merge_message_content(left: Any, right: Any) -> str | list[dict[str, Any]]:
        if isinstance(left, str) and isinstance(right, str):
            return f"{left}\n\n{right}" if left else right

        def _to_blocks(value: Any) -> list[dict[str, Any]]:
            if isinstance(value, list):
                return [
                    item
                    if isinstance(item, dict)
                    else {"type": "text", "text": str(item)}
                    for item in value
                ]
            if value is None:
                return []
            return [{"type": "text", "text": str(value)}]

        return _to_blocks(left) + _to_blocks(right)

    async def _try_drain_injections(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        assistant_message: dict[str, Any] | None,
        *,
        phase: str = "after error",
        iteration: int | None = None,
        close_if_empty: bool = False,
    ) -> bool:
        injections = await self._drain_injections(
            spec,
            close_if_empty=close_if_empty,
        )
        if not injections:
            return False
        if assistant_message is not None:
            messages.append(assistant_message)
            if iteration is not None:
                await self._emit_checkpoint(
                    spec,
                    {
                        "phase": "final_response",
                        "iteration": iteration,
                        "model": spec.model,
                        "assistant_message": assistant_message,
                        "completed_tool_results": [],
                        "pending_tool_calls": [],
                    },
                )
        for item, message in injections:
            if isinstance(item, UserSteer):
                # Written where the model reads it, with its receipt.
                self._enter_noted(
                    spec, messages, message, "steer", message_id=item.message_id
                )
            else:
                self._enter_noted(
                    spec,
                    messages,
                    message,
                    self._injection_note_source(item),
                )
        logger.info(
            "Injected {} follow-up message(s) {}",
            len(injections),
            phase,
        )
        return True

    @staticmethod
    def _report_history(spec: AgentRunSpec, messages: list[dict[str, Any]]) -> None:
        """Hand the model history as it now stands to the host's sink."""
        if spec.history_sink is None:
            return
        try:
            spec.history_sink(messages)
        except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            # Persistence trouble must not abort the run it documents.
            logger.exception("history_sink failed")

    @classmethod
    def _enter_noted(
        cls,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        message: dict[str, Any],
        source: str,
        **note: Any,
    ) -> None:
        """Add a runner-written user message to the history, noted.

        Model-visible means logged, in the order the model sees it: the
        history so far is reported first, so a note is never recorded ahead
        of the messages it follows.
        """
        cls._report_history(spec, messages)
        if spec.context_note_sink is not None:
            try:
                spec.context_note_sink(str(message.get("content", "")), source, **note)
            except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
                # Persistence trouble must not abort the run it documents.
                logger.exception("context_note_sink failed (source={})", source)
        if source != "steer":
            # A Steer is the user's own words; everything else here the runner
            # wrote, and the history says so (see ``CONTEXT_NOTE_KEY``).
            message = {**message, CONTEXT_NOTE_KEY: source}
        messages.append(message)

    async def _drain_injections(
        self,
        spec: AgentRunSpec,
        *,
        close_if_empty: bool = False,
    ) -> list[tuple[Any, dict[str, Any]]]:
        if spec.injection_callback is None:
            return []
        signature = inspect.signature(spec.injection_callback)
        parameters = signature.parameters.values()
        accepts_kwargs = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters
        )
        kwargs: dict[str, Any] = {}
        if accepts_kwargs or "limit" in signature.parameters:
            kwargs["limit"] = None
        if accepts_kwargs or "close_if_empty" in signature.parameters:
            kwargs["close_if_empty"] = close_if_empty
        items = await spec.injection_callback(**kwargs)
        if not items:
            return []
        injected: list[tuple[Any, dict[str, Any]]] = []
        for item in items:
            message = runtime_input_to_provider_message(item)
            if message.get("role") == "user" and "content" in message:
                injected.append((item, message))
                continue
            text = str(message.get("content", ""))
            if text.strip():
                injected.append((item, {"role": "user", "content": text}))
        return injected

    @staticmethod
    def _injection_note_source(item: Any) -> str:
        if isinstance(item, SubagentMessage):
            return "subagent"
        if isinstance(item, GoalObjectiveUpdated):
            return "goal_update"
        return "injection"

    async def run(self, spec: AgentRunSpec) -> AgentRunResult:
        messages = list(spec.initial_messages)
        guard = self._start_shadow_guard(spec)
        try:
            return await self._run(spec, messages)
        finally:
            # However the run ends — finished, failed or cancelled — the
            # history it built is reported, so a host keeps the partial work.
            # ``messages`` is only ever changed in place for this to hold.
            #
            # A cancelled run can stop between an assistant tool_call and its
            # result. The request view repairs that on the way to the provider,
            # but the *persisted* history would keep the orphan: a resumed
            # Session would replay a transcript the provider cannot accept,
            # and the missing result would surface as a parse error instead of
            # the interruption that actually happened. Backfill before
            # reporting so storage and the next request agree.
            try:
                messages[:] = self._backfill_missing_tool_results(messages)
            except Exception:  # noqa: BLE001 - reporting must not mask the run's own outcome
                logger.exception("tool-result backfill at run close failed")
            self._report_history(spec, messages)
            self._finish_shadow_guard(guard)

    def _start_shadow_guard(self, spec: AgentRunSpec) -> Any | None:
        """Snapshot the workspace when a sandboxed run may leave Python shadows."""
        workspace = getattr(spec, "workspace", None)
        if not workspace:
            return None
        try:
            from core.harness.sandbox_shadow import (
                PythonShadowGuard,
                shadow_sweep_enabled,
            )

            if not shadow_sweep_enabled():
                return None
            return PythonShadowGuard(workspace).start()
        except Exception:  # noqa: BLE001 - sweep must never break the run
            logger.exception("could not start Python shadow guard")
            return None

    def _finish_shadow_guard(self, guard: Any | None) -> None:
        if guard is None:
            return
        try:
            report = guard.finish()
        except Exception:  # noqa: BLE001 - sweep must never break the run
            logger.exception("Python shadow sweep failed")
            return
        if report is not None:
            self.last_shadow_report = report
