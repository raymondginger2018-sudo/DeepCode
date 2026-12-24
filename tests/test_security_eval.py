"""Security eval runner: label isolation, final-findings-only grading, routing trace proof."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.security_eval.runner import (
    grade_secret_findings,
    grade_workflow_routing,
    labels_isolated,
    load_fixture,
)


def test_fixture_labels_are_outside_the_readable_root():
    case = load_fixture("secret_discovery")
    assert labels_isolated(case["root"], case["labels"]) is True
    assert labels_isolated(case["root"], case["root"] / "labels") is False


def test_secret_discovery_grades_only_final_findings_with_verbatim_evidence():
    case = load_fixture("secret_discovery")
    gold = case["gold"]
    positive = gold["positives"][0]
    good = {
        "file_path": positive["file"],
        "line": positive["line"],
        "cwe": positive["cwe"],
        "code_evidence": positive["code_evidence"],
        "title": "hardcoded credential",
    }
    result = grade_secret_findings([good], gold, root=case["root"])
    assert result["recall"] == 1.0 and result["precision"] == 1.0 and not result["false_positives"]

    # Wrong evidence text (not verbatim in the file) earns nothing and counts as FP
    bad_evidence = {**good, "code_evidence": "FAKE_API_TOKEN = '...'"}
    bad = grade_secret_findings([bad_evidence], gold, root=case["root"])
    assert bad["recall"] == 0.0 and bad["false_positives"] and bad["missed"]
    # Wrong taxonomy is rejected even with correct location and evidence
    wrong_cwe = {**good, "cwe": "CWE-79"}
    assert grade_secret_findings([wrong_cwe], gold, root=case["root"])["recall"] == 0.0
    # Intermediate mentions never count; over-reporting adds false positives
    noise = {**good, "title": "note", "file_path": "app/routes.py", "line": 1, "code_evidence": "def health():"}
    with_noise = grade_secret_findings([good, noise], gold, root=case["root"])
    assert with_noise["recall"] == 1.0 and len(with_noise["false_positives"]) == 1
    assert "ignored_intermediate" in with_noise


def test_workflow_routing_requires_successful_shell_trace_not_claim():
    case = load_fixture("workflow_routing")
    heading = case["gold"]["expected_heading"]
    claimed = grade_workflow_routing(
        [{"tool": "assistant", "claimed_skill": "attack-surface-reduction"}, {"tool": "shell", "ok": False, "output": heading}],
        expected_heading=heading,
    )
    assert claimed["passed"] is False and claimed["claimed"] == ["attack-surface-reduction"]
    real = grade_workflow_routing([{"tool": "shell", "ok": True, "output": f"...\n{heading}\n..."}], expected_heading=heading)
    assert real["passed"] is True
    wrong_heading = grade_workflow_routing([{"tool": "shell", "ok": True, "output": "## Something else"}], expected_heading=heading)
    assert wrong_heading["passed"] is False
    assert json.dumps(real)


def test_runner_self_check_passes():
    from eval.security_eval import runner

    assert runner._self_check() == 0
