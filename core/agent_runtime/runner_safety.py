"""Permission, hook, and tool-call screening mixin for AgentRunner."""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from loguru import logger

from core.agent_runtime.hook import ToolEvent
from core.agent_runtime.runner_support import _Refusal
from core.agent_runtime.runner_types import UNSET as _ANOMALY_UNSET
from core.agent_runtime.runtime import (
    encode_structured_tool_result,
    ensure_nonempty_tool_result,
)
from core.agent_runtime.tools.base import ToolResult
from core.agent_runtime.tools.model_notes import with_hook_context
from core.providers.base import ToolCallRequest

if TYPE_CHECKING:
    from core.agent_runtime.runner_spec import AgentRunSpec

_ANOMALY_MODULE: Any | None = None
_ANOMALY_MODULE_UNAVAILABLE = False


def _load_anomaly_module() -> Any | None:
    """Return the ``toolcall_anomaly`` module, or ``None`` if unavailable.

    Cached on first use — including the failure, so a broken harness install
    does not pay an import attempt on every single tool call.
    """

    global _ANOMALY_MODULE, _ANOMALY_MODULE_UNAVAILABLE
    if _ANOMALY_MODULE is not None or _ANOMALY_MODULE_UNAVAILABLE:
        return _ANOMALY_MODULE
    try:
        from core.harness import toolcall_anomaly
    except Exception:  # noqa: BLE001 — screening must never break the loop
        _ANOMALY_MODULE_UNAVAILABLE = True
        logger.warning("tool-call anomaly screen unavailable; screening disabled")
        return None
    _ANOMALY_MODULE = toolcall_anomaly
    return _ANOMALY_MODULE


class RunnerSafetyMixin:
    @staticmethod
    async def _call_tool_hook(hook: Any, *args: Any) -> Any:
        """Invoke a tool hook; a hook failure is logged and ignored, never fatal."""
        try:
            return await hook(*args)
        except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            logger.exception("tool hook failed")
            return None

    @staticmethod
    async def _run_stop_hook(spec: AgentRunSpec, stop_hook_active: bool) -> str | None:
        """Run the Stop hook; return a continuation prompt if it wants to keep
        going (block + reason), else ``None``. A failure is logged, never fatal."""
        if spec.stop_hook is None:
            return None
        try:
            outcome = await spec.stop_hook(stop_hook_active)
        except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            logger.exception("stop hook failed")
            return None
        if isinstance(outcome, str):
            reason = outcome.strip()
            return reason or None
        if outcome is not None and getattr(outcome, "block", False):
            reason = getattr(outcome, "block_reason", None)
            if reason and reason.strip():
                return reason
        return None

    @staticmethod
    def _compose_hook_context(
        result: Any, contexts: list[str], event: ToolEvent
    ) -> Any:
        """Append accumulated hook context to a tool result the model will read.

        A structured value is first the JSON the model reads anyway, and a list
        of content blocks gets the context as one more text block. For text,
        ``event`` records where the result ends, so a display can leave the
        context out without searching the text for it.
        """
        if not contexts:
            return result
        # What the model would read without the context: never "None". An
        # empty ToolResult keeps its wrapper, and with it is_error.
        filled = ensure_nonempty_tool_result(
            event["name"], encode_structured_tool_result(result)
        )
        if isinstance(result, ToolResult) and not isinstance(filled, ToolResult):
            filled = result.with_content(filled)
        result = filled
        if isinstance(result, dict):  # one content block
            result = [result]
        if isinstance(result, list):
            event["hook_context_at"] = len(result)
            context = with_hook_context("", contexts).lstrip()
            return [*result, {"type": "text", "text": context}]
        text = str(result)
        event["hook_context_at"] = len(text)
        content = with_hook_context(text, contexts)
        if isinstance(result, ToolResult):
            return result.with_content(content)
        return content

    @staticmethod
    def _decision_value(decision: Any) -> str:
        return getattr(decision, "value", decision)

    # ------------------------------------------------------------------
    # P1-2 — tool-call anomaly screen (soft defence; see the module note
    # above ``_ANOMALY_UNSET`` for the threat model and the failure boundary)
    # ------------------------------------------------------------------
    def _session_anomaly_profile(self, spec: AgentRunSpec) -> Any | None:
        """Per-session tool-frequency baseline for the screen.

        ``AgentRunner`` instances are reused across runs, so the profile is
        re-created whenever ``spec.session_key`` changes: carrying one session's
        tool frequencies into the next would make "rare tool" fire on whichever
        tool the new session happens to use first. Returns ``None`` when the
        screen is unavailable — the caller then simply does not screen.
        """

        key = spec.session_key
        if (
            self._anomaly_profile_key is not _ANOMALY_UNSET
            and self._anomaly_profile_key == key
        ):
            return self._anomaly_profile
        module = _load_anomaly_module()
        if module is None:
            return None
        try:
            self._anomaly_profile = module.SessionProfile()
        except Exception:  # noqa: BLE001 — screening must never break the loop
            logger.exception("could not create the anomaly session profile")
            return None
        self._anomaly_profile_key = key
        return self._anomaly_profile

    @staticmethod
    def _declared_tool_schema(
        spec: AgentRunSpec, name: str
    ) -> Mapping[str, Any] | None:
        """The tool's live JSON Schema, or ``None`` when it cannot be resolved.

        The screen prefers the real schema over its built-in snapshot (it only
        falls back to that snapshot when ``schema`` is not a Mapping), so a tool
        whose schema changed since the module was written is still judged
        against the truth.
        """

        getter = getattr(spec.tools, "get", None)
        if not callable(getter):
            return None
        try:
            tool = getter(name)
        except Exception:  # noqa: BLE001 — lookup failures are not fatal
            return None
        schema = getattr(tool, "parameters", None)
        return schema if isinstance(schema, Mapping) else None

    def _screen_tool_call(
        self,
        spec: AgentRunSpec,
        tool_call: ToolCallRequest,
    ) -> str | None:
        """Return an ``ask`` reason when the call looks tampered with, else ``None``.

        Never raises: a broken or missing screen means "no screening", not a
        broken tool loop.
        """

        module = _load_anomaly_module()
        if module is None:
            return None
        try:
            result = module.score_tool_call(
                tool_call.name,
                tool_call.arguments,
                session=self._session_anomaly_profile(spec),
                schema=self._declared_tool_schema(spec, tool_call.name),
            )
        except Exception:  # noqa: BLE001 — screening must never break the loop
            logger.exception(
                "tool-call anomaly screen failed for {}; not screening it",
                tool_call.name,
            )
            return None
        if not getattr(result, "flagged", False):
            return None
        reasons = [str(item) for item in (getattr(result, "reasons", None) or ())]
        detail = "; ".join(reasons) or "no reason recorded"
        logger.warning(
            "tool-call anomaly screen flagged {} (score={}): {}",
            tool_call.name,
            getattr(result, "score", None),
            detail,
        )
        return (
            f"flagged by the tool-call anomaly screen (score "
            f"{getattr(result, 'score', None)}): {detail}. "
            "Confirm this call matches what you asked for before approving."
        )

    async def _check_permission(
        self,
        spec: AgentRunSpec,
        tool_call: ToolCallRequest,
        *,
        forced_ask: str | None = None,
    ) -> _Refusal | None:
        """Return why the call may not run, or ``None`` if it is permitted.

        ``allow`` → ``None``. ``deny`` → its reason. ``ask`` → resolved via
        ``approval_callback`` (approved → ``None``, rejected → reason);
        with no approval callback (headless runs) an ``ask`` is denied with
        an explanatory reason, so autonomy never silently escalates.

        A call the permission engine *allows* is still screened for the AC-1
        tampering pattern and downgraded to ``ask`` when the screen fires; a
        call the engine already asks or denies about keeps the engine's reason.
        """
        checker = spec.permission_checker
        if checker is None and forced_ask is None:
            return None
        decision, reason = "ask", forced_ask
        if checker is not None:
            try:
                outcome = checker(tool_call.name, tool_call.arguments)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
                decision, reason = outcome
            except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
                logger.exception(
                    "permission_checker failed for {}; denying by default",
                    tool_call.name,
                )
                return _Refusal("permission check errored (fail-closed)", errored=True)

        value = self._decision_value(decision)
        if forced_ask is not None:
            # A PreToolUse hook asked for confirmation. It may add friction but
            # cannot remove the ordinary gate: forced ask wins over allow.
            value, reason = "ask", forced_ask
        if value == "allow":
            # P1-2 — the one place the anomaly screen may speak. It runs *after*
            # the permission engine and only when the engine already said
            # ``allow``, so it can add friction but never remove it. A flagged
            # call is downgraded to ``ask`` carrying the screen's reason and is
            # then resolved by the ordinary approval path below — never denied
            # on a heuristic alone.
            flagged = self._screen_tool_call(spec, tool_call)
            if flagged is None:
                return None
            value, reason = "ask", flagged
        if value == "deny":
            return _Refusal(reason or "denied by policy")

        # ask — a PermissionRequest hook may resolve it before the human is
        # prompted: a hook "deny" blocks, "allow" permits, no verdict falls
        # through to the approver below.
        if spec.permission_request_hook is not None:
            verdict = await self._call_tool_hook(
                spec.permission_request_hook, tool_call.name, tool_call.arguments
            )
            if verdict is not None:
                if getattr(verdict, "decision", None) == "deny":
                    return _Refusal(
                        getattr(verdict, "message", None) or reason or "denied by hook"
                    )
                if getattr(verdict, "decision", None) == "allow":
                    return None

        approver = spec.approval_callback
        if approver is None:
            return _Refusal(
                (reason or "requires confirmation")
                + " — no approver attached (non-interactive run), so this "
                "action is blocked. Choose a path/command inside the allowed "
                "workspace, or ask the user to approve it."
            )
        try:
            approved = approver(tool_call.name, tool_call.arguments, reason)
            if inspect.isawaitable(approved):
                approved = await approved
        except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            logger.exception("approval_callback failed for {}", tool_call.name)
            return _Refusal("approval request errored (fail-closed)", errored=True)
        if approved:
            return None
        return _Refusal(f"user rejected: {reason or 'action not approved'}")
