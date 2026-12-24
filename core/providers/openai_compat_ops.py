"""OpenAI-compatible provider for all non-Anthropic LLM APIs."""

from __future__ import annotations

from core.providers.base import LLMProvider

from .openai_compat_common import (
    _extract_tc_extras,
    _get,
    _loads_tool_arguments,
    _short_tool_id,
)

import asyncio
import hashlib
import importlib.util
import json
import os
import secrets
import string
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.providers.registry import ProviderSpec
import json_repair
from loguru import logger
from openai import Omit
from core.observability import log_llm_call
from core.redaction import redact_messages
from core.providers.base import (
    LLMProvider,
    LLMResponse,
    ProviderCapabilityError,
    ProviderConfigurationError,
    ReasoningDeltaCallback,
    ToolCallRequest,
)
from core.providers.model_compat import resolve_model_compat
from core.providers.openai_responses import (
    consume_sdk_stream,
    convert_messages,
    convert_tools,
    parse_response_output,
)
from core.providers.protocol_config import ProviderCompat, apply_chat_compat
from core.providers.reasoning import (
    OPENROUTER_REASONING_DETAILS,
    infer_reasoning_capabilities,
)
from core.providers.stream_tool_calls import LiveToolCallBuffer
from core.providers.timeouts import (
    StreamIdleTimeoutError,
    iter_with_stream_idle_timeout,
    resolve_stream_idle_timeout_s,
)
from core.reasoning import ReasoningChannel


class OpenAICompatProviderOps:
    def _parse(self, response: Any) -> LLMResponse:
        if isinstance(response, str):
            return LLMResponse(content=response, finish_reason="stop")

        response_map = self._maybe_mapping(response)
        if response_map is not None:
            choices = response_map.get("choices") or []
            if not choices:
                content = self._extract_text_content(
                    response_map.get("content") or response_map.get("output_text")
                )
                reasoning_content = self._extract_text_content(
                    response_map.get("reasoning_content")
                )
                if content is not None:
                    return LLMResponse(
                        content=content,
                        reasoning_content=reasoning_content,
                        finish_reason=str(response_map.get("finish_reason") or "stop"),
                        usage=self._extract_usage(response_map),
                    )
                return LLMResponse(
                    content="Error: API returned empty choices.", finish_reason="error"
                )

            choice0 = self._maybe_mapping(choices[0]) or {}
            msg0 = self._maybe_mapping(choice0.get("message")) or {}
            content = self._extract_text_content(msg0.get("content"))
            finish_reason = str(choice0.get("finish_reason") or "stop")

            raw_tool_calls: list[Any] = []
            reasoning_content = msg0.get("reasoning_content")
            if not reasoning_content and msg0.get("reasoning"):
                reasoning_content = self._extract_text_content(msg0.get("reasoning"))
            reasoning_details = self._reasoning_details(msg0.get("reasoning_details"))
            for ch in choices:
                ch_map = self._maybe_mapping(ch) or {}
                m = self._maybe_mapping(ch_map.get("message")) or {}
                tool_calls = m.get("tool_calls")
                if isinstance(tool_calls, list) and tool_calls:
                    raw_tool_calls.extend(tool_calls)
                    if ch_map.get("finish_reason") in ("tool_calls", "stop"):
                        finish_reason = str(ch_map["finish_reason"])
                if not content:
                    content = self._extract_text_content(m.get("content"))
                if not reasoning_content:
                    reasoning_content = m.get("reasoning_content")
                if not reasoning_details:
                    reasoning_details = self._reasoning_details(
                        m.get("reasoning_details")
                    )

            parsed_tool_calls = []
            for tc in raw_tool_calls:
                tc_map = self._maybe_mapping(tc) or {}
                fn = self._maybe_mapping(tc_map.get("function")) or {}
                args = fn.get("arguments", {})
                malformed = False
                if isinstance(args, str):
                    args, malformed = _loads_tool_arguments(
                        args,
                        tool_name=str(fn.get("name") or ""),
                        truncated=finish_reason == "length",
                    )
                    if malformed:
                        self._malformed_tool_calls += 1
                ec, prov, fn_prov = _extract_tc_extras(tc)
                parsed_tool_calls.append(
                    ToolCallRequest(
                        id=_short_tool_id(),
                        name=str(fn.get("name") or ""),
                        arguments=args if isinstance(args, dict) else {},
                        arguments_error="arguments are not a JSON object"
                        if malformed
                        else None,
                        extra_content=ec,
                        provider_specific_fields=prov,
                        function_provider_specific_fields=fn_prov,
                    )
                )

            return LLMResponse(
                content=content,
                tool_calls=parsed_tool_calls,
                finish_reason=finish_reason,
                usage=self._extract_usage(response_map),
                reasoning_content=reasoning_content
                if isinstance(reasoning_content, str)
                else None,
                reasoning_summary=self._reasoning_details_summary(reasoning_details),
                provider_state=(
                    {OPENROUTER_REASONING_DETAILS: reasoning_details}
                    if self._spec
                    and self._spec.name == "openrouter"
                    and reasoning_details
                    else None
                ),
            )

        if not response.choices:
            return LLMResponse(
                content="Error: API returned empty choices.", finish_reason="error"
            )

        choice = response.choices[0]
        msg = choice.message
        content = msg.content
        finish_reason = choice.finish_reason

        raw_tool_calls: list[Any] = []
        for ch in response.choices:
            m = ch.message
            if hasattr(m, "tool_calls") and m.tool_calls:
                raw_tool_calls.extend(m.tool_calls)
                if ch.finish_reason in ("tool_calls", "stop"):
                    finish_reason = ch.finish_reason
            if not content and m.content:
                content = m.content

        tool_calls = []
        for tc in raw_tool_calls:
            args = tc.function.arguments
            malformed = False
            if isinstance(args, str):
                args, malformed = _loads_tool_arguments(
                    args,
                    tool_name=str(tc.function.name or ""),
                    truncated=finish_reason == "length",
                )
                if malformed:
                    self._malformed_tool_calls += 1
            ec, prov, fn_prov = _extract_tc_extras(tc)
            tool_calls.append(
                ToolCallRequest(
                    id=_short_tool_id(),
                    name=tc.function.name,
                    arguments=args if isinstance(args, dict) else {},
                    arguments_error="arguments are not a JSON object"
                    if malformed
                    else None,
                    extra_content=ec,
                    provider_specific_fields=prov,
                    function_provider_specific_fields=fn_prov,
                )
            )

        reasoning_content = getattr(msg, "reasoning_content", None) or None
        if not reasoning_content and getattr(msg, "reasoning", None):
            reasoning_content = msg.reasoning
        msg_map = self._maybe_mapping(msg) or {}
        reasoning_details = self._reasoning_details(msg_map.get("reasoning_details"))

        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason or "stop",
            usage=self._extract_usage(response),
            reasoning_content=reasoning_content,
            reasoning_summary=self._reasoning_details_summary(reasoning_details),
            provider_state=(
                {OPENROUTER_REASONING_DETAILS: reasoning_details}
                if self._spec and self._spec.name == "openrouter" and reasoning_details
                else None
            ),
        )


    def _parse_chunks(self, chunks: list[Any]) -> LLMResponse:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tc_bufs: dict[int, dict[str, Any]] = {}
        finish_reason = "stop"
        usage: dict[str, int] = {}
        reasoning_details: list[dict[str, Any]] = []

        def _accum_tc(tc: Any, idx_hint: int) -> None:
            """Accumulate one streaming tool-call delta into *tc_bufs*."""
            tc_index: int = (
                _get(tc, "index") if _get(tc, "index") is not None else idx_hint
            )
            buf = tc_bufs.setdefault(
                tc_index,
                {
                    "id": "",
                    "name": "",
                    "arguments": "",
                    "extra_content": None,
                    "prov": None,
                    "fn_prov": None,
                },
            )
            tc_id = _get(tc, "id")
            if tc_id:
                buf["id"] = str(tc_id)
            fn = _get(tc, "function")
            if fn is not None:
                fn_name = _get(fn, "name")
                if fn_name:
                    buf["name"] = str(fn_name)
                fn_args = _get(fn, "arguments")
                if fn_args:
                    buf["arguments"] += str(fn_args)
            ec, prov, fn_prov = _extract_tc_extras(tc)
            if ec:
                buf["extra_content"] = ec
            if prov:
                buf["prov"] = prov
            if fn_prov:
                buf["fn_prov"] = fn_prov

        for chunk in chunks:
            if isinstance(chunk, str):
                content_parts.append(chunk)
                continue

            chunk_map = self._maybe_mapping(chunk)
            if chunk_map is not None:
                choices = chunk_map.get("choices") or []
                if not choices:
                    usage = self._extract_usage(chunk_map) or usage
                    text = self._extract_text_content(
                        chunk_map.get("content") or chunk_map.get("output_text")
                    )
                    if text:
                        content_parts.append(text)
                    continue
                choice = self._maybe_mapping(choices[0]) or {}
                if choice.get("finish_reason"):
                    finish_reason = str(choice["finish_reason"])
                delta = self._maybe_mapping(choice.get("delta")) or {}
                text = self._extract_text_content(delta.get("content"))
                if text:
                    content_parts.append(text)
                text = self._extract_text_content(delta.get("reasoning_content"))
                if not text:
                    text = self._extract_text_content(delta.get("reasoning"))
                if text:
                    reasoning_parts.append(text)
                reasoning_details.extend(
                    self._reasoning_details(delta.get("reasoning_details"))
                )
                for idx, tc in enumerate(delta.get("tool_calls") or []):
                    _accum_tc(tc, idx)
                usage = self._extract_usage(chunk_map) or usage
                continue

            if not chunk.choices:
                usage = self._extract_usage(chunk) or usage
                continue
            choice = chunk.choices[0]
            if choice.finish_reason:
                finish_reason = choice.finish_reason
            delta = choice.delta
            if delta and delta.content:
                content_parts.append(delta.content)
            if delta:
                reasoning = getattr(delta, "reasoning_content", None)
                if not reasoning:
                    reasoning = getattr(delta, "reasoning", None)
                if reasoning:
                    reasoning_parts.append(reasoning)
                delta_map = self._maybe_mapping(delta) or {}
                reasoning_details.extend(
                    self._reasoning_details(delta_map.get("reasoning_details"))
                )
            for tc in (delta.tool_calls or []) if delta else []:
                _accum_tc(tc, getattr(tc, "index", 0))

        tool_calls: list[ToolCallRequest] = []
        for b in tc_bufs.values():
            args: dict[str, Any] = {}
            malformed = False
            if b["arguments"]:
                args, malformed = _loads_tool_arguments(
                    b["arguments"],
                    tool_name=str(b.get("name") or ""),
                    truncated=finish_reason == "length",
                )
                if malformed:
                    self._malformed_tool_calls += 1
            tool_calls.append(
                ToolCallRequest(
                    id=b["id"] or _short_tool_id(),
                    name=b["name"],
                    arguments=args,
                    arguments_error="arguments are not a JSON object"
                    if malformed
                    else None,
                    extra_content=b.get("extra_content"),
                    provider_specific_fields=b.get("prov"),
                    function_provider_specific_fields=b.get("fn_prov"),
                )
            )

        return LLMResponse(
            content="".join(content_parts) or None,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
            reasoning_content="".join(reasoning_parts) or None,
            reasoning_summary=self._reasoning_details_summary(reasoning_details),
            provider_state=(
                {OPENROUTER_REASONING_DETAILS: reasoning_details}
                if self._spec and self._spec.name == "openrouter" and reasoning_details
                else None
            ),
        )


    @classmethod
    def _extract_error_metadata(cls, e: Exception) -> dict[str, Any]:
        response = getattr(e, "response", None)
        headers = getattr(response, "headers", None)
        payload = (
            getattr(e, "body", None)
            or getattr(e, "doc", None)
            or getattr(response, "text", None)
        )
        if payload is None and response is not None:
            response_json = getattr(response, "json", None)
            if callable(response_json):
                try:
                    payload = response_json()
                except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
                    payload = None
        error_type, error_code = LLMProvider._extract_error_type_code(payload)

        status_code = getattr(e, "status_code", None)
        if status_code is None and response is not None:
            status_code = getattr(response, "status_code", None)

        should_retry: bool | None = None
        if headers is not None:
            raw = headers.get("x-should-retry")
            if isinstance(raw, str):
                lowered = raw.strip().lower()
                if lowered == "true":
                    should_retry = True
                elif lowered == "false":
                    should_retry = False

        error_kind: str | None = None
        error_name = e.__class__.__name__.lower()
        if "timeout" in error_name:
            error_kind = "timeout"
        elif "connection" in error_name:
            error_kind = "connection"

        return {
            "error_status_code": int(status_code) if status_code is not None else None,
            "error_kind": error_kind,
            "error_type": error_type,
            "error_code": error_code,
            "error_retry_after_s": LLMProvider._extract_retry_after_from_headers(headers),
            "error_should_retry": should_retry,
        }


    @staticmethod
    def _handle_error(
        e: Exception,
        *,
        spec: ProviderSpec | None = None,
        api_base: str | None = None,
    ) -> LLMResponse:
        if isinstance(e, (ProviderCapabilityError, ProviderConfigurationError)):
            return LLMResponse(
                content=str(e),
                finish_reason="error",
                error_kind="capability"
                if isinstance(e, ProviderCapabilityError)
                else "configuration",
                error_should_retry=False,
            )
        body = (
            getattr(e, "doc", None)
            or getattr(e, "body", None)
            or getattr(getattr(e, "response", None), "text", None)
        )
        body_text = (
            body if isinstance(body, str) else str(body) if body is not None else ""
        )
        msg = (
            f"Error: {body_text.strip()[:500]}"
            if body_text.strip()
            else f"Error calling LLM: {e}"
        )

        text = f"{body_text} {e}".lower()
        if (
            spec
            and spec.is_local
            and ("502" in text or "connection" in text or "refused" in text)
        ):
            msg += (
                "\nHint: this is a local model endpoint. Check that the local server is reachable at "
                f"{api_base or spec.default_api_base}, and if you are using a proxy/tunnel, make sure it "
                "can reach your local Ollama/vLLM service instead of routing localhost through the remote host."
            )

        response = getattr(e, "response", None)
        retry_after = LLMProvider._extract_retry_after_from_headers(
            getattr(response, "headers", None)
        )
        if retry_after is None:
            retry_after = LLMProvider._extract_retry_after(msg)
        return LLMResponse(
            content=msg,
            finish_reason="error",
            retry_after=retry_after,
            **OpenAICompatProviderOps._extract_error_metadata(e),
        )


    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> LLMResponse:
        started = time.monotonic()
        response: LLMResponse | None = None
        try:
            await self.refresh_request_credentials()
            if self._should_use_responses_api(model, reasoning_effort):
                try:
                    body = self._build_responses_body(
                        messages,
                        tools,
                        model,
                        max_tokens,
                        temperature,
                        reasoning_effort,
                        tool_choice,
                    )
                    result = parse_response_output(
                        await self._client.responses.create(
                            **body, extra_headers=self._request_headers()
                        )
                    )
                    self._record_responses_success(model, reasoning_effort)
                    response = result
                    return result
                except Exception as responses_error:
                    if (
                        self.protocol == "openai_responses"
                        or not self._should_fallback_from_responses_error(
                            responses_error
                        )
                    ):
                        raise
                    self._record_responses_failure(model, reasoning_effort)

            kwargs = self._build_kwargs(
                messages,
                tools,
                model,
                max_tokens,
                temperature,
                reasoning_effort,
                tool_choice,
            )
            response = self._parse(
                await self._client.chat.completions.create(
                    **kwargs, extra_headers=self._request_headers()
                )
            )
            return response
        except Exception as e:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            response = self.redact_error(
                self._handle_error(e, spec=self._spec, api_base=self.api_base),
                e,
                [self.api_key, *self.extra_headers.values()],
            )
            return response
        finally:
            self._emit_observability(
                model=model,
                messages=messages,
                tools=tools,
                response=response,
                duration_ms=int((time.monotonic() - started) * 1000),
            )


    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        on_content_delta: Callable[[str], Awaitable[None]] | None = None,
        on_reasoning_delta: ReasoningDeltaCallback | None = None,
        on_tool_call_ready: Callable[[Any], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        idle_timeout_s = resolve_stream_idle_timeout_s()
        started = time.monotonic()
        response: LLMResponse | None = None
        stream = None
        try:
            await self.refresh_request_credentials()
            if self._should_use_responses_api(model, reasoning_effort):
                try:
                    body = self._build_responses_body(
                        messages,
                        tools,
                        model,
                        max_tokens,
                        temperature,
                        reasoning_effort,
                        tool_choice,
                    )
                    body["stream"] = True
                    stream = await self._client.responses.create(
                        **body, extra_headers=self._request_headers()
                    )

                    async def _timed_stream():
                        async for event in iter_with_stream_idle_timeout(
                            stream, timeout_s=idle_timeout_s
                        ):
                            yield event

                    (
                        content,
                        tool_calls,
                        finish_reason,
                        usage,
                        reasoning_content,
                        provider_state,
                    ) = await consume_sdk_stream(
                        _timed_stream(),
                        on_content_delta,
                        on_reasoning_delta,
                    )
                    self._record_responses_success(model, reasoning_effort)
                    response = LLMResponse(
                        content=content or None,
                        tool_calls=tool_calls,
                        finish_reason=finish_reason,
                        usage=usage,
                        reasoning_summary=reasoning_content,
                        provider_state=provider_state,
                    )
                    return response
                except Exception as responses_error:
                    if (
                        stream is not None
                        or self.protocol == "openai_responses"
                        or not self._should_fallback_from_responses_error(
                            responses_error
                        )
                    ):
                        raise
                    self._record_responses_failure(model, reasoning_effort)

            kwargs = self._build_kwargs(
                messages,
                tools,
                model,
                max_tokens,
                temperature,
                reasoning_effort,
                tool_choice,
            )
            kwargs["stream"] = True
            kwargs["stream_options"] = {"include_usage": True}
            stream = await self._client.chat.completions.create(
                **kwargs, extra_headers=self._request_headers()
            )
            chunks: list[Any] = []
            # Live tool-call buffer. The runner may start a read-only call as
            # soon as its arguments are complete, instead of waiting for the
            # whole response; `_parse_chunks` still walks the raw chunks, so
            # this buffer only decides *when* a call is announced, never what
            # the final response contains.
            live = LiveToolCallBuffer(_loads_tool_arguments)

            async def _announce(calls: list[ToolCallRequest]) -> None:
                if on_tool_call_ready is None:
                    return
                for call in calls:
                    await on_tool_call_ready(call)

            async for chunk in iter_with_stream_idle_timeout(
                stream, timeout_s=idle_timeout_s
            ):
                chunks.append(chunk)
                if on_content_delta and chunk.choices:
                    text = getattr(chunk.choices[0].delta, "content", None)
                    if text:
                        await on_content_delta(text)
                if chunk.choices:
                    await self._emit_stream_reasoning(
                        chunk.choices[0].delta,
                        on_reasoning_delta,
                    )
                    delta = getattr(chunk.choices[0], "delta", None)
                    for idx, tc in enumerate(getattr(delta, "tool_calls", None) or []):
                        tc_index = _get(tc, "index")
                        # A new index means every lower one is finished. Emit
                        # them before buffering this delta.
                        if tc_index is not None:
                            await _announce(live.ready_before(int(tc_index)))
                        live.feed(tc, idx)
            if not any(
                choice.finish_reason is not None
                for chunk in chunks
                for choice in chunk.choices
            ):
                raise RuntimeError("Chat stream ended before its terminal event")
            await _announce(live.ready_at_end())
            response = self._parse_chunks(chunks)
            return response
        except StreamIdleTimeoutError:
            response = LLMResponse(
                content=(
                    f"Error calling LLM: stream stalled for more than "
                    f"{idle_timeout_s} seconds"
                ),
                finish_reason="error",
                error_kind="timeout",
            )
            return response
        except Exception as e:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
            response = self.redact_error(
                self._handle_error(e, spec=self._spec, api_base=self.api_base),
                e,
                [self.api_key, *self.extra_headers.values()],
            )
            return response
        finally:
            if stream is not None:
                await stream.close()
            self._emit_observability(
                model=model,
                messages=messages,
                tools=tools,
                response=response,
                duration_ms=int((time.monotonic() - started) * 1000),
            )


    def get_default_model(self) -> str:
        return self.default_model


    def _emit_observability(
        self,
        *,
        model: str | None,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        response: LLMResponse | None,
        duration_ms: int,
    ) -> None:
        """Forward one chat / chat_stream call to the observability bus.

        Errors are swallowed: logging must never break a workflow.
        """
        try:
            provider_name = self._spec.name if self._spec else "openai_compat"
            chosen_model = model or self.default_model

            request_preview: dict[str, Any] = {
                "model": chosen_model,
                "message_count": len(messages),
                "tool_count": len(tools) if tools else 0,
                "first_role": messages[0].get("role") if messages else None,
                "last_role": messages[-1].get("role") if messages else None,
            }

            response_text: Any = None
            tool_calls_payload: list[dict[str, Any]] | None = None
            usage: dict[str, int] | None = None
            finish_reason: str | None = None
            error: str | None = None
            status = "ok"

            if response is not None:
                finish_reason = response.finish_reason
                usage = dict(response.usage) if response.usage else None
                response_text = response.content
                if response.tool_calls:
                    tool_calls_payload = [
                        {
                            "name": tc.name,
                            "arguments": tc.arguments,
                        }
                        for tc in response.tool_calls
                    ]
                if response.finish_reason == "error":
                    status = "error"
                    error = response.content

            log_llm_call(
                provider=provider_name,
                model=chosen_model,
                phase=None,
                duration_ms=duration_ms,
                status=status,
                finish_reason=finish_reason,
                usage=usage,
                request=request_preview,
                response=response_text,
                tool_calls=tool_calls_payload,
                error=error,
            )
        except Exception:  # pragma: no cover - logging must not raise  # noqa: S110, BLE001 - best-effort cleanup; nothing actionable to log
            pass
