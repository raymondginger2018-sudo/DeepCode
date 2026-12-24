"""Bridges between the extension API and the existing agent runtime.

These adapters let the Burp-style patterns plug into code that already
exists instead of creating a parallel runtime:

* :class:`ManagedToolRegistry` wraps ``ToolRegistry`` and returns a revocable
  ``Registration`` for every ``register`` call;
* :func:`build_pre_tool_hook` / :func:`build_post_tool_hook` turn an
  ``InterceptPipeline`` into the ``pre_tool_hook`` / ``post_tool_hook``
  callables the agent runner already invokes around every tool call.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from core.extension_api.intercept import (
    Disposition,
    InterceptedRequest,
    InterceptedResponse,
    InterceptPipeline,
    format_annotations,
)
from core.extension_api.registration import Registration

PreToolHookFunc = Any
PostToolHookFunc = Any


@dataclass(slots=True)
class ToolPreHookOutcome:
    """Attribute-compatible with ``PreToolUseOutcome`` used by the runner."""

    block: bool = False
    block_reason: str | None = None
    additional_contexts: list[str] = field(default_factory=list)
    updated_input: dict[str, Any] | None = None
    ask: bool = False
    ask_reason: str | None = None


@dataclass(slots=True)
class ToolPostHookOutcome:
    """Attribute-compatible with ``PostToolUseOutcome`` used by the runner."""

    block: bool = False
    block_reason: str | None = None
    additional_contexts: list[str] = field(default_factory=list)


class ManagedToolRegistry:
    """Registration-handle adapter around ``core.agent_runtime.tools.registry``."""

    def __init__(self, registry: Any) -> None:
        if not callable(getattr(registry, "register", None)) or not callable(
            getattr(registry, "unregister", None)
        ):
            raise TypeError("registry must expose register() and unregister()")
        self._registry = registry

    @property
    def raw(self) -> Any:
        return self._registry

    def register(self, tool: Any, *, owner: str = "") -> Registration:
        name = getattr(tool, "name", "")
        if not isinstance(name, str) or not name:
            raise ValueError("tool must have a non-empty string name")
        existing = self._registry.get(name) if hasattr(self._registry, "get") else None
        if existing is not None:
            raise ValueError(f"tool already registered: {name}")
        self._registry.register(tool)

        def _revoke() -> None:
            current = (
                self._registry.get(name) if hasattr(self._registry, "get") else None
            )
            if current is tool:
                self._registry.unregister(name)

        label = f"tool:{name}" + (f"@{owner}" if owner else "")
        return Registration(_revoke=_revoke, name=label)

    def unregister(self, name: str) -> None:
        self._registry.unregister(name)


def build_pre_tool_hook(pipeline: InterceptPipeline) -> PreToolHookFunc:
    """Return an async ``(tool_name, arguments) -> ToolPreHookOutcome`` hook."""

    async def pre_tool_hook(
        tool_name: str, arguments: dict[str, Any] | None
    ) -> ToolPreHookOutcome:
        args = dict(arguments or {})
        request = InterceptedRequest(
            tool_call_id=f"hook-{uuid.uuid4().hex[:12]}",
            tool_name=tool_name,
            arguments=args,
        )
        result = pipeline.evaluate_request(request)
        contexts = format_annotations(result.annotations)
        if result.disposition is Disposition.DROP:
            return ToolPreHookOutcome(
                block=True,
                block_reason=result.reason or "dropped by intercept pipeline",
                additional_contexts=contexts,
            )
        updated: dict[str, Any] | None = None
        if result.request is not None and dict(result.request.arguments) != args:
            updated = dict(result.request.arguments)
        ask = result.disposition is Disposition.ASK
        return ToolPreHookOutcome(
            block=False,
            additional_contexts=contexts,
            updated_input=updated,
            ask=ask,
            ask_reason=(
                result.reason or "requires approval by intercept pipeline"
                if ask
                else None
            ),
        )

    return pre_tool_hook


def build_post_tool_hook(pipeline: InterceptPipeline) -> PostToolHookFunc:
    """Return an async ``(tool_name, arguments, result)`` hook.

    The runner's post hook can attach context or flag a result, but cannot
    rewrite it; callers that need redaction use ``pipeline.evaluate_response``
    directly on :class:`InterceptedResponse`.
    """

    async def post_tool_hook(
        tool_name: str, arguments: dict[str, Any] | None, result: Any
    ) -> ToolPostHookOutcome:
        del arguments
        response = InterceptedResponse(tool_name=tool_name, content=str(result))
        outcome = pipeline.evaluate_response(response)
        contexts = format_annotations(outcome.annotations)
        if outcome.disposition is Disposition.DROP:
            return ToolPostHookOutcome(
                block=True,
                block_reason=outcome.reason or "response dropped by intercept pipeline",
                additional_contexts=contexts,
            )
        return ToolPostHookOutcome(
            block=False,
            block_reason=None,
            additional_contexts=contexts,
        )

    return post_tool_hook


def compose_pre_tool_hooks(*hooks: Any) -> PreToolHookFunc | None:
    """Chain pre-tool hooks in order: external policy first, then extensions.

    The first hook that blocks wins; an updated input from an earlier hook is
    what later hooks (and the permission gate) see; contexts accumulate and
    the first ask reason is kept. A failing hook is logged and skipped, never
    fatal (matching the runner's own hook boundary).
    """
    live = [hook for hook in hooks if hook is not None]
    if not live:
        return None
    if len(live) == 1:
        return live[0]

    async def combined(tool_name: str, arguments: dict[str, Any] | None) -> ToolPreHookOutcome:
        current = dict(arguments or {})
        contexts: list[str] = []
        ask = False
        ask_reason: str | None = None
        for hook in live:
            try:
                outcome = await hook(tool_name, current)
            except Exception:  # noqa: BLE001 - one hook must not break the chain
                from loguru import logger

                logger.exception("pre-tool hook failed for {}", tool_name)
                continue
            if outcome is None:
                continue
            contexts.extend(getattr(outcome, "additional_contexts", None) or [])
            updated = getattr(outcome, "updated_input", None)
            if isinstance(updated, dict):
                current = dict(updated)
            if getattr(outcome, "block", False):
                return ToolPreHookOutcome(
                    block=True,
                    block_reason=getattr(outcome, "block_reason", None)
                    or "blocked by hook",
                    additional_contexts=contexts,
                )
            if getattr(outcome, "ask", False) and not ask:
                ask = True
                ask_reason = getattr(outcome, "ask_reason", None) or (
                    "requires approval by PreToolUse hook"
                )
        return ToolPreHookOutcome(
            block=False,
            additional_contexts=contexts,
            updated_input=current if current != dict(arguments or {}) else None,
            ask=ask,
            ask_reason=ask_reason,
        )

    return combined


def compose_post_tool_hooks(*hooks: Any) -> PostToolHookFunc | None:
    """Chain post-tool hooks in order; contexts accumulate, first block wins."""
    live = [hook for hook in hooks if hook is not None]
    if not live:
        return None
    if len(live) == 1:
        return live[0]

    async def combined(
        tool_name: str, arguments: dict[str, Any] | None, result: Any
    ) -> ToolPostHookOutcome:
        contexts: list[str] = []
        block_reason: str | None = None
        for hook in live:
            try:
                outcome = await hook(tool_name, arguments, result)
            except Exception:  # noqa: BLE001 - one hook must not break the chain
                from loguru import logger

                logger.exception("post-tool hook failed for {}", tool_name)
                continue
            if outcome is None:
                continue
            contexts.extend(getattr(outcome, "additional_contexts", None) or [])
            if getattr(outcome, "block", False) and block_reason is None:
                block_reason = getattr(outcome, "block_reason", None) or (
                    "flagged by PostToolUse hook"
                )
        return ToolPostHookOutcome(
            block=block_reason is not None,
            block_reason=block_reason,
            additional_contexts=contexts,
        )

    return combined


__all__ = [
    "ManagedToolRegistry",
    "ToolPostHookOutcome",
    "ToolPreHookOutcome",
    "build_post_tool_hook",
    "build_pre_tool_hook",
    "compose_post_tool_hooks",
    "compose_pre_tool_hooks",
]
