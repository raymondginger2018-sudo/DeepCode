"""Canonical URL form shared by repeat guards, logs, and egress policy.

Why this exists: the repeat guard hashed the raw URL string, so
``?a=1&b=2`` and ``?b=2&a=1`` were two different lookups and the "same URL
three times" bound could be bypassed by reordering a query.  Logging had the
mirror-image problem: it stripped the whole query, so an exfiltrated payload
riding in ``?d=...`` was invisible.

One canonical form, used by every consumer, keeps those two views consistent.
This is **not** a security boundary — ``safe_http.validate_public_url`` still
does scheme/port/IP/domain checks.  Canonicalization must never raise: a value
it cannot parse is returned trimmed, because callers run it on untrusted input
and a crash here would surface as a tool failure rather than a policy decision.
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}


def canonical_url(url: str) -> str:
    """Return a stable form: case-folded scheme/host, no default port, sorted query.

    * scheme and host are lower-cased (hosts are case-insensitive);
    * port 80/443 for its own scheme is dropped;
    * empty path becomes ``/``;
    * query pairs are sorted by name then value, blanks preserved;
    * fragment is dropped (never reaches a server);
    * userinfo is preserved verbatim so callers can still reject it.

    Returns the trimmed original when the value cannot be parsed.
    """
    if not isinstance(url, str):
        return ""
    value = url.strip()
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    if not scheme or not host:
        return value
    try:
        port = parsed.port
    except ValueError:
        return value
    netloc = host
    if ":" in host:  # IPv6 literal
        netloc = f"[{host}]"
    if parsed.username is not None or parsed.password is not None:
        userinfo = parsed.username or ""
        if parsed.password is not None:
            userinfo += f":{parsed.password}"
        netloc = f"{userinfo}@{netloc}"
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        netloc = f"{netloc}:{port}"
    path = parsed.path or "/"
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    query = urlencode(sorted(pairs), doseq=True) if pairs else ""
    return urlunsplit((scheme, netloc, path, query, ""))


def url_fingerprint(url: str) -> str:
    """sha256 of the canonical form — the identity used by repeat guards."""
    return hashlib.sha256(canonical_url(url).encode("utf-8", "replace")).hexdigest()


def query_shape(url: str) -> tuple[int, float]:
    """(length, Shannon entropy) of the query string, without exposing values.

    Logging the query itself would leak the very payload we are trying to
    detect. High entropy over a long query is the cheap signal for "this looks
    like encoded data", and it is safe to record.
    """
    try:
        query = urlsplit(url).query
    except ValueError:
        return 0, 0.0
    if not query:
        return 0, 0.0
    counts = Counter(query)
    total = len(query)
    entropy = -sum((n / total) * math.log2(n / total) for n in counts.values())
    return total, round(entropy, 3)


__all__ = ["canonical_url", "query_shape", "url_fingerprint"]
