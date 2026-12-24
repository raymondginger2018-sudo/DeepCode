"""Provider request, streaming, and usage accounting mixin for AgentRunner."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from loguru import logger

from core.agent_runtime.helpers import strip_stale_reasoning_content
from core.agent_runtime.hook import AgentHook, AgentHookContext
from core.agent_runtime.prefix_churn import CacheRateCard, PrefixChurnTracker
from core.agent_runtime.runtime import (
    build_finalization_retry_message,
    is_blank_text,
)
from core.providers.base import LLMResponse
from core.reasoning import ReasoningChannel
from core.providers.timeouts import (
    resolve_request_timeout_s,
    resolve_stream_max_runtime_s,
)

if TYPE_CHECKING:
    from core.agent_runtime.runner_spec import AgentRunSpec

# Codex's rule: a spent budget still gets one answer to wrap up, so the user
# learns where the work stands. No tools: nothing new is started.
_TOKEN_BUDGET_MESSAGE = (
    "I stopped because the Goal's budget (tokens or time) is used up. Raise "
    "it to let the work continue."
)
_TOKEN_BUDGET_WRAP_UP = (
    "The Goal's budget (tokens or time) is used up, so this Turn ends now and no tools "
    "are available. Do not start new work. In a few sentences, tell the user "
    "what you finished, what you verified and how, and what is left to do. "
    "Report only what the tool results in this conversation show: for each "
    "check, the command you ran and what it showed. Say plainly what you did "
    "not run or did not see; never state a result you did not observe."
)


class RunnerRequestsMixin:
    def _build_request_kwargs(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        model: str | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "messages": messages,
            "tools": tools,
            "model": model or spec.model,
            "retry_mode": spec.provider_retry_mode,
            "on_retry_wait": spec.retry_wait_callback,
        }
        if spec.temperature is not None:
            kwargs["temperature"] = spec.temperature
        if spec.max_tokens is not None:
            kwargs["max_tokens"] = spec.max_tokens
        if spec.reasoning_effort is not None:
            kwargs["reasoning_effort"] = spec.reasoning_effort
        return kwargs

    def _request_view(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        iteration: int | None = None,
        media: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Compose the exact provider-visible message list from history.

        One composition shared by the routed model request and the compaction
        summarizer: the summarizer replays this view and appends only its
        instruction, so the auxiliary call is a genuine prefix of the routed
        request and the provider's prefix/KV cache is reused rather than
        invalidated (the dsh rule). Any governance failure degrades to a
        minimal repair instead of aborting the run.
        """
        try:
            view = strip_stale_reasoning_content(messages)
            view = self._drop_nameless_tool_calls(view)
            view = self._drop_orphan_tool_results(view)
            view = self._backfill_missing_tool_results(view)
            view = self._apply_tool_result_budget(spec, view)
            view = self._with_transient_context(
                view,
                spec.transient_context_messages,
            )
            view = self._snip_history(spec, view)
            view = self._drop_orphan_tool_results(view)
            if media is not None:
                # Appended after governance on purpose: this message is
                # ephemeral (never in ``messages``), so no pruning rule is
                # allowed to strip the images the last tool call produced.
                view = [*view, media]
            notice = spec.deferred_tool_notice()
            if notice:
                # Keep one system message (Anthropic's converter takes the
                # last one and drops earlier ones) and keep it byte-stable
                # between turns: the notice only changes when a tool_search
                # discloses a new schema, which invalidates the prefix anyway.
                view = self._append_system_note(
                    view, f"<deferred-tools>\n{notice}\n</deferred-tools>"
                )
            return self._backfill_missing_tool_results(view)
        except Exception as exc:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            logger.warning(
                "Context governance failed on turn {} for {}: {}; applying minimal repair",
                iteration if iteration is not None else "?",
                spec.session_key or "default",
                exc,
            )
            try:
                view = strip_stale_reasoning_content(messages)
                view = self._drop_nameless_tool_calls(view)
                view = self._drop_orphan_tool_results(view)
                return self._backfill_missing_tool_results(view)
            except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
                return messages

    @staticmethod
    def _append_system_note(
        view: list[dict[str, Any]], note: str
    ) -> list[dict[str, Any]]:
        """Attach an ephemeral note to the request's single system message.

        Anthropic's converter keeps only the *last* system message, so a new
        one would silently replace the real prompt. Appending keeps one
        message and preserves provider prefix caching while the note itself
        is unchanged.
        """
        if not note:
            return view
        if view and view[0].get("role") == "system":
            first = dict(view[0])
            content = first.get("content")
            if isinstance(content, list):
                # Keep the block structure (and its stable/dynamic cacheHint
                # split) intact; flattening a list with ``str()`` would send
                # the Python repr of the blocks to the model.
                first["content"] = [*content, {"type": "text", "text": note}]
            else:
                first["content"] = f"{content or ''}\n\n{note}"
            return [first, *view[1:]]
        return [{"role": "system", "content": note}, *view]

    @staticmethod
    def _last_user_text(messages: list[dict[str, Any]]) -> str:
        """The most recent user-authored text, ignoring tool results."""
        for message in reversed(messages):
            if message.get("role") != "user":
                continue
            if message.get("tool_call_id") or message.get("tool_use_id"):
                continue
            content = message.get("content")
            if isinstance(content, str):
                text = content.strip()
            elif isinstance(content, list):
                text = "\n".join(
                    str(block.get("text") or "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                ).strip()
            else:
                text = ""
            if text:
                return text
        return ""

    async def _request_model(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        hook: AgentHook,
        context: AgentHookContext,
        *,
        on_tool_call_ready: Callable[[Any], Awaitable[None]] | None = None,
        model: str | None = None,
    ):
        """Dispatch one provider request over an already-composed view."""
        tools = spec.tool_definitions()
        self._observe_prefix_churn(spec, messages, tools)
        kwargs = self._build_request_kwargs(
            spec,
            messages,
            tools=tools,
            model=model,
        )
        requested_streaming = hook.wants_streaming()
        stream_request = getattr(self.provider, "chat_stream_with_retry", None)
        streaming = requested_streaming and callable(stream_request)
        if requested_streaming and not streaming:
            logger.debug(
                "Provider {} has no streaming transport; using non-streaming request",
                type(self.provider).__name__,
            )
        if streaming:

            async def _stream(delta: str) -> None:
                await hook.on_stream(context, delta)

            async def _reasoning_stream(
                delta: str,
                channel: ReasoningChannel,
            ) -> None:
                await hook.on_reasoning_stream(context, delta, channel)

            coro = stream_request(
                **kwargs,
                on_content_delta=_stream,
                on_reasoning_delta=_reasoning_stream,
                on_tool_call_ready=on_tool_call_ready,
            )
        else:
            coro = self.provider.chat_with_retry(**kwargs)

        timeout_s = (
            resolve_stream_max_runtime_s(spec.llm_timeout_s)
            if streaming
            else resolve_request_timeout_s(spec.llm_timeout_s)
        )
        return await self._await_provider_response(
            coro,
            timeout_s=timeout_s,
            streaming=streaming,
        )

    def _prefix_rate_card(self) -> CacheRateCard:
        """Pick the cache pricing shape that matches the active provider."""
        provider_spec = getattr(self.provider, "_spec", None) or getattr(
            self.provider, "spec", None
        )
        if getattr(provider_spec, "name", None) == "deepseek":
            # DeepSeek caches automatically: misses pay the normal rate, hits
            # pay ~0.1x, and there is no separate cache-write surcharge.
            return CacheRateCard(
                cache_write_multiplier=1.0,
                cache_read_multiplier=0.1,
                miss_multiplier=1.0,
            )
        return CacheRateCard()

    def _observe_prefix_churn(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> None:
        """Record and log how the request prefix drifted since the last call."""
        key = getattr(spec, "session_key", None)
        if self._prefix_churn is None or key != self._prefix_churn_key:
            self._prefix_churn = PrefixChurnTracker(rate_card=self._prefix_rate_card())
            self._prefix_churn_key = key
            self._last_prefix_churn = None
        signature = ""
        if tools:
            signature = hashlib.sha256(
                json.dumps(
                    tools, sort_keys=True, ensure_ascii=False, default=str
                ).encode("utf-8")
            ).hexdigest()
        report = self._prefix_churn.observe(messages, tool_signature=signature)
        if report is None:
            return
        self._last_prefix_churn = report.to_dict()
        payload = json.dumps(
            self._last_prefix_churn, ensure_ascii=False, sort_keys=True
        )
        session = spec.session_key or "default"
        if report.head_diverged:
            if report.diverged_role == "tools":
                # A tool_search disclosure legitimately changes the tool block;
                # log it as information so it is not mistaken for churn.
                logger.info(
                    "prefix-churn: tool schemas changed for {}; cache prefix rewritten ({})",
                    session,
                    payload,
                )
            else:
                logger.warning(
                    "prefix-churn: head divergence at segment {} role={} for {}: {}",
                    report.diverged_at,
                    report.diverged_role,
                    session,
                    payload,
                )
        elif not report.append_only:
            logger.info(
                "prefix-churn: history rewritten below the head for {}: {}",
                session,
                payload,
            )
        else:
            logger.debug(
                "prefix-churn: append-only turn for {} stable_tokens={} saving_fraction={:.3f}",
                session,
                report.stable_tokens,
                report.saving_fraction,
            )

    @staticmethod
    async def _await_provider_response(
        request: Awaitable[LLMResponse],
        *,
        timeout_s: float | None,
        streaming: bool,
    ) -> LLMResponse:
        """Apply the correct deadline without conflating activity and runtime."""

        if timeout_s is None:
            return await request
        try:
            return await asyncio.wait_for(request, timeout=timeout_s)
        except TimeoutError:
            message = (
                "Error calling LLM: stream exceeded the configured maximum "
                f"runtime of {timeout_s:g}s"
                if streaming
                else f"Error calling LLM: timed out after {timeout_s:g}s"
            )
            return LLMResponse(
                content=message,
                finish_reason="error",
                error_kind="timeout",
            )

    async def _request_finalization_retry(
        self,
        spec: AgentRunSpec,
        messages_for_model: list[dict[str, Any]],
        *,
        model: str | None = None,
    ):
        # ``messages_for_model`` is the request view the model just answered,
        # transient context already composed in; composing it again would
        # send that context twice.
        retry_messages = list(messages_for_model)
        retry_messages.append(build_finalization_retry_message())
        retry_messages = self._snip_history(spec, retry_messages)
        kwargs = self._build_request_kwargs(
            spec, retry_messages, tools=None, model=model
        )
        return await self._await_provider_response(
            self.provider.chat_with_retry(**kwargs),
            timeout_s=resolve_request_timeout_s(spec.llm_timeout_s),
            streaming=False,
        )

    @staticmethod
    def _usage_dict(usage: dict[str, Any] | None) -> dict[str, int]:
        if not usage:
            return {}
        result: dict[str, int] = {}
        for key, value in usage.items():
            try:
                result[key] = int(value or 0)
            except (TypeError, ValueError):
                continue
        return result

    async def _wrap_up_after_budget(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        hook: AgentHook,
        record_response: Callable[..., Awaitable[dict[str, int]]],
        *,
        iteration: int,
        model: str | None = None,
    ) -> str:
        """One answer without tools after the budget ran out, or a fixed note."""

        if iteration == 0:
            # Spent before this run asked anything: nothing to wrap up.
            return _TOKEN_BUDGET_MESSAGE
        self._enter_noted(
            spec,
            messages,
            {"role": "user", "content": _TOKEN_BUDGET_WRAP_UP},
            "token_budget",
        )
        context = AgentHookContext(iteration=iteration, messages=messages)
        try:
            view = self._request_view(spec, messages, iteration=iteration)
            kwargs = self._build_request_kwargs(spec, view, tools=None, model=model)
            response = await self._await_provider_response(
                self.provider.chat_with_retry(**kwargs),
                timeout_s=resolve_request_timeout_s(spec.llm_timeout_s),
                streaming=False,
            )
            await record_response(response, context)
            text = hook.finalize_content(context, response.content)
        except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            logger.exception(
                "Budget wrap-up failed for {}", spec.session_key or "default"
            )
            return _TOKEN_BUDGET_MESSAGE
        if response.finish_reason == "error" or is_blank_text(text):
            return _TOKEN_BUDGET_MESSAGE
        return str(text)

    @staticmethod
    def _token_allowance_spent(spec: AgentRunSpec, usage: dict[str, int]) -> bool:
        """Whether the run has used up the tokens its host allows it."""
        if spec.token_allowance is None:
            return False
        try:
            allowance = spec.token_allowance()
        except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            logger.exception(
                "token_allowance failed for {}; continuing run",
                spec.session_key or "default",
            )
            return False
        if allowance is None:
            return False
        # Every response carries a total (``_with_total``), and the Goal
        # charges a Turn this same accumulated total when it settles.
        return usage.get("total_tokens", 0) >= allowance

    @staticmethod
    def _with_total(usage: dict[str, int]) -> dict[str, int]:
        """One response's usage with a total, so budgets count every response.

        Some providers omit ``total_tokens`` or send 0; summing totals across
        responses would then undercount.
        """
        if usage and usage.get("total_tokens", 0) <= 0:
            usage["total_tokens"] = max(0, usage.get("prompt_tokens", 0)) + max(
                0, usage.get("completion_tokens", 0)
            )
        return usage

    @staticmethod
    def _accumulate_usage(target: dict[str, int], addition: dict[str, int]) -> None:
        for key, value in addition.items():
            target[key] = target.get(key, 0) + value

    @staticmethod
    def _merge_usage(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
        merged = dict(left)
        for key, value in right.items():
            merged[key] = merged.get(key, 0) + value
        return merged
