"""Lightweight spans + redacting error funnel (Burp ``funnel`` pattern).

``Tracer`` produces nested, JSON-exportable spans for agent/tool/MCP work.
``ErrorFunnel`` decides whether an exception may be reported remotely: it
redacts credentials before anything leaves the process, applies assertion
predicates, excludes sensitive detail opt-in, and dedupes by fingerprint.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable



@dataclass
class SpanEvent:
    name: str
    at: float
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    parent_id: str | None = None
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    status: str = "ok"
    attributes: dict[str, Any] = field(default_factory=dict)
    events: list[SpanEvent] = field(default_factory=list)

    @property
    def duration_ms(self) -> float | None:
        if self.ended_at is None:
            return None
        return (self.ended_at - self.started_at) * 1000

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def add_event(self, name: str, **attributes: Any) -> None:
        self.events.append(SpanEvent(name=name, at=time.time(), attributes=attributes))

    def finish(self, status: str = "ok") -> Span:
        if self.ended_at is None:
            self.ended_at = time.time()
            self.status = status
        return self

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_id": self.parent_id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": None
            if self.duration_ms is None
            else round(self.duration_ms, 3),
            "status": self.status,
            "attributes": dict(self.attributes),
            "events": [
                {"name": e.name, "at": e.at, "attributes": dict(e.attributes)}
                for e in self.events
            ],
        }
        return out


class Tracer:
    """In-process span collector with nested parent tracking."""

    def __init__(
        self, *, trace_id: str | None = None, max_spans: int | None = None
    ) -> None:
        if max_spans is not None and max_spans < 1:
            raise ValueError("max_spans must be >= 1 or None")
        self.trace_id = trace_id or uuid.uuid4().hex
        self.max_spans = max_spans
        self._spans: list[Span] = []
        # Context-local so concurrent asyncio tasks never steal each other's
        # parent span; a plain list on the tracer made task B a child of A.
        self._stack: contextvars.ContextVar[tuple[Span, ...]] = (
            contextvars.ContextVar(f"deepcode_tracer_stack_{id(self)}", default=())
        )

    @property
    def spans(self) -> tuple[Span, ...]:
        return tuple(self._spans)

    def start_span(self, name: str, **attributes: Any) -> Span:
        stack = self._stack.get()
        parent = stack[-1] if stack else None
        span = Span(
            name=name,
            trace_id=self.trace_id,
            parent_id=parent.span_id if parent else None,
            attributes=dict(attributes),
        )
        self._spans.append(span)
        self._stack.set((*stack, span))
        if self.max_spans is not None and len(self._spans) > self.max_spans:
            del self._spans[: len(self._spans) - self.max_spans]
        return span

    def end_span(self, span: Span, *, status: str = "ok") -> Span:
        span.finish(status)
        stack = list(self._stack.get())
        for index in range(len(stack) - 1, -1, -1):
            if stack[index] is span:
                del stack[index]
                break
        self._stack.set(tuple(stack))
        return span

    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[Span]:
        span = self.start_span(name, **attributes)
        try:
            yield span
        except BaseException:
            self.end_span(span, status="error")
            raise
        else:
            self.end_span(span, status="ok")

    def export_jsonl(
        self, path: str | Path, spans: "tuple[Span, ...] | list[Span] | None" = None
    ) -> Path:
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        selected = self._spans if spans is None else spans
        with target.open("w", encoding="utf-8", newline="\n") as stream:
            for span in selected:
                stream.write(json.dumps(span.to_dict(), ensure_ascii=False) + "\n")
        return target

    def clear(self) -> None:
        self._spans.clear()
        self._stack.set(())


@dataclass(frozen=True, slots=True)
class ErrorReport:
    exception_type: str
    message: str
    traceback: str = ""
    tags: Mapping[str, str] = field(default_factory=dict)
    extra: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exception_type": self.exception_type,
            "message": self.message,
            "traceback": self.traceback,
            "tags": dict(self.tags),
            "extra": dict(self.extra),
        }


@dataclass(frozen=True, slots=True)
class ReportDecision:
    reportable: bool
    reason: str
    fingerprint: str = ""


@runtime_checkable
class RemoteReportableDecider(Protocol):
    def decide(self, report: ErrorReport) -> ReportDecision: ...


class DefaultReportableDecider:
    """Opt-in, redacted, assertion-gated, deduplicated remote reporting."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        assertions: tuple[Callable[[ErrorReport], bool], ...] = (),
        redact: bool = True,
    ) -> None:
        self.enabled = enabled
        self.assertions = assertions
        self.redact = redact

    def decide(self, report: ErrorReport) -> ReportDecision:
        if not self.enabled:
            return ReportDecision(False, "remote reporting is disabled (opt-in)")
        for predicate in self.assertions:
            if not predicate(report):
                return ReportDecision(False, "blocked by funnel assertion")
        fingerprint = hashlib.sha256(
            f"{report.exception_type}\0{report.message}".encode()
        ).hexdigest()[:16]
        return ReportDecision(True, "reportable", fingerprint)


@dataclass(frozen=True, slots=True)
class FunnelResult:
    report: ErrorReport
    decision: ReportDecision
    delivered: bool = False


def _redact_report(report: ErrorReport) -> ErrorReport:
    def _clean(value: Any) -> Any:
        if isinstance(value, str):
            from deepcode_security.report_safety import redact_credentials

            return redact_credentials(value)[0]
        if isinstance(value, Mapping):
            return {k: _clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_clean(v) for v in value]
        return value

    return ErrorReport(
        exception_type=report.exception_type,
        message=_clean(report.message),
        traceback=_clean(report.traceback),
        tags={str(k): _clean(v) for k, v in report.tags.items()},
        extra={str(k): _clean(v) for k, v in report.extra.items()},
    )


class ErrorFunnel:
    """Redact → decide → dedupe → deliver (or drop with a reason)."""

    def __init__(
        self,
        decider: RemoteReportableDecider | None = None,
        *,
        sink: Callable[[ErrorReport], None] | None = None,
    ) -> None:
        self.decider = decider or DefaultReportableDecider()
        self.sink = sink
        self._seen: set[str] = set()
        self._decisions: list[tuple[ErrorReport, ReportDecision]] = []

    @property
    def decisions(self) -> tuple[tuple[ErrorReport, ReportDecision], ...]:
        return tuple(self._decisions)

    def report(
        self,
        exception: BaseException | ErrorReport,
        *,
        tags: Mapping[str, str] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> FunnelResult:
        if isinstance(exception, ErrorReport):
            report = exception
        else:
            import traceback as _tb

            report = ErrorReport(
                exception_type=type(exception).__name__,
                message=str(exception),
                traceback="".join(
                    _tb.format_exception(
                        type(exception), exception, exception.__traceback__
                    )
                ),
                tags=dict(tags or {}),
                extra=dict(extra or {}),
            )
        if isinstance(self.decider, DefaultReportableDecider) and self.decider.redact:
            report = _redact_report(report)
        decision = self.decider.decide(report)
        if decision.reportable and decision.fingerprint in self._seen:
            decision = ReportDecision(
                False, "duplicate fingerprint", decision.fingerprint
            )
        delivered = False
        if decision.reportable:
            if decision.fingerprint:
                self._seen.add(decision.fingerprint)
            if self.sink is not None:
                try:
                    self.sink(report)
                    delivered = True
                except Exception:  # noqa: BLE001 - delivery failure is not fatal
                    decision = ReportDecision(
                        False, "sink delivery failed", decision.fingerprint
                    )
        self._decisions.append((report, decision))
        return FunnelResult(report=report, decision=decision, delivered=delivered)


__all__ = [
    "DefaultReportableDecider",
    "ErrorFunnel",
    "ErrorReport",
    "FunnelResult",
    "RemoteReportableDecider",
    "ReportDecision",
    "Span",
    "SpanEvent",
    "Tracer",
]
