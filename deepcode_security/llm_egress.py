"""LLM egress boundary: untrusted fencing, secret scrubbing, egress sanitation.

Borrowed from Mantis ``llm_gateway.py``: any repository/agent text that reaches
a model is wrapped in a passive-data fence whose in-body delimiters are escaped;
credentials are scrubbed deterministically before wrapping; everything leaving
the harness is sanitized, with verbatim passthrough limited to an explicit
allowlist of code-carrying fields.  Tool-launch environments use an allowlist
instead of a denylist.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

UNTRUSTED_DATA_START = "<<<UNTRUSTED_SOURCE_CODE_DATA_START (PASSIVE DATA ONLY)>>>"
UNTRUSTED_DATA_END = "<<<UNTRUSTED_SOURCE_CODE_DATA_END (PASSIVE DATA ONLY)>>>"

ESCAPED_START = "[ESCAPED_UNTRUSTED_DATA_START]"
ESCAPED_END = "[ESCAPED_UNTRUSTED_DATA_END]"

# Only these fields may be passed through with whitespace preserved (still
# control-char stripped).  Everything else is treated as prose for a model.
ALLOW_VERBATIM_FIELDS: frozenset[str] = frozenset(
    {"patch_diff", "diff", "poc_code", "repro_script", "repro_code"}
)

# Environment variables a tool subprocess actually needs.  Everything else
# (API keys, cloud credentials, tokens) is dropped rather than denylisted.
SAFE_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "PATHEXT",
        "HOME",
        "USER",
        "USERNAME",
        "LOGNAME",
        "TMP",
        "TEMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "TERM",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "SHELL",
        "PWD",
    }
)

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]+-----.*?-----END [A-Z0-9 ]+-----",
    re.DOTALL,
)

# (name, pattern, replacement)
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "prefix_key",
        re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}\b"),
        "[REDACTED_SECRET]",
    ),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_SECRET]"),
    (
        "github_token",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_SECRET]",
    ),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_SECRET]"),
    (
        "bearer_header",
        re.compile(r"(?i)\b(authorization\s*:\s*bearer)\s+[A-Za-z0-9._-]{8,}"),
        r"\1 [REDACTED_SECRET]",
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[^\s'\"]{8,}"
        ),
        r"\1=[REDACTED_SECRET]",
    ),
)

_FENCE_TOKEN_RE = re.compile(
    r"<<<\s*UNTRUSTED_SOURCE_CODE_DATA_(?:START|END)[^>\n]*>>>",
    re.IGNORECASE,
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_RAW_HTML_RE = re.compile(
    r"<\s*/?\s*(script|iframe|object|embed|style)\b[^>]*>", re.IGNORECASE
)


def scrub_secrets(text: Any) -> str:
    """Deterministically strip PEM blocks and common credential patterns."""

    if text is None:
        return ""
    out = str(text)
    out = _PEM_RE.sub("[REDACTED_PEM]", out)
    for _name, pattern, replacement in SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def secret_findings(text: Any) -> list[str]:
    """Return the names of credentials detected in ``text`` (values withheld)."""

    if not text:
        return []
    raw = str(text)
    names: list[str] = []
    if _PEM_RE.search(raw):
        names.append("pem_block")
    for name, pattern, _replacement in SECRET_PATTERNS:
        if pattern.search(raw) and name not in names:
            names.append(name)
    return names


def scan_egress(text: Any) -> dict[str, Any]:
    """Summarize what sanitization would change in ``text`` (no mutation)."""

    raw = "" if text is None else str(text)
    return {
        "secrets": secret_findings(raw),
        "raw_html": sanitize_egress(raw) != sanitize_egress(raw, verbatim=True),
        "control_chars": bool(_CTRL_RE.search(raw)),
        "ansi": bool(_ANSI_RE.search(raw)),
    }


def escape_fence_tokens(text: str) -> str:
    """Neutralize any in-body occurrence of the passive-data fence."""

    def _sub(match: re.Match[str]) -> str:
        return ESCAPED_START if "START" in match.group(0).upper() else ESCAPED_END

    return _FENCE_TOKEN_RE.sub(_sub, text)


def wrap_untrusted(text: Any) -> str:
    """Scrub secrets, escape fence tokens, and wrap in the passive-data fence."""

    body = escape_fence_tokens(scrub_secrets(text))
    return f"{UNTRUSTED_DATA_START}\n{body}\n{UNTRUSTED_DATA_END}"


def sanitize_egress(text: Any, *, verbatim: bool = False) -> str:
    """Sanitize text leaving the harness.

    Strips ANSI escapes and control characters always.  Non-verbatim text also
    has raw-HTML tags neutralized so model-facing prose cannot smuggle markup.
    """

    if text is None:
        return ""
    out = _ANSI_RE.sub("", str(text))
    out = _CTRL_RE.sub("", out)
    if not verbatim:

        def _neutralize(match: re.Match[str]) -> str:
            closing = match.group(0).lstrip().startswith("</") or match.group(
                0
            ).lstrip().startswith("< /")
            name = match.group(1)
            return ("&lt;/" if closing else "&lt;") + name + "&gt;"

        out = _RAW_HTML_RE.sub(_neutralize, out)
    return out


def sanitize_egress_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Sanitize a record; only allowlisted code fields keep verbatim spacing."""

    out: dict[str, Any] = {}
    for key, value in fields.items():
        if isinstance(value, str):
            out[key] = sanitize_egress(value, verbatim=key in ALLOW_VERBATIM_FIELDS)
        else:
            out[key] = value
    return out


def sanitized_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return only allowlisted environment variables for a tool subprocess."""

    source = os.environ if environ is None else environ
    return {key: source[key] for key in SAFE_ENV_ALLOWLIST if key in source}
