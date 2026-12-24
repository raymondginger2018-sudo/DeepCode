"""Unit tests for the opt-in OTLP metrics exporter."""

from __future__ import annotations

import json

import pytest

from core.observability import bus, otel


def test_config_is_disabled_without_an_endpoint():
    assert not otel.config_from_env({}).enabled
    assert not otel.config_from_env(
        {"OTEL_EXPORTER_OTLP_ENDPOINT": "   "}
    ).enabled


def test_sdk_disabled_overrides_a_configured_endpoint():
    config = otel.config_from_env(
        {
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318",
            "OTEL_SDK_DISABLED": "true",
        }
    )
    assert not config.enabled


def test_base_endpoint_gets_the_metrics_path():
    config = otel.config_from_env(
        {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318/"}
    )
    assert config.endpoint == "http://collector:4318/v1/metrics"

    explicit = otel.config_from_env(
        {"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://collector/custom"}
    )
    assert explicit.endpoint == "http://collector/custom"


def test_headers_and_interval_are_parsed():
    config = otel.config_from_env(
        {
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector",
            "OTEL_EXPORTER_OTLP_HEADERS": "X-Key=secret, x-team=infra ,bad",
            "OTEL_METRIC_EXPORT_INTERVAL": "1500",
            "OTEL_SERVICE_NAME": "deepcode-ci",
        }
    )
    assert config.headers == (("X-Key", "secret"), ("x-team", "infra"))
    assert config.export_interval_s == pytest.approx(1.5)
    assert config.service_name == "deepcode-ci"


def test_crlf_in_a_header_value_is_dropped():
    config = otel.config_from_env(
        {
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector",
            "OTEL_EXPORTER_OTLP_HEADERS": "ok=1,evil=x\r\nInjected: y",
        }
    )
    assert config.headers == (("ok", "1"),)


def test_aggregator_counts_calls_tokens_and_durations():
    agg = otel.MetricsAggregator(started_ns=1_000)
    agg.record_llm(
        provider="deepseek",
        model="deepseek-v4-flash",
        phase="chat",
        status="ok",
        usage={"prompt_tokens": 10, "completion_tokens": 5, "cached_tokens": 3},
        duration_ms=120,
    )
    agg.record_mcp(server="files", tool="read", status="ok", duration_ms=7)
    agg.record_mcp(server="files", tool="read", status="ok", duration_ms=8)

    values = {
        (name, attrs): (total, integer)
        for name, attrs, total, integer in agg.snapshot()
    }
    call_attrs = tuple(
        sorted(
            {
                "gen_ai.system": "deepseek",
                "gen_ai.request.model": "deepseek-v4-flash",
                "deepcode.status": "ok",
                "deepcode.phase": "chat",
            }.items()
        )
    )
    assert values[("deepcode.llm.calls", call_attrs)] == (1, True)
    token_attrs = tuple(
        sorted({**dict(call_attrs), "deepcode.token.type": "prompt"}.items())
    )
    assert values[("deepcode.llm.tokens", token_attrs)] == (10, True)
    assert values[("deepcode.llm.duration", call_attrs)] == (120.0, False)
    mcp_attrs = tuple(
        sorted(
            {
                "deepcode.mcp.server": "files",
                "deepcode.mcp.tool": "read",
                "deepcode.status": "ok",
            }.items()
        )
    )
    assert values[("deepcode.mcp.calls", mcp_attrs)] == (2, True)
    assert values[("deepcode.mcp.duration", mcp_attrs)] == (15.0, False)


def test_payload_uses_cumulative_otlp_json_shape():
    config = otel.OtelConfig(
        endpoint="http://collector/v1/metrics",
        service_name="deepcode-ci",
        service_version="9.9.9",
        resource=(("deployment.environment", "test"),),
    )
    agg = otel.MetricsAggregator(started_ns=111)
    agg.record_llm(provider="p", model="m", usage={"prompt_tokens": 2}, duration_ms=9)

    payload = otel.build_otlp_payload(agg, config, now_ns=222)
    resource = payload["resourceMetrics"][0]["resource"]["attributes"]
    attrs = {item["key"]: item["value"]["stringValue"] for item in resource}
    assert attrs["service.name"] == "deepcode-ci"
    assert attrs["service.version"] == "9.9.9"
    assert attrs["deployment.environment"] == "test"

    scope = payload["resourceMetrics"][0]["scopeMetrics"][0]
    assert scope["scope"]["name"] == "deepcode.observability"
    metrics = {metric["name"]: metric for metric in scope["metrics"]}
    assert set(metrics) == {
        "deepcode.llm.calls",
        "deepcode.llm.tokens",
        "deepcode.llm.duration",
    }
    call_sum = metrics["deepcode.llm.calls"]["sum"]
    assert call_sum["aggregationTemporality"] == 2
    assert call_sum["isMonotonic"] is True
    point = call_sum["dataPoints"][0]
    assert point["asInt"] == "1"
    assert point["startTimeUnixNano"] == "111"
    assert point["timeUnixNano"] == "222"
    duration_point = metrics["deepcode.llm.duration"]["sum"]["dataPoints"][0]
    assert duration_point["asDouble"] == 9.0


def test_flush_posts_only_metrics_with_the_configured_headers():
    captured: dict[str, object] = {}

    def sender(request, timeout):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["headers"] = dict(request.header_items())
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return 204

    exporter = otel.OtelExporter(
        otel.OtelConfig(
            endpoint="http://collector/v1/metrics",
            headers=(("X-Key", "secret"),),
            timeout_s=2.5,
        ),
        sender=sender,
        now_ns=lambda: 42,
    )
    exporter.aggregator.record_llm(
        provider="p", model="m", usage={"prompt_tokens": 1}, duration_ms=3
    )

    assert exporter.flush_once() is True
    assert captured["url"] == "http://collector/v1/metrics"
    assert captured["timeout"] == 2.5
    headers = {key.lower(): value for key, value in captured["headers"].items()}
    assert headers["content-type"] == "application/json"
    assert headers["x-key"] == "secret"
    body = json.dumps(captured["body"])
    assert "prompt_tokens" not in body
    assert "deepcode.llm.tokens" in body


def test_delivery_errors_never_escape():
    def sender(request, timeout):
        raise OSError("collector down")

    exporter = otel.OtelExporter(
        otel.OtelConfig(endpoint="http://collector/v1/metrics"),
        sender=sender,
    )
    exporter.aggregator.record_mcp(server="s", tool="t")
    assert exporter.flush_once() is False


def test_disabled_exporter_starts_no_thread_and_flushes_trivially():
    exporter = otel.OtelExporter(otel.OtelConfig())
    exporter.record_llm(provider="p", model="m")
    assert exporter._thread is None
    assert exporter.flush_once() is True


def test_bus_forwards_records_to_the_metric_hooks(monkeypatch, tmp_path):
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        bus, "record_llm_metric", lambda **kwargs: calls.append(("llm", kwargs))
    )
    monkeypatch.setattr(
        bus, "record_mcp_metric", lambda **kwargs: calls.append(("mcp", kwargs))
    )
    monkeypatch.setattr(
        bus, "_resolve_channel_path", lambda *args, **kwargs: tmp_path / "log.jsonl"
    )

    bus.log_llm_call(
        provider="deepseek",
        model="deepseek-v4-flash",
        phase="chat",
        status="retry",
        usage={"prompt_tokens": 4},
        duration_ms=11,
    )
    bus.log_mcp_call(server="files", tool="read", status="ok", duration_ms=2)

    assert calls[0] == (
        "llm",
        {
            "provider": "deepseek",
            "model": "deepseek-v4-flash",
            "phase": "chat",
            "status": "retry",
            "usage": {"prompt_tokens": 4},
            "duration_ms": 11,
        },
    )
    assert calls[1] == (
        "mcp",
        {"server": "files", "tool": "read", "status": "ok", "duration_ms": 2},
    )
