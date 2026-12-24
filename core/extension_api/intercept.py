"""Two-phase interception pipeline (Burp ``ProxyRequestHandler`` model).

Every tool call passes through an immutable request value twice — when it is
received and just before it is sent — and every tool result passes through the
response phases. Handlers return explicit action objects (continue / intercept
/ do-not-intercept / drop) instead of mutating shared state, and metadata
(notes, highlight, tags) travels in a separate :class:`Annotations` channel.

The pipeline can be handed to the agent runner as ``pre_tool_hook`` /
``post_tool_hook`` callables (see :mod:`core.extension_api.integrations`).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from loguru import logger

from core.extension_api.registration import Registration


class MessageReceivedAction(StrEnum):
    CONTINUE = "continue"
    INTERCEPT = "intercept"
    DO_NOT_INTERCEPT = "do_not_intercept"
    DROP = "drop"


class MessageToBeSentAction(StrEnum):
    CONTINUE = "continue"
    DROP = "drop"


@dataclass(frozen=True, slots=True)
class Annotations:
    """Side-channel metadata that travels with a message untouched."""

    notes: str = ""
    highlight: str | None = None
    tags: tuple[str, ...] = ()

    def has_notes(self) -> bool:
        return bool(self.notes)

    def with_notes(self, notes: str) -> Annotations:
        return replace(self, notes=notes)

    def with_highlight(self, highlight: str | None) -> Annotations:
        return replace(self, highlight=highlight)

    def with_tags(self, *tags: str) -> Annotations:
        return replace(self, tags=tuple(dict.fromkeys((*self.tags, *tags))))

    def merge(self, other: Annotations) -> Annotations:
        notes = self.notes
        if other.notes:
            notes = f"{notes}; {other.notes}" if notes else other.notes
        tags = tuple(dict.fromkeys((*self.tags, *other.tags)))
        return Annotations(
            notes=notes,
            highlight=other.highlight
            if other.highlight is not None
            else self.highlight,
            tags=tags,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"notes": self.notes, "tags": list(self.tags)}
        if self.highlight is not None:
            out["highlight"] = self.highlight
        return out

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> Annotations:
        if not raw:
            return cls()
        return cls(
            notes=str(raw.get("notes", "") or ""),
            highlight=raw.get("highlight"),
            tags=tuple(str(t) for t in raw.get("tags", ()) or ()),
        )


_EMPTY_ANNOTATIONS = Annotations()


@dataclass(frozen=True, slots=True)
class InterceptedRequest:
    """Immutable tool-call request seen by intercept handlers."""

    tool_call_id: str
    tool_name: str
    arguments: Mapping[str, Any]
    annotations: Annotations = _EMPTY_ANNOTATIONS
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def with_arguments(
        self,
        arguments: Mapping[str, Any],
        annotations: Annotations | None = None,
    ) -> InterceptedRequest:
        return replace(
            self,
            arguments=dict(arguments),
            annotations=self.annotations if annotations is None else annotations,
        )

    def with_annotations(self, annotations: Annotations) -> InterceptedRequest:
        return replace(self, annotations=annotations)


@dataclass(frozen=True, slots=True)
class InterceptedResponse:
    """Immutable tool-call result seen by response handlers."""

    tool_name: str
    content: Any
    status: str = "ok"
    annotations: Annotations = _EMPTY_ANNOTATIONS
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def with_content(
        self, content: Any, annotations: Annotations | None = None
    ) -> InterceptedResponse:
        return replace(
            self,
            content=content,
            annotations=self.annotations if annotations is None else annotations,
        )

    def with_annotations(self, annotations: Annotations) -> InterceptedResponse:
        return replace(self, annotations=annotations)


@dataclass(frozen=True, slots=True)
class RequestReceivedAction:
    action: MessageReceivedAction
    request: InterceptedRequest | None = None
    annotations: Annotations = _EMPTY_ANNOTATIONS

    @classmethod
    def continue_with(
        cls, request: InterceptedRequest, annotations: Annotations | None = None
    ) -> RequestReceivedAction:
        ann = annotations or _EMPTY_ANNOTATIONS
        return cls(MessageReceivedAction.CONTINUE, request, ann)

    @classmethod
    def intercept(
        cls, request: InterceptedRequest, annotations: Annotations | None = None
    ) -> RequestReceivedAction:
        ann = annotations or _EMPTY_ANNOTATIONS
        return cls(MessageReceivedAction.INTERCEPT, request, ann)

    @classmethod
    def do_not_intercept(
        cls, request: InterceptedRequest, annotations: Annotations | None = None
    ) -> RequestReceivedAction:
        ann = annotations or _EMPTY_ANNOTATIONS
        return cls(MessageReceivedAction.DO_NOT_INTERCEPT, request, ann)

    @classmethod
    def drop(cls, annotations: Annotations | None = None) -> RequestReceivedAction:
        return cls(MessageReceivedAction.DROP, None, annotations or _EMPTY_ANNOTATIONS)


@dataclass(frozen=True, slots=True)
class RequestToBeSentAction:
    action: MessageToBeSentAction
    request: InterceptedRequest | None = None
    annotations: Annotations = _EMPTY_ANNOTATIONS

    @classmethod
    def continue_with(
        cls, request: InterceptedRequest, annotations: Annotations | None = None
    ) -> RequestToBeSentAction:
        ann = annotations or _EMPTY_ANNOTATIONS
        return cls(MessageToBeSentAction.CONTINUE, request, ann)

    @classmethod
    def drop(cls, annotations: Annotations | None = None) -> RequestToBeSentAction:
        return cls(MessageToBeSentAction.DROP, None, annotations or _EMPTY_ANNOTATIONS)


@dataclass(frozen=True, slots=True)
class ResponseReceivedAction:
    action: MessageReceivedAction
    response: InterceptedResponse | None = None
    annotations: Annotations = _EMPTY_ANNOTATIONS

    @classmethod
    def continue_with(
        cls, response: InterceptedResponse, annotations: Annotations | None = None
    ) -> ResponseReceivedAction:
        ann = annotations or _EMPTY_ANNOTATIONS
        return cls(MessageReceivedAction.CONTINUE, response, ann)

    @classmethod
    def drop(cls, annotations: Annotations | None = None) -> ResponseReceivedAction:
        return cls(MessageReceivedAction.DROP, None, annotations or _EMPTY_ANNOTATIONS)


@dataclass(frozen=True, slots=True)
class ResponseToBeSentAction:
    action: MessageToBeSentAction
    response: InterceptedResponse | None = None
    annotations: Annotations = _EMPTY_ANNOTATIONS

    @classmethod
    def continue_with(
        cls, response: InterceptedResponse, annotations: Annotations | None = None
    ) -> ResponseToBeSentAction:
        ann = annotations or _EMPTY_ANNOTATIONS
        return cls(MessageToBeSentAction.CONTINUE, response, ann)

    @classmethod
    def drop(cls, annotations: Annotations | None = None) -> ResponseToBeSentAction:
        return cls(MessageToBeSentAction.DROP, None, annotations or _EMPTY_ANNOTATIONS)


@runtime_checkable
class RequestHandler(Protocol):
    def handle_request_received(
        self, request: InterceptedRequest
    ) -> RequestReceivedAction: ...

    def handle_request_to_be_sent(
        self, request: InterceptedRequest
    ) -> RequestToBeSentAction: ...


@runtime_checkable
class ResponseHandler(Protocol):
    def handle_response_received(
        self, response: InterceptedResponse
    ) -> ResponseReceivedAction: ...

    def handle_response_to_be_sent(
        self, response: InterceptedResponse
    ) -> ResponseToBeSentAction: ...


class Disposition(StrEnum):
    PROCEED = "proceed"
    ASK = "ask"
    DROP = "drop"


@dataclass(frozen=True, slots=True)
class PipelineResult:
    disposition: Disposition
    request: InterceptedRequest | None = None
    response: InterceptedResponse | None = None
    annotations: Annotations = _EMPTY_ANNOTATIONS
    dropped_by: str | None = None
    reason: str = ""

    @property
    def proceeded(self) -> bool:
        return self.disposition is not Disposition.DROP


def format_annotations(annotations: Annotations) -> list[str]:
    """Render annotations as model-visible hook context lines."""
    lines: list[str] = []
    if annotations.notes:
        lines.append(f"intercept note: {annotations.notes}")
    if annotations.highlight:
        lines.append(f"intercept highlight: {annotations.highlight}")
    if annotations.tags:
        lines.append("intercept tags: " + ", ".join(annotations.tags))
    return lines


class InterceptPipeline:
    """Ordered handler registry for tool-call requests and responses."""

    def __init__(self, *, reraise: bool = False) -> None:
        self._lock = threading.RLock()
        self._reraise = reraise
        self._request_handlers: dict[int, tuple[str, RequestHandler]] = {}
        self._response_handlers: dict[int, tuple[str, ResponseHandler]] = {}
        self._next_id = 0

    def _next_key(self) -> int:
        key = self._next_id
        self._next_id += 1
        return key

    def register_request_handler(
        self, handler: RequestHandler, name: str | None = None
    ) -> Registration:
        if not callable(
            getattr(handler, "handle_request_received", None)
        ) or not callable(getattr(handler, "handle_request_to_be_sent", None)):
            raise TypeError(
                "request handler must implement handle_request_received() and "
                "handle_request_to_be_sent()"
            )
        key = self._next_key()
        label = name or type(handler).__name__
        with self._lock:
            self._request_handlers[key] = (label, handler)

        def _revoke() -> None:
            with self._lock:
                self._request_handlers.pop(key, None)

        return Registration(_revoke=_revoke, name=f"request-handler:{label}")

    def register_response_handler(
        self, handler: ResponseHandler, name: str | None = None
    ) -> Registration:
        if not callable(
            getattr(handler, "handle_response_received", None)
        ) or not callable(getattr(handler, "handle_response_to_be_sent", None)):
            raise TypeError(
                "response handler must implement handle_response_received() and "
                "handle_response_to_be_sent()"
            )
        key = self._next_key()
        label = name or type(handler).__name__
        with self._lock:
            self._response_handlers[key] = (label, handler)

        def _revoke() -> None:
            with self._lock:
                self._response_handlers.pop(key, None)

        return Registration(_revoke=_revoke, name=f"response-handler:{label}")

    @property
    def has_request_handlers(self) -> bool:
        with self._lock:
            return bool(self._request_handlers)

    @property
    def has_response_handlers(self) -> bool:
        with self._lock:
            return bool(self._response_handlers)

    def _snapshot(self, handlers: dict[int, tuple[str, Any]]) -> list[tuple[str, Any]]:
        with self._lock:
            return [handlers[key] for key in sorted(handlers)]

    def _invoke(self, label: str, fn: Callable[[], Any]) -> Any | None:
        try:
            return fn()
        except Exception:
            if self._reraise:
                raise
            logger.exception("intercept handler {} failed", label)
            return None

    def evaluate_request(self, request: InterceptedRequest) -> PipelineResult:
        """Run the received phase, then the to-be-sent phase."""
        annotations = request.annotations
        current = request
        needs_ask = False
        reason = ""
        for label, handler in self._snapshot(self._request_handlers):
            received = self._invoke(
                label, lambda h=handler, r=current: h.handle_request_received(r)
            )
            if received is None:
                continue
            annotations = annotations.merge(received.annotations)
            if received.action is MessageReceivedAction.DROP:
                return PipelineResult(
                    Disposition.DROP,
                    annotations=annotations,
                    dropped_by=label,
                    reason=annotations.notes or "request dropped by handler",
                )
            if received.action is MessageReceivedAction.INTERCEPT:
                needs_ask = True
                if not reason:
                    reason = annotations.notes or "request intercepted for approval"
            elif received.action is MessageReceivedAction.DO_NOT_INTERCEPT:
                needs_ask = False
                reason = ""
            if received.request is not None:
                current = received.request
            current = current.with_annotations(annotations)

        for label, handler in self._snapshot(self._request_handlers):
            sent = self._invoke(
                label, lambda h=handler, r=current: h.handle_request_to_be_sent(r)
            )
            if sent is None:
                continue
            annotations = annotations.merge(sent.annotations)
            if sent.action is MessageToBeSentAction.DROP:
                return PipelineResult(
                    Disposition.DROP,
                    annotations=annotations,
                    dropped_by=label,
                    reason=annotations.notes or "request dropped before sending",
                )
            if sent.request is not None:
                current = sent.request
            current = current.with_annotations(annotations)

        disposition = Disposition.ASK if needs_ask else Disposition.PROCEED
        return PipelineResult(
            disposition,
            request=current,
            annotations=annotations,
            reason=reason,
        )

    def evaluate_response(self, response: InterceptedResponse) -> PipelineResult:
        """Run the response received phase, then the to-be-sent phase."""
        annotations = response.annotations
        current = response
        for label, handler in self._snapshot(self._response_handlers):
            received = self._invoke(
                label, lambda h=handler, r=current: h.handle_response_received(r)
            )
            if received is None:
                continue
            annotations = annotations.merge(received.annotations)
            if received.action is MessageReceivedAction.DROP:
                return PipelineResult(
                    Disposition.DROP,
                    annotations=annotations,
                    dropped_by=label,
                    reason=annotations.notes or "response dropped by handler",
                )
            if received.response is not None:
                current = received.response
            current = current.with_annotations(annotations)

        for label, handler in self._snapshot(self._response_handlers):
            sent = self._invoke(
                label, lambda h=handler, r=current: h.handle_response_to_be_sent(r)
            )
            if sent is None:
                continue
            annotations = annotations.merge(sent.annotations)
            if sent.action is MessageToBeSentAction.DROP:
                return PipelineResult(
                    Disposition.DROP,
                    annotations=annotations,
                    dropped_by=label,
                    reason=annotations.notes or "response dropped before return",
                )
            if sent.response is not None:
                current = sent.response
            current = current.with_annotations(annotations)

        return PipelineResult(
            Disposition.PROCEED,
            response=current,
            annotations=annotations,
        )

    def handler_counts(self) -> tuple[int, int]:
        with self._lock:
            return len(self._request_handlers), len(self._response_handlers)


__all__ = [
    "Annotations",
    "Disposition",
    "InterceptPipeline",
    "InterceptedRequest",
    "InterceptedResponse",
    "MessageReceivedAction",
    "MessageToBeSentAction",
    "PipelineResult",
    "RequestHandler",
    "RequestReceivedAction",
    "RequestToBeSentAction",
    "ResponseHandler",
    "ResponseReceivedAction",
    "ResponseToBeSentAction",
    "format_annotations",
]
