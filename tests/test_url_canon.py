"""Canonical URL form and the repeat-lookup guard it feeds.

Anchors the 2026-12-01 egress audit: the repeat guard hashed the raw URL, so
reordering a query string produced a "new" lookup and the three-strike bound
was bypassable with ``?a=1&b=2`` → ``?b=2&a=1``. One canonical form is now
shared by the guard (identity) and the new audit line (shape only).
"""

from __future__ import annotations

from core.agent_runtime.runtime import (
    _MAX_REPEAT_EXTERNAL_LOOKUPS,
    external_lookup_signature,
    repeated_external_lookup_error,
)
from core.network.url_canon import canonical_url, query_shape, url_fingerprint


def test_canonical_lowercases_scheme_and_host():
    assert canonical_url("HTTPS://Example.COM/Path") == "https://example.com/Path"


def test_default_port_is_dropped():
    assert canonical_url("https://example.com:443/x") == "https://example.com/x"
    assert canonical_url("http://example.com:80/x") == "http://example.com/x"


def test_non_default_port_is_kept():
    assert canonical_url("https://example.com:8443/x") == "https://example.com:8443/x"


def test_query_order_is_normalized():
    a = canonical_url("https://e.com/s?b=2&a=1")
    b = canonical_url("https://e.com/s?a=1&b=2")
    assert a == b


def test_fragment_is_dropped():
    assert canonical_url("https://e.com/x#frag") == "https://e.com/x"


def test_empty_path_becomes_slash():
    assert canonical_url("https://e.com") == "https://e.com/"


def test_userinfo_is_preserved_for_rejection_downstream():
    assert canonical_url("https://u:p@e.com/x") == "https://u:p@e.com/x"


def test_unparsable_value_is_returned_trimmed():
    assert canonical_url("  not a url  ") == "not a url"
    assert canonical_url("") == ""


def test_fingerprint_ignores_query_order_and_fragment():
    assert url_fingerprint("https://e.com/s?a=1&b=2#top") == url_fingerprint(
        "https://e.com/s?b=2&a=1"
    )


def test_repeat_guard_blocks_query_reordering():
    seen: dict[str, int] = {}
    variants = [
        "https://e.com/search?a=1&b=2",
        "https://e.com/search?b=2&a=1",
        "https://e.com/search?a=1&b=2#section",
    ]
    results = [
        repeated_external_lookup_error("web_fetch", {"url": url}, seen)
        for url in variants
    ]
    assert results[: _MAX_REPEAT_EXTERNAL_LOOKUPS] == [None] * _MAX_REPEAT_EXTERNAL_LOOKUPS
    assert "repeated external lookup" in (results[-1] or "")


def test_guard_still_allows_different_urls():
    seen: dict[str, int] = {}
    assert repeated_external_lookup_error(
        "web_fetch", {"url": "https://e.com/a"}, seen
    ) is None
    assert repeated_external_lookup_error(
        "web_fetch", {"url": "https://e.com/b"}, seen
    ) is None


def test_other_tools_have_no_guard_signature():
    assert external_lookup_signature("bash", {"command": "curl x"}) is None


def test_query_shape_reports_length_and_entropy_not_values():
    length, entropy = query_shape("https://e.com/x?token=aaaaaaaaaaaa")
    assert length == len("token=aaaaaaaaaaaa")
    assert entropy >= 0


def test_query_shape_empty():
    assert query_shape("https://e.com/x") == (0, 0.0)
