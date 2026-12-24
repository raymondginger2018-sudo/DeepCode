"""Tests for the Veritas-style replication harness."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "codemender_tools.py"

from deepcode_security.replication_harness import (
    AgentAdapter,
    Claim,
    ClaimVerdict,
    FixRecord,
    ManagerVerdict,
    ReplicationPlan,
    ReplicationStep,
    build_agent_argv,
    claims_from_payload,
    compare_range,
    compare_scalar,
    compare_table,
    decide_from_checks,
    evaluate_execution,
    find_reported_value_leaks,
    load_json,
    manager_prompt,
    parse_manager_verdict,
    redact_reported_values,
    render_codegen_prompt,
    render_plan_for_agent,
    render_replicate_prompt,
    render_reproduce_script,
    replication_score,
    run_manager_loop,
    save_json,
    score_breakdown,
    summarize_faithfulness,
    summarize_fixes,
    validate_input_mode,
    verdicts_from_payload,
    verify_claims,
    withheld_claim_view,
)


def _claims() -> list[Claim]:
    return [
        Claim("c1", "scalar", "Accuracy reaches 87.4.", reported_value=87.4,
              importance="headline"),
        Claim("c2", "scalar-range", "Score is 80-85.", reported_value=[80.0, 85.0]),
        Claim("c3", "qualitative", "Method is robust."),
    ]


def _plan() -> ReplicationPlan:
    return ReplicationPlan(
        steps=[
            ReplicationStep(
                "s1",
                "Run training",
                claim_ids=["c1"],
                expected_outputs=[{"path": "out/results.json", "fields": ["accuracy"]}],
                command="python run.py",
            ),
            ReplicationStep("s2", "Run evaluation", claim_ids=["c2", "c3"], command="python eval.py"),
        ]
    )


def test_claim_validation_and_weights():
    headline = Claim("h", "scalar", "x", reported_value=1.0, importance="headline")
    supporting = Claim("s", "scalar", "y")
    assert headline.weight() == 3.0
    assert supporting.weight() == 2.0
    with pytest.raises(ValueError):
        Claim("bad", "nonsense", "x")
    with pytest.raises(ValueError):
        Claim("bad", "scalar", "x", importance="critical")
    round_trip = Claim.from_dict(headline.to_dict())
    assert round_trip == headline


def test_withheld_claim_view_hides_reported_values():
    view = withheld_claim_view(_claims())
    assert view[0] == {"claim_id": "c1", "claim_type": "scalar", "importance": "headline"}
    assert all("reported_value" not in item for item in view)


def test_leak_guard_finds_and_redacts_reported_values():
    claims = _claims()
    text = "Accuracy reached 87.4 and the range 80.0 to 85.0."
    leaks = find_reported_value_leaks(text, claims)
    values = {(leak["claim_id"], leak["value"]) for leak in leaks}
    assert ("c1", "87.4") in values
    assert ("c2", "80.0") in values
    assert ("c2", "85.0") in values
    redacted = redact_reported_values(text, claims)
    assert "87.4" not in redacted and "80.0" not in redacted
    assert "[withheld]" in redacted
    assert find_reported_value_leaks(redacted, claims) == []


def test_validate_input_mode():
    assert validate_input_mode("full", has_paper=True, has_repo=True)["ok"] is True
    assert validate_input_mode("full", has_paper=True, has_repo=False)["ok"] is False
    assert validate_input_mode("paper-only", has_paper=True, has_repo=False)["ok"] is True
    assert validate_input_mode("paper-only", has_paper=False, has_repo=True)["ok"] is False
    assert validate_input_mode("repo-only", has_paper=False, has_repo=True)["ok"] is True
    assert validate_input_mode("bogus", has_paper=True, has_repo=True)["ok"] is False


def test_plan_validate_flags_unknown_and_unserved_claims():
    claims = _claims()
    plan = _plan()
    result = plan.validate(claims)
    assert result["ok"] is True
    assert result["warnings"] == []

    bad = ReplicationPlan(
        steps=[
            ReplicationStep("s1", "x", claim_ids=["c1", "nope"]),
            ReplicationStep("s1", "dup", claim_ids=[]),
        ]
    )
    bad_result = bad.validate(claims)
    assert bad_result["ok"] is False
    assert any("duplicate step id" in error for error in bad_result["errors"])
    assert any("unknown claim id nope" in error for error in bad_result["errors"])
    assert any("c2" in warning and "served by no step" in warning
               for warning in bad_result["warnings"])


def test_render_plan_for_agent_redacts_leaked_values():
    claims = _claims()
    plan = _plan()
    plan.steps[0].command = "python run.py --target 87.4"
    rendered = render_plan_for_agent(plan, claims)
    assert "Step s1" in rendered and "serves c1 (scalar)" in rendered
    assert "87.4" not in rendered
    assert "[withheld]" in rendered
    assert find_reported_value_leaks(rendered, claims) == []
    prompt = render_replicate_prompt(plan, claims)
    assert "87.4" not in prompt
    assert "## Replication plan" in prompt


def test_evaluate_execution_passing_run():
    plan = _plan()
    run_log = [
        {"step_id": "s1", "command": "python run.py", "exit_code": 0,
         "output_files": ["out/results.json"], "duration_s": 2.5},
        {"step_id": "s2", "command": "python eval.py", "exit_code": 0, "duration_s": 1.5},
    ]
    result = evaluate_execution(plan, run_log, exists_fn=lambda p: p == "out/results.json")
    assert result["passed"] is True
    assert result["issues"] == []
    checks = result["checks"]
    assert checks["all_steps_executed"] is True
    assert checks["all_exit_zero"] is True
    assert checks["declared_outputs_present"] is True
    assert checks["stuck_loop"] is True
    assert checks["fix_count"] == 0
    assert checks["fix_budget_ok"] is True
    assert checks["wall_clock_s"] == 4.0


def test_evaluate_execution_detects_failures():
    plan = _plan()
    ok_exists = lambda p: p == "out/results.json"

    missing_step = evaluate_execution(
        plan, [{"step_id": "s1", "command": "python run.py", "exit_code": 0}],
        exists_fn=ok_exists,
    )
    assert missing_step["passed"] is False
    assert missing_step["checks"]["all_steps_executed"] is False
    assert any("planned steps not executed: s2" in issue for issue in missing_step["issues"])

    nonzero = evaluate_execution(
        plan,
        [
            {"step_id": "s1", "command": "python run.py", "exit_code": 0},
            {"step_id": "s2", "command": "python eval.py", "exit_code": 1},
        ],
        exists_fn=ok_exists,
    )
    assert nonzero["passed"] is False
    assert nonzero["checks"]["all_exit_zero"] is False
    assert any("non-zero exit codes: s2" in issue for issue in nonzero["issues"])

    no_output = evaluate_execution(
        plan,
        [
            {"step_id": "s1", "command": "python run.py", "exit_code": 0},
            {"step_id": "s2", "command": "python eval.py", "exit_code": 0},
        ],
        exists_fn=lambda p: False,
    )
    assert no_output["passed"] is False
    assert no_output["checks"]["declared_outputs_present"] is False
    assert any("out/results.json" in issue for issue in no_output["issues"])


def test_evaluate_execution_stuck_loop_and_fix_budget():
    plan = _plan()
    ok_exists = lambda p: p == "out/results.json"
    stuck_log = [
        {"step_id": "s1", "command": "python retry.py", "exit_code": 0},
        {"step_id": "s1", "command": "python retry.py", "exit_code": 0},
        {"step_id": "s1", "command": "python retry.py", "exit_code": 0},
        {"step_id": "s2", "command": "python eval.py", "exit_code": 0},
    ]
    stuck = evaluate_execution(plan, stuck_log, exists_fn=ok_exists)
    assert stuck["passed"] is False
    assert stuck["checks"]["stuck_loop"] is False
    assert any("stuck loop" in issue for issue in stuck["issues"])

    fix_log = [
        {"step_id": "s1", "command": "python run.py", "exit_code": 0},
        {"step_id": "s2", "command": "python eval.py", "exit_code": 0},
        {"step_id": "s1", "kind": "fix", "fix_severity": "minor"},
        {"step_id": "s2", "kind": "fix", "fix_severity": "major"},
    ]
    budget = evaluate_execution(plan, fix_log, exists_fn=ok_exists, max_fixes_total=1)
    assert budget["checks"]["fix_count"] == 2
    assert budget["checks"]["fix_budget_ok"] is False
    assert any("fix budget exceeded" in issue for issue in budget["issues"])
    assert budget["passed"] is True

    ts_log = [
        {"step_id": "s1", "command": "python run.py", "exit_code": 0,
         "started_at": 100.0, "finished_at": 104.0},
        {"step_id": "s2", "command": "python eval.py", "exit_code": 0,
         "started_at": 105.0, "finished_at": 112.0},
    ]
    timed = evaluate_execution(plan, ts_log, exists_fn=ok_exists)
    assert timed["checks"]["wall_clock_s"] == 12.0


def test_manager_verdict_and_decide_from_checks():
    with pytest.raises(ValueError):
        ManagerVerdict(decision="maybe")
    with pytest.raises(ValueError):
        ManagerVerdict(decision="revise", target="paper")
    accept = decide_from_checks({"passed": True})
    assert accept.decision == "accept" and accept.target == "none"
    revise = decide_from_checks({"passed": False, "issues": ["a", "b"]})
    assert revise.decision == "revise"
    assert revise.target == "replicate"
    assert revise.directive == "a; b"
    prompt = manager_prompt({"passed": False, "issues": ["a"]}, "transcript text")
    assert '"decision"' in prompt and "transcript text" in prompt


def test_run_manager_loop_accepts_first_round():
    outcome = run_manager_loop(lambda iteration, prev: {"passed": True, "issues": []})
    assert outcome.accepted is True
    assert outcome.stop_reason == "accepted"
    assert outcome.iterations == 1
    assert outcome.history[0]["decision"] == "accept"


def test_run_manager_loop_revise_then_accept():
    verdicts = [
        ManagerVerdict("revise", "fix step 1", "replicate"),
        ManagerVerdict("accept", "looks good", "none"),
    ]
    checks = [
        {"passed": False, "issues": ["step 1 failed"]},
        {"passed": True, "issues": []},
    ]

    def manager(check, iteration):
        return verdicts[iteration - 1]

    def provider(iteration, prev):
        return checks[iteration - 1]

    outcome = run_manager_loop(provider, manager, max_iterations=5)
    assert outcome.accepted is True
    assert outcome.stop_reason == "accepted"
    assert outcome.iterations == 2
    assert len(outcome.history) == 2
    assert outcome.history[0]["directive"] == "fix step 1"


def test_run_manager_loop_stops_on_no_improvement():
    def provider(iteration, prev):
        return {"passed": False, "issues": ["same"]}

    def manager(check, iteration):
        return ManagerVerdict("revise", "same directive", "replicate")

    outcome = run_manager_loop(provider, manager, max_iterations=6, max_no_improvement=2)
    assert outcome.accepted is False
    assert outcome.stop_reason == "no_improvement"
    assert outcome.iterations == 3


def test_run_manager_loop_hits_hard_cap():
    def provider(iteration, prev):
        return {"passed": False, "issues": [f"issue {iteration}"]}

    def manager(check, iteration):
        return ManagerVerdict("revise", f"directive {iteration}", "replicate")

    outcome = run_manager_loop(provider, manager, max_iterations=3, max_no_improvement=2)
    assert outcome.accepted is False
    assert outcome.stop_reason == "max_iterations"
    assert outcome.iterations == 3
    assert len(outcome.history) == 3


def test_parse_manager_verdict():
    parsed = parse_manager_verdict(
        'Verdict: {"decision": "accept", "directive": "ok", "target": "none"} done'
    )
    assert parsed == ManagerVerdict("accept", "ok", "none")
    revise = parse_manager_verdict('{"decision": "revise", "directive": "rerun"}')
    assert revise is not None and revise.target == "replicate"
    bogus_target = parse_manager_verdict(
        '{"decision": "revise", "directive": "x", "target": "nonsense"}'
    )
    assert bogus_target is not None and bogus_target.target == "replicate"
    assert parse_manager_verdict("no json here") is None
    assert parse_manager_verdict('{"decision": "maybe"}') is None
    assert parse_manager_verdict("") is None


def test_fix_records_and_summary():
    with pytest.raises(ValueError):
        FixRecord("s1", "x", severity="catastrophic")
    fixes = [
        FixRecord("s1", "patch import", "minor"),
        FixRecord("s1", "fix dtype", "major"),
        FixRecord("s2", "rewrite loader", "critical"),
    ]
    summary = summarize_fixes(fixes)
    assert summary["total"] == 3
    assert summary["by_severity"] == {"minor": 1, "major": 1, "critical": 1}
    assert summary["has_critical"] is True
    assert summarize_fixes([])["has_critical"] is False


def test_compare_scalar_with_and_without_uncertainty():
    status, text = compare_scalar(87.4, 85.0)
    assert status == "match" and "tol=" in text
    assert compare_scalar(100.0, 94.0)[0] == "partial"
    assert compare_scalar(100.0, 80.0)[0] == "no match"
    assert compare_scalar(10.0, 12.0)[0] == "no match"
    assert compare_scalar(10.0, 12.0, uncertainty=1.0, sigma=2.0)[0] == "match"


def test_compare_range():
    assert compare_range((80.0, 85.0), 82.5)[0] == "match"
    assert compare_range((80.0, 85.0), 86.0)[0] == "partial"
    assert compare_range((80.0, 85.0), 95.0)[0] == "no match"
    assert compare_range((80.0, 85.0), 95.0, uncertainty=10.0)[0] == "partial"


def test_compare_range_accepts_replicated_interval():
    assert compare_range((80.0, 85.0), [84.0, 90.0])[0] == "match"
    assert compare_range((80.0, 85.0), [88.0, 92.0])[0] == "partial"
    assert compare_range((80.0, 85.0), [120.0, 130.0])[0] == "no match"


def test_compare_table():
    status, text = compare_table({"a": 10.0, "b": 20.0}, {"a": 10.2, "b": 20.3})
    assert status == "match" and "2/2" in text
    status, text = compare_table({"a": 10.0, "b": 20.0}, {"a": 10.2, "b": 30.0})
    assert status == "partial" and "1/2" in text
    assert compare_table({"a": 10.0}, {"a": 50.0})[0] == "no match"
    assert compare_table({}, {})[0] == "not applicable"


def test_verify_claims_mixed_types_and_judgment_override():
    claims = [
        Claim("c1", "scalar", "acc", reported_value=87.4),
        Claim("c2", "scalar-range", "score", reported_value=[0.70, 0.75], importance="headline"),
        Claim("c3", "qualitative", "robust"),
        Claim("c4", "scalar", "missing", reported_value=10.0),
        Claim("c5", "figure", "plot"),
    ]
    replicated = {"c1": 87.0, "c2": 0.77, "c5": "figures/fig1.png"}
    verdicts = verify_claims(
        claims,
        replicated,
        judgments={"c5": ("match", "figure looks right")},
        evidence_refs={"c1": ["out/results.json"]},
    )
    by_id = {verdict.claim_id: verdict for verdict in verdicts}
    assert by_id["c1"].status == "match"
    assert by_id["c1"].evidence_refs == ["out/results.json"]
    assert by_id["c2"].status == "partial"
    assert by_id["c3"].status == "not applicable"
    assert by_id["c4"].status == "not attempted"
    assert by_id["c5"].status == "match"
    assert by_id["c5"].rationale == "figure looks right"
    assert by_id["c5"].replicated_value == "figures/fig1.png"
    with pytest.raises(ValueError):
        ClaimVerdict("x", "unknown status")


def test_replication_score_and_breakdown():
    claims = [
        Claim("h", "scalar", "headline", reported_value=1.0, importance="headline"),
        Claim("s", "scalar", "supporting", reported_value=2.0),
        Claim("q", "qualitative", "qual"),
    ]
    verdicts = [
        ClaimVerdict("h", "match"),
        ClaimVerdict("s", "no match"),
        ClaimVerdict("q", "not applicable"),
    ]
    score = replication_score(claims, verdicts)
    assert score == pytest.approx(0.6)
    breakdown = score_breakdown(claims, verdicts)
    assert breakdown["score"] == pytest.approx(0.6)
    assert breakdown["total_weight"] == 5.0
    assert breakdown["applicable_claims"] == 2
    contributions = {row["claim_id"]: row for row in breakdown["contributions"]}
    assert contributions["h"]["value"] == 1.0 and contributions["h"]["contribution"] == 3.0
    assert contributions["q"]["value"] is None
    all_na = [ClaimVerdict("h", "not applicable"), ClaimVerdict("s", "not applicable"),
              ClaimVerdict("q", "not applicable")]
    assert replication_score(claims, all_na) is None
    # A claim with no verdict counts as not attempted (weight still applies).
    partial_breakdown = score_breakdown(claims[:1], [])
    assert partial_breakdown["score"] == 0.0
    assert partial_breakdown["contributions"][0]["status"] == "not attempted"


def test_summarize_faithfulness():
    summary = summarize_faithfulness({"C1": True, "C2": False, "CS1": True})
    assert summary["checked"] == {"C1": True, "C2": False, "CS1": True}
    assert summary["failed"] == ["C2"]
    assert summary["unchecked"] == ["DE1", "DE3"]
    assert summary["passed"] is False
    clean = summarize_faithfulness({"C1": True, "C2": True})
    assert clean["passed"] is True
    assert clean["failed"] == []


def test_agent_adapters_build_argv():
    assert build_agent_argv("claude", "hi") == ["claude", "-p", "hi"]
    assert build_agent_argv("codex", "hi") == ["codex", "exec", "hi"]
    assert build_agent_argv("gemini", "hi") == ["gemini", "-p", "hi"]
    assert build_agent_argv("deepcode-ink", "hi") == ["deepcode", "--prompt", "hi"]
    assert build_agent_argv(
        "claude", "hi", extra_args=("--model", "sonnet")
    ) == ["claude", "-p", "--model", "sonnet", "hi"]
    with pytest.raises(KeyError):
        build_agent_argv("unknown-agent", "hi")
    flag_adapter = AgentAdapter("x", ("x", "--prompt"), prompt_position="flag")
    assert flag_adapter.build_argv("hi", extra_args=("--a",)) == ["x", "--prompt", "hi", "--a"]


def test_render_reproduce_script():
    script = render_reproduce_script("python run.py", ["out/results.json"])
    assert script.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in script
    assert 'cd "$(dirname "$0")"' in script
    assert "python run.py 2>&1 | tee reproduce.log" in script
    assert 'missing output: out/results.json' in script
    plain = render_reproduce_script("python run.py")
    assert "missing output" not in plain
    assert "tee reproduce.log" in plain


def test_render_codegen_prompt_mentions_constant_origin():
    prompt = render_codegen_prompt("My Paper", "work/repo", skills=["numpy", "pandas"])
    assert "constant-origin rule" in prompt
    assert "numpy; pandas" in prompt
    assert "My Paper" in prompt


def test_json_helpers_and_payload_parsers(tmp_path):
    path = tmp_path / "nested" / "claims.json"
    claims = _claims()
    save_json({"claims": [claim.to_dict() for claim in claims]}, path)
    loaded = load_json(path)
    assert len(claims_from_payload(loaded)) == 3
    assert len(claims_from_payload([claim.to_dict() for claim in claims])) == 3
    verdicts = [ClaimVerdict("c1", "match")]
    parsed = verdicts_from_payload({"verdicts": [verdict.to_dict() for verdict in verdicts]})
    assert parsed[0].claim_id == "c1" and parsed[0].status == "match"
    assert verdicts_from_payload([verdict.to_dict() for verdict in verdicts])[0].status == "match"


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )


def test_cli_replication_smoke(tmp_path):
    proc = _run_cli("replication", "agent-argv", "--agent", "claude", "--prompt", "hi")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == ["claude", "-p", "hi"]

    claims_file = tmp_path / "claims.json"
    claims_file.write_text(
        json.dumps(
            {
                "claims": [
                    {
                        "claim_id": "c1",
                        "claim_type": "scalar",
                        "statement": "Accuracy reaches 87.4.",
                        "reported_value": 87.4,
                        "importance": "headline",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "step_id": "s1",
                        "description": "Run training",
                        "claim_ids": ["c1"],
                        "command": "python run.py --target 87.4",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    proc = _run_cli(
        "replication", "render-plan", "--plan", str(plan_file), "--claims", str(claims_file)
    )
    assert proc.returncode == 0, proc.stderr
    assert "87.4" not in proc.stdout
    assert "[withheld]" in proc.stdout

    replicated_file = tmp_path / "replicated.json"
    replicated_file.write_text(json.dumps({"c1": 87.0}), encoding="utf-8")
    proc = _run_cli(
        "replication", "verify",
        "--claims", str(claims_file),
        "--replicated", str(replicated_file),
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["verdicts"][0]["status"] == "match"
    assert payload["score"] == 1.0

    clean_plan = tmp_path / "plan_clean.json"
    clean_plan.write_text(
        json.dumps(
            {"steps": [{"step_id": "s1", "description": "Run", "claim_ids": ["c1"],
                        "command": "python run.py"}]}
        ),
        encoding="utf-8",
    )
    run_log = tmp_path / "run_log.json"
    run_log.write_text(
        json.dumps([{"step_id": "s1", "command": "python run.py", "exit_code": 0}]),
        encoding="utf-8",
    )
    proc = _run_cli(
        "replication", "check-run",
        "--plan", str(clean_plan),
        "--run-log", str(run_log),
        "--cwd", str(tmp_path),
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["passed"] is True

    proc = _run_cli("replication", "reproduce-script", "--entry", "python run.py",
                    "--output", "out/results.json")
    assert proc.returncode == 0, proc.stderr
    assert "tee reproduce.log" in proc.stdout
    assert "out/results.json" in proc.stdout
