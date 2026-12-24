"""Injection-safe report rendering and atomic file output.

Findings often carry attacker-controlled strings: vulnerability titles from a
remote scanner, URLs, HTTP responses, code snippets. A report renderer is a
sink for those strings, so every output format needs its own escaping:

* **HTML** — ``html.escape`` after stripping control characters; never
  interpolate raw scanner text.
* **Markdown** — inline/table escaping (``|`` ``*`` ``_`` ``[`` ``]`` ``<``
  ``>`` `` ` ``), dynamic code fences longer than any backtick run in the
  body, and line collapsing inside table cells.
* **CSV** — spreadsheet formula injection: after leading whitespace, a cell
  starting with ``+`` ``-`` ``=`` ``@`` is prefixed with ``'``. Quote/escape
  per RFC 4180.
* **ANSI** — terminal output goes through
  :func:`core.harness.untrusted.strip_ansi` / ``sanitize_unicode`` so a title
  cannot move the cursor or retitle the terminal (OSC ``ESC ] 0 ; ... BEL``).
* **SARIF** — structured JSON; strings are JSON-encoded, URIs are converted to
  ``file://`` with forward slashes.
* **File output** — refuse symlinks / non-regular files / directories, then
  write atomically (temp file in the same directory + ``os.replace``).

This mirrors CodeMender's ``escapeHTML`` / ``isCSVFormulaTrigger`` /
``needsCSVQuoteEscape`` / ``markdownCodeFence`` / ``checkReportOutputTarget``
/ ``writeReportFileSafely`` behaviour.
"""

from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

from core.harness.untrusted import sanitize_unicode

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_MD_TABLE_SPECIAL = re.compile(r"([\\|*_\[\]<>`])")
_MD_INLINE_SPECIAL = re.compile(r"([\\`*_\[\]<>])")
_CSV_FORMULA_PREFIXES = ("+", "-", "=", "@", "\t", "\r")
_LINE_SPLIT = re.compile(r"\r\n|\r|\n")


def _plain(text: Any) -> str:
    """Sanitise hidden control characters, keeping normal text intact."""

    return sanitize_unicode(str(text if text is not None else ""))


def _strip_control(text: Any) -> str:
    return _CONTROL_RE.sub("", _plain(text))


def escape_html(text: Any) -> str:
    """HTML-escape a scalar after removing control characters."""

    return html.escape(_strip_control(text), quote=True)


def collapse_markdown_line(text: Any) -> str:
    """One line, with newlines and runs of whitespace collapsed to spaces."""

    return " ".join(_plain(text).split())


def escape_markdown_inline(text: Any) -> str:
    """Escape characters that have inline Markdown meaning."""

    return _MD_INLINE_SPECIAL.sub(r"\\\1", _plain(text))


def escape_markdown_table_cell(text: Any) -> str:
    """Escape a value that will sit inside a Markdown table cell."""

    return _MD_TABLE_SPECIAL.sub(r"\\\1", collapse_markdown_line(text))


def markdown_inline_code(text: Any) -> str:
    """Wrap ``text`` in a code span whose backticks cannot be closed early."""

    value = collapse_markdown_line(text)
    longest = 0
    run = 0
    for char in value:
        if char == "`":
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    ticks = "`" * (longest + 1)
    pad = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{ticks}{pad}{value}{pad}{ticks}"


def markdown_code_fence(body: Any, lang: str = "") -> str:
    """Fenced code block with a fence longer than any backtick run inside."""

    text = _plain(body)
    longest = 0
    run = 0
    for char in text:
        if char == "`":
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    fence = "`" * max(3, longest + 1)
    suffix = "" if text.endswith("\n") else "\n"
    return f"{fence}{lang}\n{text}{suffix}{fence}"


def is_csv_formula_trigger(cell: Any) -> bool:
    """True when a spreadsheet would treat ``cell`` as a formula.

    Whitespace is trimmed first (Excel ignores leading spaces/tabs before
    deciding), then a leading ``+ - = @`` is the trigger. Matches CodeMender's
    ``isCSVFormulaTrigger``.
    """

    text = str(cell if cell is not None else "")
    trimmed = text.lstrip(" \t\r\n")
    return bool(trimmed) and trimmed[0] in _CSV_FORMULA_PREFIXES


def csv_safe_cell(cell: Any) -> str:
    """Neutralise formula injection by prefixing a single quote."""

    text = _plain(cell)
    if is_csv_formula_trigger(text):
        return "'" + text
    return text


def render_csv(
    rows: Iterable[Mapping[str, Any]],
    columns: Iterable[str] | None = None,
) -> str:
    """Render mapping rows as an injection-safe CSV document."""

    materialized = list(rows)
    if columns is None:
        columns = list(materialized[0].keys()) if materialized else []
    columns = list(columns)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for row in materialized:
        writer.writerow([csv_safe_cell(row.get(column, "")) for column in columns])
    return buffer.getvalue()


def _finding_field(
    finding: Mapping[str, Any] | Any, key: str, default: str = ""
) -> str:
    if isinstance(finding, Mapping):
        value = finding.get(key, default)
    else:
        value = getattr(finding, key, default)
    return _plain(value if value is not None else default)


def render_markdown(
    findings: Iterable[Mapping[str, Any] | Any],
    *,
    title: str = "Security Report",
) -> str:
    """Markdown report with every attacker-controlled field escaped."""

    items = list(findings)
    lines = [
        f"# {escape_markdown_inline(title)}",
        "",
        f"**Total findings: {len(items)}**",
        "",
        "| Severity | File | Line | Title |",
        "| --- | --- | --- | --- |",
    ]
    for item in items:
        severity = escape_markdown_table_cell(_finding_field(item, "severity"))
        file_path = markdown_inline_code(_finding_field(item, "file_path"))
        line_no = escape_markdown_table_cell(_finding_field(item, "start_line"))
        finding_title = escape_markdown_table_cell(_finding_field(item, "title"))
        lines.append(f"| {severity} | {file_path} | {line_no} | {finding_title} |")
    lines.append("")
    for index, item in enumerate(items, start=1):
        lines.append(
            f"## {index}. {escape_markdown_inline(_finding_field(item, 'title'))}"
        )
        lines.append("")
        lines.append(
            f"- **Severity**: {escape_markdown_inline(_finding_field(item, 'severity'))}"
        )
        lines.append(
            f"- **File**: {markdown_inline_code(_finding_field(item, 'file_path'))}"
        )
        analysis = _finding_field(item, "analysis") or _finding_field(item, "message")
        if analysis:
            lines.append("")
            lines.append(markdown_code_fence(analysis, "text"))
        snippet = _finding_field(item, "vulnerable_snippet") or _finding_field(
            item, "snippet"
        )
        if snippet:
            lines.append("")
            lines.append(markdown_code_fence(snippet, "text"))
        lines.append("")
    return "\n".join(lines)


def render_html(
    findings: Iterable[Mapping[str, Any] | Any],
    *,
    title: str = "Security Report",
) -> str:
    """Standalone HTML report with strict escaping and no external scripts."""

    items = list(findings)
    rows: list[str] = []
    for item in items:
        rows.append(
            "<tr>"
            f"<td>{escape_html(_finding_field(item, 'severity'))}</td>"
            f"<td><code>{escape_html(_finding_field(item, 'file_path'))}</code></td>"
            f"<td>{escape_html(_finding_field(item, 'start_line'))}</td>"
            f"<td>{escape_html(_finding_field(item, 'title'))}</td>"
            f"<td><pre>{escape_html(_finding_field(item, 'analysis') or _finding_field(item, 'message'))}</pre></td>"
            "</tr>"
        )
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="UTF-8">'
        f"<title>{escape_html(title)}</title>"
        "<style>body{font-family:system-ui,sans-serif;margin:2rem}"
        "table{border-collapse:collapse;width:100%}"
        "td,th{border:1px solid #ccc;padding:.4rem;vertical-align:top}"
        "pre{white-space:pre-wrap;word-break:break-word;margin:0}</style>"
        "</head><body>\n"
        f"<h1>{escape_html(title)}</h1>\n"
        f"<p>Total findings: {len(items)}</p>\n"
        "<table><thead><tr><th>Severity</th><th>File</th><th>Line</th>"
        "<th>Title</th><th>Analysis</th></tr></thead><tbody>\n"
        + "\n".join(rows)
        + "\n</tbody></table></body></html>\n"
    )


def _file_uri(path: str) -> str:
    normalized = str(path).replace("\\", "/")
    if normalized.startswith("/") and not normalized.startswith("//"):
        normalized = "/" + normalized.lstrip("/")
    return "file:///" + quote(normalized.lstrip("/"), safe="/:._-~")


def render_sarif(
    findings: Iterable[Mapping[str, Any] | Any],
    *,
    tool_name: str = "deepcode",
    tool_version: str = "1.0.0",
) -> str:
    """SARIF 2.1.0 with one result per finding and a completeness property."""

    items = list(findings)
    rules: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []
    for item in items:
        rule_id = (
            _finding_field(item, "vuln_type")
            or _finding_field(item, "rule_id")
            or "unknown"
        )
        if rule_id not in rules:
            rules[rule_id] = {
                "id": rule_id,
                "name": rule_id,
                "shortDescription": {"text": rule_id},
            }
        result: dict[str, Any] = {
            "ruleId": rule_id,
            "level": _sarif_level(_finding_field(item, "severity")),
            "message": {
                "text": (
                    _finding_field(item, "title")
                    + (
                        "\n\n" + _finding_field(item, "analysis")
                        if _finding_field(item, "analysis")
                        else ""
                    )
                )
            },
            "properties": {
                "severity": _finding_field(item, "severity"),
                "confidence": _finding_field(item, "confidence"),
            },
        }
        file_path = _finding_field(item, "file_path")
        start = _finding_field(item, "start_line")
        end = _finding_field(item, "end_line") or start
        if file_path:
            region: dict[str, Any] = {}
            if start.isdigit() and int(start) > 0:
                region["startLine"] = int(start)
                if end.isdigit() and int(end) >= int(start):
                    region["endLine"] = int(end)
            physical: dict[str, Any] = {
                "artifactLocation": {"uri": _file_uri(file_path)}
            }
            if region:
                physical["region"] = region
            result["locations"] = [{"physicalLocation": physical}]
        results.append(result)
    document = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": tool_name,
                        "version": tool_version,
                        "rules": list(rules.values()),
                    }
                },
                "results": results,
                "properties": {"complete": True},
            }
        ],
    }
    return json.dumps(document, ensure_ascii=False, indent=2)


def _sarif_level(severity: str) -> str:
    value = str(severity or "").strip().lower()
    if value in {"critical", "high"}:
        return "error"
    if value == "medium":
        return "warning"
    return "note"


class ReportOutputError(OSError):
    """The requested report output path is unsafe."""


def check_output_target(path: str | os.PathLike[str]) -> Path:
    """Validate a report output path: no symlink, no directory, no device."""

    target = Path(path)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return target
    except OSError as exc:
        raise ReportOutputError(f"cannot inspect {target}: {exc}") from exc
    if os.path.islink(target):
        raise ReportOutputError(f"refusing to write report to symlink {target}")
    if os.path.isdir(target):
        raise ReportOutputError(f"output path {target} is a directory")
    if not os.path.isfile(target):
        raise ReportOutputError(
            f"refusing to write report to non-regular file {target}"
        )
    if info.st_size < 0:  # pragma: no cover - defensive
        raise ReportOutputError(f"invalid output file {target}")
    return target


def atomic_write_text(path: str | os.PathLike[str], text: str) -> Path:
    """Write ``text`` atomically after validating the target is a regular file."""

    target = check_output_target(path)
    directory = target.parent if str(target.parent) else Path(".")
    directory.mkdir(parents=True, exist_ok=True)
    # Re-check after creating parent (a symlinked parent is out of scope; the
    # target itself is what we refuse to follow).
    check_output_target(target)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=directory
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return target


def export_report(
    findings: Iterable[Mapping[str, Any] | Any],
    *,
    fmt: str = "markdown",
    path: str | os.PathLike[str] | None = None,
) -> str:
    """Render ``findings`` in ``fmt`` and optionally write it atomically."""

    normalized = fmt.strip().lower()
    renderers = {
        "md": render_markdown,
        "markdown": render_markdown,
        "html": render_html,
        "csv": render_csv,
        "sarif": render_sarif,
        "json": lambda items: json.dumps(list(items), ensure_ascii=False, indent=2),
    }
    renderer = renderers.get(normalized)
    if renderer is None:
        raise ValueError(f"unsupported report format {fmt!r}")
    content = renderer(findings)
    if path is not None:
        atomic_write_text(path, content)
    return content


# ---------------------------------------------------------------------------
# Credential redaction pass for report artefacts
# ---------------------------------------------------------------------------
# Pattern re-implemented for DEEPCODE after studying Anthropic's Claude Security
# plugin (proprietary; idea only): hard-coded credential values never leave in
# the machine-readable artefacts, and a redaction pass replaces any remaining
# credential values (longest first) without touching identity fields such as
# ``file`` / ``uri`` / ``symbol``.  It is best effort, not a guarantee.

_REDACT_MASK = "[REDACTED]"
_IDENTITY_KEYS = frozenset(
    {"file", "uri", "symbol", "file_path", "path", "location", "rule_id", "fingerprint"}
)
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret(?:[_-]?key)?|access[_-]?token|auth[_-]?token|password|passwd|token)\b"
        r"\s*[:=]\s*[\"']([^\"'\s]{8,})[\"']"
    ),
    re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._~+/=-]{16,})"),
)
_CREDENTIAL_CWES = frozenset({798, 259, 321, 312, 522})


def find_credential_values(text: Any) -> list[str]:
    """Extract candidate credential values from ``text`` (longest first, unique)."""

    source = str(text or "")
    values: set[str] = set()
    for pattern in _SECRET_PATTERNS:
        for match in pattern.finditer(source):
            value = match.group(1) if match.groups() else match.group(0)
            if value and value != _REDACT_MASK:
                values.add(value)
    return sorted(values, key=len, reverse=True)


def redact_credentials(
    text: Any, *, extra_values: Iterable[str] = (), mask: str = _REDACT_MASK
) -> tuple[str, int]:
    """Replace credential values (longest first) with ``mask``; returns (text, count)."""

    source = str(text or "")
    values = sorted(
        {v for v in (*find_credential_values(source), *extra_values) if len(v) >= 6},
        key=len,
        reverse=True,
    )
    count = 0
    for value in values:
        if value in source:
            count += source.count(value)
            source = source.replace(value, mask)
    return source, count


def redact_structured(
    value: Any, *, extra_values: Iterable[str] = (), mask: str = _REDACT_MASK
) -> tuple[Any, int]:
    """Recursively redact strings, skipping identity fields (file/uri/symbol ...)."""

    if isinstance(value, str):
        return redact_credentials(value, extra_values=extra_values, mask=mask)
    if isinstance(value, list):
        total = 0
        out = []
        for item in value:
            redacted, count = redact_structured(
                item, extra_values=extra_values, mask=mask
            )
            total += count
            out.append(redacted)
        return out, total
    if isinstance(value, dict):
        total = 0
        out_dict: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _IDENTITY_KEYS:
                out_dict[key] = item
                continue
            redacted, count = redact_structured(
                item, extra_values=extra_values, mask=mask
            )
            total += count
            out_dict[key] = redacted
        return out_dict, total
    return value, 0


def _redact_file_text(
    path: Path, text: str, extra_values: Iterable[str]
) -> tuple[str, int]:
    suffix = path.suffix.lower()
    if suffix in {".json", ".sarif"}:
        try:
            data = json.loads(text)
        except ValueError:
            return redact_credentials(text, extra_values=extra_values)
        redacted, count = redact_structured(data, extra_values=extra_values)
        return json.dumps(redacted, ensure_ascii=False, indent=2) + "\n", count
    if suffix == ".jsonl":
        total = 0
        lines: list[str] = []
        for raw in text.splitlines():
            if not raw.strip():
                lines.append(raw)
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                redacted_line, count = redact_credentials(
                    raw, extra_values=extra_values
                )
                lines.append(redacted_line)
                total += count
                continue
            redacted, count = redact_structured(data, extra_values=extra_values)
            total += count
            lines.append(json.dumps(redacted, ensure_ascii=False))
        return "\n".join(lines) + ("\n" if lines else ""), total
    return redact_credentials(text, extra_values=extra_values)


def redact_report_files(
    paths: Iterable[str | os.PathLike[str]], *, extra_values: Iterable[str] = ()
) -> dict[str, Any]:
    """Redact credential values in-place across report artefacts (json/jsonl/sarif/md/html)."""

    extras = tuple(extra_values)
    files = 0
    redacted = 0
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        new_text, count = _redact_file_text(path, text, extras)
        if new_text != text:
            atomic_write_text(path, new_text)
        files += 1
        redacted += count
    return {"files": files, "redacted": redacted, "guaranteed": False}


def strip_credential_snippets(
    findings: Iterable[Mapping[str, Any] | Any],
) -> list[dict[str, Any]]:
    """Withhold source snippets from credential findings in machine-readable output."""

    out: list[dict[str, Any]] = []
    for finding in findings:
        data = dict(finding) if isinstance(finding, Mapping) else {}
        cwe_text = " ".join(
            str(data.get(k) or "")
            for k in ("cwe", "cwe_id", "vuln_type", "category", "title")
        )
        cwe_numbers = {int(n) for n in re.findall(r"\d+", cwe_text)}
        is_credential = bool(cwe_numbers & _CREDENTIAL_CWES) or bool(
            re.search(
                r"(?i)hard[- ]?coded|credential|secret|api[_-]?key|password", cwe_text
            )
        )
        if is_credential:
            for key in (
                "snippet",
                "code_evidence",
                "vulnerable_snippet",
                "evidence_line",
            ):
                data.pop(key, None)
            data["snippet_withheld"] = True
        out.append(data)
    return out


__all__ = [
    "ReportOutputError",
    "atomic_write_text",
    "check_output_target",
    "collapse_markdown_line",
    "csv_safe_cell",
    "escape_html",
    "escape_markdown_inline",
    "escape_markdown_table_cell",
    "export_report",
    "find_credential_values",
    "is_csv_formula_trigger",
    "markdown_code_fence",
    "markdown_inline_code",
    "redact_credentials",
    "redact_report_files",
    "redact_structured",
    "render_csv",
    "render_html",
    "render_markdown",
    "render_sarif",
    "strip_credential_snippets",
]
