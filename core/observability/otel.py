"""Opt-in OTLP/HTTP JSON metrics export for DeepCode.

Local JSONL logs remain the source of truth. This module only adds a
*metrics* path for operators who run an OpenTelemetry collector. It never
sends prompts, responses, tool arguments, results, or command output — only
counters and durations plus the provider/model/server/tool names already
present on each record. Those previews are explicitly kept out of the
network path in :mod:`core.observability.bus`.

Disabled unless an OTLP endpoint is configured:

* ``OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`` — full metrics URL
* ``OTEL_EXPORTER_OTLP_ENDPOINT`` — base URL; ``/v1/metrics`` is appended
* ``OTEL_EXPORTER_OTLP_HEADERS`` — ``key=value,key2=value2``
* ``OTEL_SERVICE_NAME`` — default ``deepcode``
* ``OTEL_SERVICE_VERSION`` — default is the package version
* ``OTEL_RESOURCE_ATTRIBUTES`` — extra ``key=value`` resource attributes
* ``OTEL_METRIC_EXPORT_INTERVAL`` — milliseconds, default ``60000``
* ``OTEL_SDK_DISABLED`` — ``true`` forces the exporter off

The exporter batches in-process counters and posts them with cumulative
temporality. A failed export is logged at debug level and discarded; metrics
must never break a model call or a tool call.
"""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from loguru import logger

from core.version import __version__

__all__ = [
    "MetricsAggregator",
    "OtelConfig",
    "OtelExporter",
    "build_otlp_payload",
    "config_from_env",
    "get_exporter",
    "record_llm_metric",
    "record_mcp_metric",
    "reset_for_tests",
]

_DEFAULT_INTERVAL_MS = 60_000
_DEFAULT_TIMEOUT_S = 5.0
_SCOPE_NAME = "deepcode.observability"

_METRIC_META: dict[str, tuple[str, str, bool]] = {
    # name: (unit, description, is_integer)
    "deepcode.llm.calls": (
        "{call}",
        "Completed LLM calls by provider, model, phase and status.",
        True,
    ),
    "deepcode.llm.tokens": (
        "{token}",
        "Tokens reported by the provider, split by token type.",
        True,
    ),
    "deepcode.llm.duration": (
        "ms",
        "Summed LLM call duration by provider, model, phase and status.",
        False,
    ),
    "deepcode.mcp.calls": (
        "{call}",
        "MCP tool calls by server, tool and status.",
        True,
    ),
    "deepcode.mcp.duration": (
        "ms",
        "Summed MCP tool call duration by server, tool and status.",
        False,
    ),
}


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "on", "yes"}


def _parse_pairs(raw: str | None) -> tuple[tuple[str, str], ...]:
    """Parse ``key=value,key2=value2`` into a tuple of pairs.

    Header values containing CR/LF are dropped: they are never legitimate
    here and would otherwise be a header-injection vector.
    """
    pairs: list[tuple[str, str]] = []
    for item in (raw or "").split(","):
        key, sep, value = item.partition("=")
        key = key.strip()
        value = value.strip()
        if not sep or not key or "\r" in value or "\n" in value:
            continue
        pairs.append((key, value))
    return tuple(pairs)


def _metrics_endpoint(env: Mapping[str, str]) -> str | None:
    explicit = env.get("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "").strip()
    if explicit:
        return explicit
    base = env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if not base:
        return None
    # The OTLP spec appends the signal path when the base URL has no path.
    if not urlsplit(base).path or urlsplit(base).path == "/":
        return base.rstrip("/") + "/v1/metrics"
    return base


@dataclass(frozen=True)
class OtelConfig:
    """Resolved exporter settings. ``endpoint=None`` means disabled."""

    endpoint: str | None = None
    headers: tuple[tuple[str, str], ...] = ()
    service_name: str = "deepcode"
    service_version: str = __version__
    export_interval_s: float = _DEFAULT_INTERVAL_MS / 1000
    timeout_s: float = _DEFAULT_TIMEOUT_S
    resource: tuple[tuple[str, str], ...] = ()

    @property
    def enabled(self) -> bool:
        return bool(self.endpoint)


def config_from_env(env: Mapping[str, str] | None = None) -> OtelConfig:
    source = os.environ if env is None else env
    if _truthy(source.get("OTEL_SDK_DISABLED")):
        return OtelConfig(endpoint=None)
    endpoint = _metrics_endpoint(source)
    if not endpoint:
        return OtelConfig(endpoint=None)

    try:
        interval_ms = int(source.get("OTEL_METRIC_EXPORT_INTERVAL", "") or 0)
    except ValueError:
        interval_ms = 0
    interval_s = interval_ms / 1000 if interval_ms > 0 else _DEFAULT_INTERVAL_MS / 1000

    try:
        timeout_s = float(source.get("DEEPCODE_OTEL_TIMEOUT_S", "") or 0)
    except ValueError:
        timeout_s = 0.0
    if timeout_s <= 0:
        timeout_s = _DEFAULT_TIMEOUT_S

    resource = _parse_pairs(source.get("OTEL_RESOURCE_ATTRIBUTES"))
    service_name = source.get("OTEL_SERVICE_NAME", "").strip() or "deepcode"
    service_version = (
        source.get("OTEL_SERVICE_VERSION", "").strip() or __version__
    )
    return OtelConfig(
        endpoint=endpoint,
        headers=_parse_pairs(source.get("OTEL_EXPORTER_OTLP_HEADERS")),
        service_name=service_name,
        service_version=service_version,
        export_interval_s=interval_s,
        timeout_s=timeout_s,
        resource=resource,
    )


class MetricsAggregator:
    """Thread-safe cumulative counters keyed by metric + attributes.

    Values are never reset: the payload uses cumulative temporality, so each
    export carries the running total since ``started_ns``.
    """

    def __init__(self, started_ns: int | None = None) -> None:
        self.started_ns = time.time_ns() if started_ns is None else started_ns
        self._lock = threading.Lock()
        self._values: dict[
            tuple[str, tuple[tuple[str, str], ...]], tuple[float, bool]
        ] = {}

    def add(
        self,
        name: str,
        value: float,
        attributes: Mapping[str, Any] | None = None,
        *,
        integer: bool = True,
    ) -> None:
        if value <= 0:
            return
        attrs = tuple(
            sorted(
                (str(key), str(val))
                for key, val in (attributes or {}).items()
                if val is not None and str(val) != ""
            )
        )
        key = (name, attrs)
        with self._lock:
            total, was_integer = self._values.get(key, (0.0, integer))
            self._values[key] = (total + value, was_integer and integer)

    def snapshot(self) -> list[tuple[str, tuple[tuple[str, str], ...], float, bool]]:
        with self._lock:
            items = [
                (name, attrs, total, integer)
                for (name, attrs), (total, integer) in self._values.items()
            ]
        return sorted(items, key=lambda item: (item[0], item[1]))

    def record_llm(
        self,
        *,
        provider: str,
        model: str,
        phase: str | None = None,
        status: str = "ok",
        usage: Mapping[str, int] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        base = {
            "gen_ai.system": provider,
            "gen_ai.request.model": model,
            "deepcode.status": status,
        }
        if phase:
            base["deepcode.phase"] = phase
        self.add("deepcode.llm.calls", 1, base)
        for token_type in ("prompt", "completion", "cached"):
            amount = int((usage or {}).get(f"{token_type}_tokens") or 0)
            if amount > 0:
                self.add(
                    "deepcode.llm.tokens",
                    amount,
                    {**base, "deepcode.token.type": token_type},
                )
        if duration_ms is not None and duration_ms >= 0:
            self.add(
                "deepcode.llm.duration",
                float(duration_ms),
                base,
                integer=False,
            )

    def record_mcp(
        self,
        *,
        server: str,
        tool: str,
        status: str = "ok",
        duration_ms: int | None = None,
    ) -> None:
        base = {
            "deepcode.mcp.server": server,
            "deepcode.mcp.tool": tool,
            "deepcode.status": status,
        }
        self.add("deepcode.mcp.calls", 1, base)
        if duration_ms is not None and duration_ms >= 0:
            self.add(
                "deepcode.mcp.duration",
                float(duration_ms),
                base,
                integer=False,
            )


def _string_attribute(key: str, value: str) -> dict[str, Any]:
    return {"key": key, "value": {"stringValue": value}}


def build_otlp_payload(
    aggregator: MetricsAggregator,
    config: OtelConfig,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Render the aggregator as an OTLP/JSON ``ExportMetricsServiceRequest``."""
    now = time.time_ns() if now_ns is None else now_ns
    resource_attrs: dict[str, str] = dict(config.resource)
    # OTEL_SERVICE_NAME wins over a service.name in OTEL_RESOURCE_ATTRIBUTES.
    resource_attrs["service.name"] = config.service_name
    resource_attrs.setdefault("service.version", config.service_version)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for name, attrs, total, integer in aggregator.snapshot():
        point: dict[str, Any] = {
            "attributes": [_string_attribute(key, val) for key, val in attrs],
            "startTimeUnixNano": str(aggregator.started_ns),
            "timeUnixNano": str(now),
        }
        if integer:
            point["asInt"] = str(int(total))
        else:
            point["asDouble"] = float(total)
        grouped.setdefault(name, []).append(point)

    metrics: list[dict[str, Any]] = []
    for name in sorted(grouped):
        unit, description, _integer = _METRIC_META.get(name, ("", "", True))
        metrics.append(
            {
                "name": name,
                "unit": unit,
                "description": description,
                "sum": {
                    "aggregationTemporality": 2,  # CUMULATIVE
                    "isMonotonic": True,
                    "dataPoints": grouped[name],
                },
            }
        )

    return {
        "resourceMetrics": [
            {
                "resource": {
                    "attributes": [
                        _string_attribute(key, resource_attrs[key])
                        for key in sorted(resource_attrs)
                    ]
                },
                "scopeMetrics": [
                    {
                        "scope": {
                            "name": _SCOPE_NAME,
                            "version": config.service_version,
                        },
                        "metrics": metrics,
                    }
                ],
            }
        ]
    }


Sender = Callable[[urllib.request.Request, float], int]


def _default_sender(request: urllib.request.Request, timeout: float) -> int:
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return int(response.status)


class OtelExporter:
    """Metric aggregation plus a background flusher.

    The background thread starts on the first record, so a disabled exporter
    costs nothing. ``flush_once`` is synchronous and sender-injectable for
    tests.
    """

    def __init__(
        self,
        config: OtelConfig,
        *,
        aggregator: MetricsAggregator | None = None,
        sender: Sender | None = None,
        now_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self.config = config
        self.aggregator = aggregator or MetricsAggregator()
        self._sender = sender or _default_sender
        self._now = now_ns
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._flush_lock = threading.Lock()
        self._thread_lock = threading.Lock()
        self._registered = False

    def record_llm(self, **kwargs: Any) -> None:
        if not self.config.enabled:
            return
        self.aggregator.record_llm(**kwargs)
        self._ensure_thread()

    def record_mcp(self, **kwargs: Any) -> None:
        if not self.config.enabled:
            return
        self.aggregator.record_mcp(**kwargs)
        self._ensure_thread()

    def flush_once(self) -> bool:
        """Export one cumulative batch. Returns ``False`` on delivery failure."""
        endpoint = self.config.endpoint
        if not endpoint:
            return True
        payload = build_otlp_payload(self.aggregator, self.config, self._now())
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            **{key: value for key, value in self.config.headers},
        }
        request = urllib.request.Request(
            endpoint, data=body, headers=headers, method="POST"
        )
        with self._flush_lock:
            try:
                status = self._sender(request, self.config.timeout_s)
            except Exception as exc:  # noqa: BLE001 - telemetry is best effort
                logger.debug("OTLP metrics export failed: {}", type(exc).__name__)
                return False
        if not 200 <= status < 300:
            logger.debug("OTLP metrics export returned HTTP {}", status)
            return False
        return True

    def _ensure_thread(self) -> None:
        with self._thread_lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(
                target=self._run, name="otel-metrics", daemon=True
            )
            self._thread.start()
            if not self._registered:
                atexit.register(self.stop)
                self._registered = True

    def _run(self) -> None:
        interval = max(0.05, float(self.config.export_interval_s))
        while not self._stop.wait(interval):
            self.flush_once()

    def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._stop.set()
        thread.join(timeout=max(1.0, float(self.config.timeout_s)))
        self._thread = None
        self.flush_once()


_SINGLETON_LOCK = threading.Lock()
_EXPORTER: OtelExporter | None = None
_INITIALIZED = False


def get_exporter() -> OtelExporter:
    """Return the process-wide exporter, resolving env on first use."""
    global _EXPORTER, _INITIALIZED
    if not _INITIALIZED:
        with _SINGLETON_LOCK:
            if not _INITIALIZED:
                _EXPORTER = OtelExporter(config_from_env())
                _INITIALIZED = True
    assert _EXPORTER is not None
    return _EXPORTER


def record_llm_metric(**kwargs: Any) -> None:
    """Best-effort LLM metric. Never raises into the logging path."""
    try:
        get_exporter().record_llm(**kwargs)
    except Exception as exc:  # noqa: BLE001 - telemetry must not break callers
        logger.debug("LLM metric hook failed: {}", type(exc).__name__)


def record_mcp_metric(**kwargs: Any) -> None:
    """Best-effort MCP metric. Never raises into the logging path."""
    try:
        get_exporter().record_mcp(**kwargs)
    except Exception as exc:  # noqa: BLE001 - telemetry must not break callers
        logger.debug("MCP metric hook failed: {}", type(exc).__name__)


def reset_for_tests(exporter: OtelExporter | None = None) -> None:
    """Replace the singleton (tests only). ``None`` re-reads the environment."""
    global _EXPORTER, _INITIALIZED
    with _SINGLETON_LOCK:
        old, _EXPORTER = _EXPORTER, exporter
        _INITIALIZED = exporter is not None
    if old is not None and exporter is None:
        old.stop()
