"""Strict schema validation for security findings (Cloudflare report-schema model).

The contract is deliberately hard to satisfy without source evidence:

* ``verdict`` is one of ``confirmed`` / ``needs_validation`` / ``rejected``;
* a stable ``fingerprint`` that survives validation-state changes;
* ``trace`` is an ordered chain of ``entrypoint`` → ``propagation`` → ``sink``
  entries, each with a real ``file``, 1-based ``line``, ``scope`` and
  ``description``;
* ``evidence`` lists source-grounded observations;
* ``conditions`` (9 kinds) state what must hold for the finding to be real;
* text fields must carry *visible content* (no control/format/invisible-only
  strings);
* with a ``repo_root`` every cited file must be a regular file inside the
  root (symlinks refused) and the line must exist.

``validate_finding`` / ``validate_findings`` return a report dict
``{ok, errors, warnings, findings}`` and are dependency-free on purpose so
CLI tools, MCP tools and tests share one gate.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

TRACE_KINDS = ("entrypoint", "propagation", "sink")
CONDITION_KINDS = (
    "authentication_level",
    "authorization_role",
    "user_interaction",
    "system_configuration",
    "network_routing",
    "environmental_dependency",
    "data_state",
    "timing_dependency",
    "third_party_dependency",
)
SEVERITIES = ("informational", "low", "medium", "high", "critical")
VERDICTS = ("confirmed", "needs_validation", "rejected")
FINGERPRINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$")

# Same bounds the reference validator uses.
LIMITS = {
    "input_bytes": 5 * 1024 * 1024,
    "nesting_depth": 64,
    "array_items": 1000,
    "object_fields": 1000,
    "source_file_bytes": 64 * 1024 * 1024,
    "source_line": 2_147_483_647,
    "text_length": 65_536,
    "validation_errors": 100,
}

_INVISIBLE = re.compile(
    r"[\u0000-\u001f\u007f-\u009f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\U000e0000-\U000e007f]"
)
_VISIBLE = re.compile(
    r"[^\s\u0000-\u001f\u007f-\u009f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\U000e0000-\U000e007f]"
)

_SEVERITY_ALIASES = {
    "info": "informational",
    "informational": "informational",
    "note": "informational",
    "low": "low",
    "medium": "medium",
    "moderate": "medium",
    "high": "high",
    "critical": "critical",
}


def has_visible_content(text: Any) -> bool:
    """True when ``text`` has at least one visible character and no controls."""

    value = str(text or "")
    if not value.strip():
        return False
    if _INVISIBLE.search(value):
        return False
    return bool(_VISIBLE.search(value))


def normalize_severity(value: Any) -> str | None:
    return _SEVERITY_ALIASES.get(str(value or "").strip().lower())


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_text(
    errors: list[str], base: str, record: Mapping[str, Any], name: str
) -> None:
    value = record.get(name)
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{base}.{name}: required non-empty string")
    elif not has_visible_content(value):
        errors.append(
            f"{base}.{name}: must contain visible content (no control/invisible characters)"
        )


def _resolve_inside(root: Path, relative: str) -> Path | None:
    """Resolve ``relative`` under ``root`` refusing symlinks and escapes."""

    joined = root / relative
    try:
        joined.relative_to(root)
    except ValueError:
        return None
    if joined.is_symlink():
        return None
    candidate = joined.resolve(strict=False)
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def _check_location(
    errors: list[str],
    base: str,
    location: Mapping[str, Any],
    repo_root: Path | None,
    line_cache: dict[str, int | None],
) -> None:
    file_value = location.get("file")
    if not isinstance(file_value, str) or not file_value.strip():
        errors.append(f"{base}.file: required non-empty string")
        return
    if not has_visible_content(file_value) or _INVISIBLE.search(file_value):
        errors.append(f"{base}.file: contains control/invisible characters")
        return
    if "://" in file_value:
        errors.append(f"{base}.file: URL is not a source file location")
        return
    line_value = location.get("line")
    if not _is_int(line_value) or line_value < 1 or line_value > LIMITS["source_line"]:
        errors.append(
            f"{base}.line: must be a positive integer <= {LIMITS['source_line']}"
        )
        return
    if repo_root is None:
        return
    joined = repo_root / file_value
    if joined.is_symlink():
        errors.append(f"{base}.file: symbolic link refused: {file_value!r}")
        return
    path = _resolve_inside(repo_root, file_value)
    if path is None:
        errors.append(f"{base}.file: escapes repository root: {file_value!r}")
        return
    if not path.is_file():
        errors.append(f"{base}.file: file does not exist: {file_value!r}")
        return
    if file_value not in line_cache:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        if size > LIMITS["source_file_bytes"]:
            line_cache[file_value] = None
        else:
            try:
                with path.open("rb") as handle:
                    line_cache[file_value] = sum(1 for _ in handle)
            except OSError:
                line_cache[file_value] = None
    total_lines = line_cache[file_value]
    if total_lines is None:
        errors.append(
            f"{base}.file: source file too large or unreadable: {file_value!r}"
        )
    elif line_value > total_lines:
        errors.append(
            f"{base}.line: {line_value} is past the last line ({total_lines}) of {file_value!r}"
        )


def validate_finding(
    record: Mapping[str, Any] | Any,
    *,
    repo_root: str | os.PathLike[str] | None = None,
    line_cache: dict[str, int | None] | None = None,
) -> list[str]:
    """Validate one finding record; returns a list of error strings."""

    errors: list[str] = []
    if not isinstance(record, Mapping):
        return ["finding must be an object"]
    if len(record) > LIMITS["object_fields"]:
        return [f"finding has more than {LIMITS['object_fields']} fields"]
    root = Path(repo_root).resolve() if repo_root is not None else None
    cache = line_cache if line_cache is not None else {}

    verdict = record.get("verdict")
    if verdict not in VERDICTS:
        errors.append(f"$.verdict: must be one of {'|'.join(VERDICTS)}")
    fingerprint = record.get("fingerprint")
    if not isinstance(fingerprint, str) or not FINGERPRINT_RE.match(fingerprint):
        errors.append(
            "$.fingerprint: required string matching the stable fingerprint pattern"
        )

    for name in ("title", "root_cause"):
        _check_text(errors, "$", record, name)
    # description / intended_behavior: required for confirmed/needs_validation.
    if verdict in ("confirmed", "needs_validation"):
        for name in ("description", "intended_behavior"):
            _check_text(errors, "$", record, name)

    severity = normalize_severity(record.get("severity"))
    if severity is None:
        errors.append(f"$.severity: must be one of {', '.join(SEVERITIES)}")

    confidence = record.get("confidence")
    if confidence is not None and (
        not isinstance(confidence, (int, float))
        or isinstance(confidence, bool)
        or not 0 <= confidence <= 100
    ):
        errors.append("$.confidence: must be a number between 0 and 100")

    trace = record.get("trace")
    if not isinstance(trace, list) or not trace:
        if verdict in ("confirmed", "needs_validation"):
            errors.append("$.trace: required non-empty array")
    elif len(trace) > LIMITS["array_items"]:
        errors.append("$.trace: too many items")
    else:
        kinds: list[str] = []
        for index, step in enumerate(trace):
            base = f"$.trace[{index}]"
            if not isinstance(step, Mapping):
                errors.append(f"{base}: must be an object")
                continue
            kind = step.get("kind")
            if kind not in TRACE_KINDS:
                errors.append(f"{base}.kind: must be one of {'|'.join(TRACE_KINDS)}")
            else:
                kinds.append(kind)
            extra = set(step) - {"kind", "file", "line", "scope", "description"}
            if extra:
                errors.append(f"{base}: unexpected fields {sorted(extra)}")
            _check_location(errors, base, step, root, cache)
            _check_text(errors, base, step, "scope")
            _check_text(errors, base, step, "description")
        if kinds:
            if kinds[0] != "entrypoint":
                errors.append("$.trace[0].kind: first trace entry must be 'entrypoint'")
            if kinds[-1] != "sink":
                errors.append("$.trace[-1].kind: last trace entry must be 'sink'")
            if kinds.index("sink") < len(kinds) - 1 and "sink" in kinds:
                pass  # intermediate sinks are allowed; last must still be sink

    evidence = record.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        if verdict == "confirmed":
            errors.append("$.evidence: confirmed finding requires non-empty evidence")
    elif len(evidence) > LIMITS["array_items"]:
        errors.append("$.evidence: too many items")
    else:
        for index, item in enumerate(evidence):
            base = f"$.evidence[{index}]"
            if not isinstance(item, Mapping):
                errors.append(f"{base}: must be an object")
                continue
            extra = set(item) - {"file", "line", "description"}
            if extra:
                errors.append(f"{base}: unexpected fields {sorted(extra)}")
            _check_location(errors, base, item, root, cache)
            _check_text(errors, base, item, "description")

    conditions = record.get("conditions")
    if conditions is not None:
        if not isinstance(conditions, list):
            errors.append("$.conditions: must be an array")
        else:
            for index, item in enumerate(conditions):
                base = f"$.conditions[{index}]"
                if not isinstance(item, Mapping):
                    errors.append(f"{base}: must be an object")
                    continue
                if item.get("kind") not in CONDITION_KINDS:
                    errors.append(
                        f"{base}.kind: must be one of {'|'.join(CONDITION_KINDS)}"
                    )
                _check_text(errors, base, item, "description")

    return errors


def validate_findings(
    payload: Any,
    *,
    repo_root: str | os.PathLike[str] | None = None,
    max_errors: int = 100,
) -> dict[str, Any]:
    """Validate a findings document (top-level list, or ``{"findings": [...]}``).

    Returns ``{ok, errors, warnings, findings, count}``. ``findings`` is the
    normalized list of records that passed (or all records, for reporting).
    """

    if isinstance(payload, Mapping):
        records = payload.get("findings")
        if not isinstance(records, list):
            return {
                "ok": False,
                "errors": ["$.findings: must be an array"],
                "warnings": [],
                "findings": [],
                "count": 0,
            }
    elif isinstance(payload, list):
        records = payload
    else:
        return {
            "ok": False,
            "errors": [
                "$: findings document must be an array or an object with 'findings'"
            ],
            "warnings": [],
            "findings": [],
            "count": 0,
        }

    errors: list[str] = []
    warnings: list[str] = []
    if len(records) > LIMITS["array_items"]:
        errors.append(f"$: more than {LIMITS['array_items']} findings")
        records = records[: LIMITS["array_items"]]
    line_cache: dict[str, int | None] = {}
    for index, record in enumerate(records):
        item_errors = validate_finding(
            record, repo_root=repo_root, line_cache=line_cache
        )
        errors.extend(
            f"$[{index}]{error[1:]}"
            if error.startswith("$.")
            else f"$[{index}]: {error}"
            for error in item_errors
        )
        if len(errors) >= max_errors:
            warnings.append("error limit reached")
            errors = errors[:max_errors]
            break
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "findings": list(records),
        "count": len(records),
    }


def check_document_size(raw: str | bytes) -> str | None:
    """Reject a document over the input byte limit before parsing."""

    size = len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)
    if size > LIMITS["input_bytes"]:
        return f"input document is {size} bytes (> {LIMITS['input_bytes']} limit)"
    return None


__all__ = [
    "CONDITION_KINDS",
    "FINGERPRINT_RE",
    "LIMITS",
    "SEVERITIES",
    "TRACE_KINDS",
    "VERDICTS",
    "check_document_size",
    "has_visible_content",
    "normalize_severity",
    "validate_finding",
    "validate_findings",
]
