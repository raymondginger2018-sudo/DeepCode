"""Injection-safe report rendering (HTML/Markdown/CSV/SARIF) and atomic writes."""

from __future__ import annotations

import json
import os

import pytest

from deepcode_security.report_safety import (
    ReportOutputError,
    atomic_write_text,
    csv_safe_cell,
    escape_html,
    escape_markdown_inline,
    escape_markdown_table_cell,
    export_report,
    is_csv_formula_trigger,
    markdown_code_fence,
    markdown_inline_code,
    render_csv,
    render_html,
    render_markdown,
    render_sarif,
)


def _finding(**overrides):
    finding = {
        "title": "<img src=x onerror=alert('TITLE')>",
        "severity": "HIGH",
        "file_path": "src/app.py",
        "start_line": 1,
        "end_line": 1,
        "analysis": "<script>alert('DESC')</script>",
        "vulnerable_snippet": "print('hi')",
        "vuln_type": "CWE-79",
    }
    finding.update(overrides)
    return finding


def test_escape_html_neutralises_tags_and_controls():
    escaped = escape_html("<script>alert(1)</script>\x1b[31m")
    assert "<script>" not in escaped
    assert "&lt;script&gt;" in escaped
    assert "\x1b" not in escaped


def test_html_report_contains_no_raw_tags():
    html = render_html([_finding()])
    assert "<img src=x" not in html
    assert "&lt;img src=x onerror=alert(&#x27;TITLE&#x27;)&gt;" in html
    assert "<script>alert" not in html
    assert "onscript" not in html


def test_markdown_report_escapes_tables_and_fences():
    findings = [
        _finding(
            title="=cmd|' /C calc'!A0",
            analysis="line1\n```\nbreakout\n```",
        )
    ]
    md = render_markdown(findings)
    assert "=cmd\\|" in md
    # The fence is one backtick longer than the longest run in the body, so
    # the three-backtick lines inside cannot close it early.
    assert "\n````text\n" in md
    assert md.count("\n````text\n") == 1
    assert md.count("\n````\n") == 1


def test_markdown_inline_and_table_escaping():
    assert escape_markdown_inline("a*b_c[d]") == "a\\*b\\_c\\[d\\]"
    assert escape_markdown_table_cell("a|b\nc") == "a\\|b c"
    assert markdown_inline_code("a`b").startswith("``")


def test_markdown_code_fence_adapts_to_backticks():
    fenced = markdown_code_fence("x ``` y")
    assert fenced.startswith("````")
    assert fenced.rstrip().endswith("````")


def test_csv_formula_injection_is_triggered_and_neutralised():
    assert is_csv_formula_trigger("=1+1")
    assert is_csv_formula_trigger("  =cmd|' /C calc'!A0")
    assert is_csv_formula_trigger("+SUM(A1)")
    assert is_csv_formula_trigger("-2")
    assert is_csv_formula_trigger("@foo")
    assert not is_csv_formula_trigger("normal text")
    assert csv_safe_cell("=1+1").startswith("'=")
    assert csv_safe_cell("safe") == "safe"


def test_csv_rows_are_sanitised():
    text = render_csv([{"title": "=cmd|' /C calc'!A0", "severity": "HIGH"}])
    assert "'=cmd" in text


def test_ansi_escape_is_removed_from_rendered_output():
    finding = _finding(title="ANSI\x1b[31mRED\x1b[0m \x1b]0;PWNED\x07")
    md = render_markdown([finding])
    assert "\x1b" not in md
    assert "PWNED" not in md


def test_sarif_is_valid_json_with_file_uri_and_level():
    sarif = json.loads(render_sarif([_finding(severity="CRITICAL")]))
    run = sarif["runs"][0]
    assert sarif["version"] == "2.1.0"
    result = run["results"][0]
    assert result["level"] == "error"
    uri = result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
    assert uri.startswith("file:///")
    assert "\\\\" not in uri


def test_atomic_write_text_roundtrip(tmp_path):
    target = tmp_path / "report.md"
    atomic_write_text(target, "hello")
    assert target.read_text(encoding="utf-8") == "hello"
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_refuses_symlink_and_directory_targets(tmp_path):
    real = tmp_path / "real.md"
    real.write_text("x", encoding="utf-8")
    link = tmp_path / "link.md"
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(ReportOutputError):
        atomic_write_text(link, "y")
    with pytest.raises(ReportOutputError):
        atomic_write_text(tmp_path, "y")


def test_export_report_writes_all_formats(tmp_path):
    finding = _finding()
    for fmt, suffix in [
        ("md", ".md"),
        ("html", ".html"),
        ("csv", ".csv"),
        ("sarif", ".sarif"),
        ("json", ".json"),
    ]:
        path = tmp_path / f"report{suffix}"
        content = export_report([finding], fmt=fmt, path=path)
        assert content
        assert path.read_text(encoding="utf-8") == content
