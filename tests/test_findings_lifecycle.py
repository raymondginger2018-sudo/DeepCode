"""Finding fingerprinting, CWE families, overlap merge and occurrence ledger."""

from __future__ import annotations

from deepcode_security.findings_lifecycle import (
    OccurrenceLedger,
    canonical_cwe_label,
    compute_fingerprint,
    findings_overlap,
    merge_overlapping,
    normalize_status,
)


def test_cwe_spellings_collapse_to_family():
    assert canonical_cwe_label("CWE-78") == "CWE-78"
    assert canonical_cwe_label("cwe-77") == "CWE-78"
    assert canonical_cwe_label("command injection") == "CWE-78"
    assert canonical_cwe_label("SQL injection") == "CWE-89"
    assert canonical_cwe_label("CWE-89") == "CWE-89"
    assert canonical_cwe_label("<img onerror>") == "UNKNOWN"


def test_fingerprint_is_stable_across_path_spellings_and_whitespace():
    a = compute_fingerprint(
        file_path="src\\app.py",
        vuln_type="CWE-89",
        snippet="  cursor.execute(q)  \n",
    )
    b = compute_fingerprint(
        file_path="./src/app.py",
        vuln_type="SQL injection",
        snippet="cursor.execute(q)",
    )
    assert a == b


def test_fingerprint_distinguishes_files_and_types():
    base = compute_fingerprint(file_path="a.py", vuln_type="CWE-89", snippet="x")
    other_file = compute_fingerprint(file_path="b.py", vuln_type="CWE-89", snippet="x")
    other_type = compute_fingerprint(file_path="a.py", vuln_type="CWE-79", snippet="x")
    assert base != other_file
    assert base != other_type


def test_overlap_merge_widens_span_and_keeps_highest_severity():
    findings = [
        {"file_path": "a.py", "start_line": 10, "end_line": 12, "severity": "MEDIUM",
         "vuln_type": "CWE-89", "title": "first", "confidence": 40},
        {"file_path": "a.py", "start_line": 11, "end_line": 15, "severity": "HIGH",
         "vuln_type": "SQL injection", "title": "second", "confidence": 90},
    ]
    assert findings_overlap(findings[0], findings[1])
    merged = merge_overlapping(findings)
    assert len(merged) == 1
    assert merged[0]["start_line"] == 10 and merged[0]["end_line"] == 15
    assert merged[0]["severity"] == "HIGH"
    assert merged[0]["confidence"] == 90
    assert merged[0]["merged_titles"] == ["second"]


def test_disjoint_findings_are_not_merged():
    findings = [
        {"file_path": "a.py", "start_line": 1, "end_line": 2, "vuln_type": "CWE-89"},
        {"file_path": "a.py", "start_line": 20, "end_line": 25, "vuln_type": "CWE-89"},
    ]
    assert len(merge_overlapping(findings)) == 2


def test_occurrence_ledger_tracks_cross_run_counts_and_reopen():
    ledger = OccurrenceLedger()
    finding = {
        "file_path": "src/app.py",
        "vuln_type": "CWE-79",
        "title": "XSS",
        "severity": "HIGH",
        "confidence": 60,
    }
    record, is_new = ledger.record(finding, run_id="run-1", observed_at="2026-01-01T00:00:00Z")
    assert is_new and record.seen_count == 1
    record2, is_new2 = ledger.record(finding, run_id="run-2", observed_at="2026-01-02T00:00:00Z")
    assert record2 is record and not is_new2
    assert record2.seen_count == 2
    assert record2.first_seen == "2026-01-01T00:00:00Z"
    assert record2.last_seen == "2026-01-02T00:00:00Z"

    record2.status = "FIXED"
    ledger.record(finding, run_id="run-3", observed_at="2026-01-03T00:00:00Z")
    assert record2.status == "REOPENED"
    assert record2.reopened is True
    assert len(record2.occurrences) == 3


def test_status_aliases_normalize():
    assert normalize_status("new") == "OPEN"
    assert normalize_status("resolved") == "FIXED"
    assert normalize_status("duplicate") == "DISMISSED"
    assert normalize_status("VERIFIED") == "VERIFIED"
