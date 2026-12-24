"""Tests for input adapters and differential response ranking."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.extension_api import (
    AdapterError,
    ParsedArtifact,
    RankingAlgorithm,
    ResponseSample,
    ResponseVariationsAnalyzer,
    available_formats,
    parse_artifact,
    rank_responses,
    register_adapter,
)


def _openapi_doc() -> dict:
    return {
        "openapi": "3.0.1",
        "info": {"title": "Shop API", "version": "1.0"},
        "servers": [{"url": "https://shop.example"}],
        "security": [{"apiKey": []}],
        "paths": {
            "/items/{id}": {
                "parameters": [{"name": "id"}],
                "get": {
                    "operationId": "getItem",
                    "summary": "Fetch one item",
                    "parameters": [{"name": "expand"}],
                },
                "post": {
                    "operationId": "updateItem",
                    "security": [{"bearerAuth": []}],
                },
            },
            "/health": {"get": {"operationId": "health"}},
        },
    }


def test_openapi_adapter_extracts_endpoints_and_auth():
    parsed = parse_artifact(_openapi_doc())
    assert parsed.format == "openapi"
    assert parsed.title == "Shop API"
    by_op = {ep.operation_id: ep for ep in parsed.endpoints}
    assert set(by_op) == {"getItem", "updateItem", "health"}
    get_item = by_op["getItem"]
    assert (get_item.method, get_item.path) == ("GET", "/items/{id}")
    assert get_item.base_url == "https://shop.example"
    assert get_item.params == ("id", "expand")
    assert get_item.auth == ("apiKey",)
    assert get_item.metadata["summary"] == "Fetch one item"
    assert by_op["updateItem"].auth == ("bearerAuth",)
    assert by_op["health"].params == ()


def test_postman_adapter_walks_nested_folders():
    collection = {
        "info": {
            "name": "My Collection",
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
        },
        "item": [
            {
                "name": "Users",
                "item": [
                    {
                        "name": "List users",
                        "request": {
                            "method": "GET",
                            "url": {
                                "raw": "https://api.example/users?limit=10",
                                "query": [{"key": "limit"}, {"key": "offset"}],
                            },
                            "header": [{"key": "Authorization", "value": "x"}],
                        },
                    },
                    {
                        "name": "Create user",
                        "request": {
                            "method": "post",
                            "url": "https://api.example/users",
                            "auth": {"type": "bearer"},
                        },
                    },
                ],
            }
        ],
    }
    parsed = parse_artifact(collection)
    assert parsed.format == "postman"
    assert parsed.title == "My Collection"
    assert len(parsed.endpoints) == 2
    listed, created = parsed.endpoints
    assert listed.method == "GET" and listed.path == "/users"
    assert listed.params == ("limit", "offset")
    assert "authorization" in listed.auth
    assert created.method == "POST" and created.auth == ("bearer",)


def test_har_adapter():
    har = {
        "log": {
            "creator": {"name": "Fiddler"},
            "entries": [
                {
                    "request": {
                        "method": "POST",
                        "url": "https://app.example/login?next=%2Fhome",
                        "headers": [{"name": "Cookie", "value": "sid=1"}],
                    },
                    "response": {"status": 200},
                }
            ],
        }
    }
    parsed = parse_artifact(json.dumps(har).encode("utf-8"))
    assert parsed.format == "har"
    assert parsed.title == "Fiddler"
    endpoint = parsed.endpoints[0]
    assert endpoint.method == "POST"
    assert endpoint.path == "/login"
    assert endpoint.base_url == "https://app.example"
    assert endpoint.params == ("next",)
    assert endpoint.auth == ("cookie",)
    assert endpoint.metadata["status"] == 200


def test_burp_xml_adapter_and_doctype_refusal():
    xml = """<?xml version="1.0"?>
    <items burpVersion="2026.12.4">
      <item>
        <url>https://target.example/admin?debug=1</url>
        <host>target.example</host>
        <path>/admin?debug=1</path>
        <method>GET</method>
        <status>403</status>
        <request><headers><item><name>Cookie</name><value>sid=abc</value></item></headers></request>
      </item>
    </items>"""
    parsed = parse_artifact(xml)
    assert parsed.format == "burp_xml"
    endpoint = parsed.endpoints[0]
    assert endpoint.path == "/admin"
    assert endpoint.params == ("debug",)
    assert endpoint.auth == ("cookie",)
    assert endpoint.metadata["status"] == "403"

    evil = (
        '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///c:/windows/win.ini">]>'
        "<items><item><url>https://x/&e;</url></item></items>"
    )
    with pytest.raises(AdapterError, match="DOCTYPE"):
        parse_artifact(evil)


def test_adapter_registry_and_errors():
    assert {"openapi", "postman", "har", "burp_xml"} <= set(available_formats())

    def parse_plain(content: str) -> ParsedArtifact:
        from core.extension_api.adapters import EndpointSpec

        return ParsedArtifact(
            format="plain",
            title="plain",
            endpoints=(
                EndpointSpec(method="GET", path=str(content).strip(), source="plain"),
            ),
        )

    handle = register_adapter("plain", parse_plain)
    assert "plain" in available_formats()
    assert parse_artifact("/hello", fmt="plain").endpoints[0].path == "/hello"
    handle.deregister()
    assert "plain" not in available_formats()
    with pytest.raises(AdapterError):
        parse_artifact("{}")
    with pytest.raises(AdapterError):
        parse_artifact("not json or xml")
    with pytest.raises(AdapterError):
        parse_artifact("{}", fmt="nope")


# ---------------------------------------------------------------------------
# response ranking
# ---------------------------------------------------------------------------


def test_variations_analyzer_scores_status_and_keyword_changes():
    analyzer = ResponseVariationsAnalyzer(keywords=["error", "admin"])
    analyzer.add(ResponseSample(body="hello world", status_code=200, label="base"))
    analyzer.add(ResponseSample(body="hello world", status_code=200, label="same"))
    analyzer.add(
        ResponseSample(body="admin error error", status_code=500, label="diff")
    )
    results = analyzer.analyze()
    assert len(results) == 3
    base = results[0]
    same = results[1]
    diff = results[2]
    assert same.score < base.score or same.score == base.score  # no new signal
    assert diff.status_changed is True
    assert diff.score > base.score
    assert diff.keyword_deltas == {"error": 2, "admin": 1}
    assert diff.body_changed is True


def test_rank_responses_orders_by_algorithm():
    responses = [
        {"body": "ok", "status": 200, "label": "base"},
        {"body": "ok", "status": 200, "label": "same"},
        {"body": "error " * 20, "status": 500, "label": "loud"},
    ]
    ranked = rank_responses(responses, keywords=["error"], top_k=2)
    assert len(ranked) == 2
    assert ranked[0].label == "loud"
    assert ranked[0].variation.status_changed is True

    by_length = rank_responses(
        responses, algorithm=RankingAlgorithm.LENGTH_DELTA, top_k=1
    )
    assert by_length[0].label == "loud"

    status_first = rank_responses(
        responses, algorithm=RankingAlgorithm.STATUS_CHANGE_FIRST
    )
    assert status_first[0].label == "loud"
    assert {r.label for r in status_first} == {"base", "same", "loud"}

    plain = rank_responses(["aaa", "bbb"])
    assert len(plain) == 2
    assert rank_responses([]) == []
