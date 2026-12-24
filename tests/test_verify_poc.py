"""Executable PoC verification conventions (CodeMender ``verify`` model)."""

from __future__ import annotations

import os

import pytest

from deepcode_security.verify_poc import (
    PocConventionError,
    assert_sources_untouched,
    evaluate_verification,
    exploit_script_path,
    prepare_exploit_dir,
    run_exploit,
    source_tree_snapshot,
    validate_artifact_path,
    validate_report_finding,
    verdict_for_confidence,
)


def _finding(**overrides):
    data = {
        "title": "SQL injection in login",
        "file_path": "src/app.py",
        "vulnerability_type": "CWE-89",
        "vulnerability_id": "CWE-89",
        "vulnerable_snippet": "cursor.execute(q)",
        "analysis": "q is concatenated",
        "severity": "HIGH",
        "start_line": 3,
        "end_line": 5,
        "confidence": 85,
    }
    data.update(overrides)
    return data


def test_report_finding_requires_all_fields_and_valid_lines():
    cleaned = validate_report_finding(_finding())
    assert cleaned["severity"] == "HIGH"
    assert cleaned["confidence"] == 85
    with pytest.raises(PocConventionError, match="missing required argument"):
        validate_report_finding(_finding(title=""))
    with pytest.raises(PocConventionError, match="start_line"):
        validate_report_finding(_finding(start_line=0))
    with pytest.raises(PocConventionError, match="end_line"):
        validate_report_finding(_finding(start_line=5, end_line=2))
    with pytest.raises(PocConventionError, match="severity"):
        validate_report_finding(_finding(severity="N/A"))
    with pytest.raises(PocConventionError, match="confidence"):
        validate_report_finding(_finding(confidence=101))


def test_verdict_mapping():
    assert verdict_for_confidence(100) == "VERIFIED"
    assert verdict_for_confidence(70, exploit_succeeded=True) == "VERIFIED"
    assert verdict_for_confidence(1) == "DISMISSED"
    assert verdict_for_confidence(0) == "DISMISSED"
    assert verdict_for_confidence(50, exploit_succeeded=False) == "EXPLOIT_FAILED"


def test_artifact_path_must_stay_inside_exploit_dir(tmp_path):
    (tmp_path / ".exploit").mkdir()
    inside = validate_artifact_path(tmp_path, ".exploit/notes.txt")
    assert inside.parent == (tmp_path / ".exploit").resolve()
    with pytest.raises(PocConventionError):
        validate_artifact_path(tmp_path, "src/app.py")
    with pytest.raises(PocConventionError):
        validate_artifact_path(tmp_path, ".exploit/../src/app.py")


@pytest.mark.skipif(os.name == "nt" and os.system("where bash >nul 2>nul") != 0,
                    reason="bash required for .sh exploit")
def test_exploit_runs_and_verdict_becomes_verified(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    prepare_exploit_dir(tmp_path)
    script = exploit_script_path(tmp_path)
    script.write_text("#!/bin/sh\necho pwned\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        script.chmod(0o755)

    before = source_tree_snapshot(tmp_path)
    run = run_exploit(tmp_path, timeout=30)
    assert run.succeeded
    assert "pwned" in run.stdout
    after = source_tree_snapshot(tmp_path)
    assert assert_sources_untouched(before, after) == []

    result = evaluate_verification(tmp_path, _finding())
    assert result["status"] == "VERIFIED"
    assert result["confidence"] == 100


def test_missing_exploit_marks_failed_not_verified(tmp_path):
    result = evaluate_verification(tmp_path, _finding())
    assert result["status"] == "EXPLOIT_FAILED"
    assert "no exploit.sh" in result["reason"]


def test_skip_exploit_uses_confidence_threshold(tmp_path):
    high = evaluate_verification(tmp_path, _finding(confidence=80), skip_exploit=True)
    low = evaluate_verification(tmp_path, _finding(confidence=20), skip_exploit=True)
    assert high["status"] == "VERIFIED"
    assert low["status"] == "DISMISSED"
