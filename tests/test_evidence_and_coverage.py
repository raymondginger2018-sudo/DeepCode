"""Evidence tiers, coverage ledger, independent verifier, findings schema, symlink policy."""

from __future__ import annotations

import os

import pytest

from deepcode_security.audit_ranking import (
    compute_snapshot_id,
    rank_targets,
    scan_target_tree,
    sink_inventory,
)
from deepcode_security.coverage_ledger import (
    assign_unit,
    build_code_ledger,
    build_domain_ledger,
    ledger_summary,
    record_attempt,
    validate_ledger,
)
from deepcode_security.evidence_tiers import (
    TIER_CODE,
    TIER_HISTORY,
    TIER_INTENT,
    apply_claim,
    can_clear_finding,
    filter_claim,
    may_set_verdict,
    normalize_tier,
    score_adjustment,
    tier_from_path,
)
from deepcode_security.findings_schema import validate_finding, validate_findings
from deepcode_security.independent_verifier import (
    make_role_budget,
    parse_verifier_verdict,
    patch_gate,
    patch_status,
    prepare_verifier_input,
    tiered_reproduction,
    verdict_to_status,
)

# -- evidence tiers ----------------------------------------------------------


def test_only_code_tier_may_set_verdict():
    assert may_set_verdict(TIER_CODE)
    assert not may_set_verdict(TIER_HISTORY)
    assert not may_set_verdict(TIER_INTENT)
    assert not may_set_verdict("unknown-tier")
    assert can_clear_finding(TIER_CODE)
    assert not can_clear_finding(TIER_INTENT)


def test_intent_claim_cannot_clear_a_finding():
    finding = {"status": "VERIFIED", "title": "SQLi", "notes": ""}
    claim = {
        "status": "DISMISSED",
        "verified": False,
        "priority_hint": "low",
        "notes": "docs say this is fine",
        "description": "docs prose",
    }
    result = apply_claim(finding, claim, TIER_INTENT)
    assert result["status"] == "VERIFIED"
    assert result["notes"] == "docs say this is fine"
    assert result["priority_hint"] == "low"
    assert "status" not in filter_claim(claim, TIER_INTENT)
    assert score_adjustment(claim, TIER_INTENT) == -1
    assert result["claim_tiers"][-1]["tier"] == TIER_INTENT


def test_history_claim_keeps_metadata_but_not_verdict():
    filtered = filter_claim({"status": "FIXED", "file_path": "a.py"}, TIER_HISTORY)
    assert "status" not in filtered
    assert filtered["file_path"] == "a.py"


def test_unknown_tier_fails_closed_and_path_classification():
    assert normalize_tier("nonsense") == TIER_INTENT
    assert tier_from_path("docs/README.md") == TIER_INTENT
    assert tier_from_path("src/app.py") == TIER_CODE
    assert tier_from_path(".git/logs/HEAD") == TIER_HISTORY


# -- coverage ledger ---------------------------------------------------------


def test_domain_ledger_builds_and_validates():
    ledger = build_domain_ledger("example.com", {"counts": {"web": 12, "ports": 3}})
    assert validate_ledger(ledger) == []
    summary = ledger_summary(ledger)
    assert summary["total"] == 6
    assert summary["planned"] == 2
    assert summary["counts"]["not_applicable"] == 4


def test_ledger_state_machine_and_validation_errors():
    ledger = build_code_ledger(
        "repo",
        [{"starting_paths": ["src/a.py"], "attack_class": "injection", "subsystem": "src"}],
    )
    cid = ledger["units"][0]["coverage_id"]
    assign_unit(ledger, cid, "hunter-1")
    record_attempt(
        ledger,
        cid,
        status="candidate",
        agent_id="hunter-1",
        reviewed_paths=["src/a.py"],
        result_fingerprints=["fp-1"],
    )
    assert validate_ledger(ledger) == []

    # A covered unit must not carry result fingerprints.
    ledger["units"][0]["status"] = "covered"
    errors = validate_ledger(ledger)
    assert any("result_fingerprints" in error for error in errors)

    # Deferred requires a reason and no agent.
    ledger2 = build_code_ledger(
        "repo", [{"starting_paths": ["b.py"], "attack_class": "x", "subsystem": "b"}]
    )
    ledger2["units"][0]["status"] = "deferred"
    errors2 = validate_ledger(ledger2)
    assert any("deferred_reason" in e for e in errors2)
    ledger2["units"][0]["deferred_reason"] = "budget"
    assert validate_ledger(ledger2) == []


def test_ledger_rejects_duplicate_ids_and_bad_agent():
    ledger = build_code_ledger(
        "r",
        [
            {"starting_paths": ["a.py"], "attack_class": "x", "subsystem": "a"},
            {"starting_paths": ["a.py"], "attack_class": "x", "subsystem": "a"},
        ],
    )
    assert any("duplicate" in e for e in validate_ledger(ledger))
    with pytest.raises(ValueError):
        assign_unit(ledger, ledger["units"][0]["coverage_id"], "Bad Agent!")


def test_ledger_summary_tracks_deferred_and_complete():
    ledger = build_code_ledger(
        "r", [{"starting_paths": ["a.py"], "attack_class": "x", "subsystem": "a"}]
    )
    ledger["units"][0]["status"] = "deferred"
    ledger["units"][0]["deferred_reason"] = "no budget"
    summary = ledger_summary(ledger)
    assert summary["deferred"] == 1
    assert summary["complete"] is False


# -- findings schema ---------------------------------------------------------


def _valid_finding(**overrides):
    finding = {
        "verdict": "confirmed",
        "fingerprint": "src/app.py:CWE-89:abc",
        "title": "SQL injection in login",
        "description": "user input is concatenated into SQL",
        "root_cause": "string concatenation",
        "intended_behavior": "parameterized query",
        "severity": "high",
        "confidence": 90,
        "trace": [
            {"kind": "entrypoint", "file": "src/app.py", "line": 3, "scope": "login", "description": "route"},
            {"kind": "propagation", "file": "src/app.py", "line": 5, "scope": "login", "description": "concat"},
            {"kind": "sink", "file": "src/app.py", "line": 6, "scope": "login", "description": "execute"},
        ],
        "evidence": [
            {"file": "src/app.py", "line": 6, "description": "query sink"},
        ],
        "conditions": [
            {"kind": "authentication_level", "description": "low-privileged user"},
        ],
    }
    finding.update(overrides)
    return finding


def test_valid_finding_passes_with_repo_check(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("a\nb\nc\nd\ne\nf\n", encoding="utf-8")
    report = validate_findings([_valid_finding()], repo_root=tmp_path)
    assert report["ok"], report["errors"]
    assert report["count"] == 1


def test_schema_rejects_trace_order_and_bad_lines(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("a\nb\nc\n", encoding="utf-8")
    bad_order = _valid_finding(
        trace=[
            {"kind": "sink", "file": "src/app.py", "line": 1, "scope": "f", "description": "s"},
            {"kind": "entrypoint", "file": "src/app.py", "line": 2, "scope": "f", "description": "e"},
        ]
    )
    report = validate_findings([bad_order], repo_root=tmp_path)
    assert not report["ok"]
    assert any("first trace entry" in e for e in report["errors"])
    assert any("last trace entry" in e for e in report["errors"])

    too_far = _valid_finding(
        trace=[
            {"kind": "entrypoint", "file": "src/app.py", "line": 1, "scope": "f", "description": "e"},
            {"kind": "sink", "file": "src/app.py", "line": 99, "scope": "f", "description": "s"},
        ]
    )
    report = validate_findings([too_far], repo_root=tmp_path)
    assert any("past the last line" in e for e in report["errors"])


def test_schema_rejects_invisible_text_and_missing_fields():
    bad = _valid_finding(title="\u200b\u200b")
    errors = validate_finding(bad)
    assert any("visible content" in e for e in errors)

    missing = _valid_finding()
    missing.pop("root_cause")
    missing.pop("fingerprint")
    errors = validate_finding(missing)
    assert any("root_cause" in e for e in errors)
    assert any("fingerprint" in e for e in errors)


def test_schema_refuses_symlink_escape(tmp_path):
    outside = tmp_path.parent / "outside.py"
    outside.write_text("x\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    link = repo / "link.py"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    finding = _valid_finding(
        trace=[
            {"kind": "entrypoint", "file": "link.py", "line": 1, "scope": "f", "description": "e"},
            {"kind": "sink", "file": "link.py", "line": 1, "scope": "f", "description": "s"},
        ],
        evidence=[{"file": "link.py", "line": 1, "description": "x"}],
    )
    report = validate_findings([finding], repo_root=repo)
    assert any("symbolic link" in e for e in report["errors"])


# -- independent verifier / tiered repro / patch gate / budgets --------------


def test_prepare_verifier_input_strips_finder_prose():
    candidate = {
        "title": "XSS",
        "fingerprint": "fp",
        "analysis": "the finder's long reasoning",
        "reasoning": "more prose",
        "trace": [{"kind": "entrypoint", "file": "a.py", "line": 1}],
        "evidence": [{"file": "a.py", "line": 2, "description": "obs"}],
    }
    prepared = prepare_verifier_input(
        candidate,
        threat_model={"principals": ["user"], "not_wanted": ["style"], "validation": ["x"], "asset": "nope"},
        prior_confirmed=[{"fingerprint": "fp0", "title": "old", "root_cause": "rc", "analysis": "drop"}],
    )
    assert "analysis" not in prepared["candidate"]
    assert "reasoning" not in prepared["candidate"]
    assert prepared["threat_model"] == {"principals": ["user"], "not_wanted": ["style"], "validation": ["x"]}
    assert prepared["prior"] == [{"fingerprint": "fp0", "title": "old", "root_cause": "rc"}]
    assert "assume" not in prepared["prompt"].lower() and "refute" in prepared["prompt"]


def test_parse_verifier_verdict_fails_closed():
    ok = parse_verifier_verdict({"decision": "confirmed", "record": {"fingerprint": "x"}, "reason": "ok"})
    assert ok["ok"] and ok["decision"] == "confirmed"
    bad = parse_verifier_verdict({"decision": "maybe"})
    assert not bad["ok"] and bad["decision"] == "needs_validation"
    rejected_no_reason = parse_verifier_verdict({"decision": "rejected"})
    assert not rejected_no_reason["ok"]
    assert verdict_to_status("confirmed") == "VERIFIED"
    assert verdict_to_status("rejected") == "DISMISSED"
    assert verdict_to_status("needs_validation") == "NEEDS_VALIDATION"


def test_tiered_reproduction_only_tier3_confirms():
    only_micro = tiered_reproduction(
        structural_reachable=True,
        run_micro=lambda: True,
        run_subsystem=lambda: True,
        run_service=None,
    )
    assert only_micro.verdict == "NEEDS_VALIDATION"
    assert not only_micro.authoritative

    service_ok = tiered_reproduction(
        run_micro=lambda: True,
        run_subsystem=lambda: True,
        run_service=lambda: True,
    )
    assert service_ok.verdict == "VERIFIED"
    assert service_ok.authoritative

    service_fail = tiered_reproduction(run_service=lambda: False)
    assert service_fail.verdict == "EXPLOIT_FAILED"

    not_reachable = tiered_reproduction(structural_reachable=False, run_service=lambda: True)
    assert not_reachable.verdict == "EXPLOIT_FAILED"


def test_patch_gate_three_conditions():
    passed = patch_gate(baseline_reproduced=True, patched_reproduced=False, tests_passed=True)
    assert passed.ok and patch_status(passed) == "VERIFIED_SECURE"
    still_fires = patch_gate(baseline_reproduced=True, patched_reproduced=True, tests_passed=True)
    assert not still_fires.ok
    assert "poc_still_reproduces" in still_fires.blocking
    not_real = patch_gate(baseline_reproduced=False, patched_reproduced=False, tests_passed=True)
    assert not not_real.ok
    assert "baseline_not_reproduced" in not_real.blocking
    regression = patch_gate(
        baseline_reproduced=True, patched_reproduced=False, tests_passed=False
    )
    assert "tests_failed" in regression.blocking


def test_role_budget_enforces_caps():
    budget = make_role_budget("breaker", max_turns=2, max_tokens=100, timeout_s=10)
    assert budget.charge(turns=1, tokens=60, seconds=4)
    assert not budget.charge(turns=2, tokens=50, seconds=1)
    assert budget.exhausted()
    assert budget.remaining()["turns"] == 0


# -- ranking / sink inventory / snapshot / symlink policy --------------------


def test_symlink_policy_stops_and_lists(tmp_path):
    (tmp_path / "app.py").write_text("import os\ndef f(): os.system(x)\n", encoding="utf-8")
    target = tmp_path.parent / "secret.txt"
    target.write_text("x", encoding="utf-8")
    link = tmp_path / "leak.py"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    files, report = scan_target_tree(tmp_path)
    assert report.stopped
    assert report.exit_code == 11
    assert "leak.py" in report.tracked
    assert files == []
    files, report = scan_target_tree(tmp_path, skip_symlinks=True)
    assert not report.stopped
    assert "app.py" in files and "leak.py" not in files


def test_rank_targets_discloses_coverage_and_signals(tmp_path):
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "handler.py").write_text(
        "def handler(req):\n    if a and b:\n        eval(req)\n        return fetch(req)\n",
        encoding="utf-8",
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "readme.py").write_text("x = 1\n", encoding="utf-8")
    result = rank_targets(tmp_path)
    assert result["slices"][0]["key"] == "web"
    cov = result["coverage"]
    assert cov["opened"] >= 2
    assert 0 <= cov["match_rate"] <= 1
    assert "weights" in cov
    assert isinstance(cov["dead_signals"], list)


def test_sink_inventory_balances_categories(tmp_path):
    (tmp_path / "a.py").write_text(
        "import os\n"
        "def f(x):\n"
        "    os.system(x)\n"
        "    eval(x)\n"
        "    open(x)\n"
        "    requests.get(x)\n",
        encoding="utf-8",
    )
    sinks = sink_inventory(tmp_path, max_sinks=3)
    assert len(sinks) <= 3
    assert len({item["category"] for item in sinks}) >= 2


def test_compute_snapshot_id_is_content_addressed(tmp_path):
    (tmp_path / "a.txt").write_text("one", encoding="utf-8")
    first = compute_snapshot_id(tmp_path)
    assert first.startswith("content:")
    (tmp_path / "a.txt").write_text("two", encoding="utf-8")
    second = compute_snapshot_id(tmp_path)
    assert first != second
