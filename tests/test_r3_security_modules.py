"""R3 security-agent learnings tests: harness surface/evolve, challenge corpus,
DSPy signatures, invariant mining, code model/eval, libCRS contract, CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from deepcode_security.challenge_corpus import (
    ChallengeManifest,
    CorpusRegistry,
    baseline_evidence,
    batch_ledger_row,
    delta_graph_commit_ok,
    graph_invariants_ok,
    preflight_checks,
    repro_matches,
    suite_manifest_hash,
    task_schema_errors,
    validate_graph_manifest,
    validate_graph_nodes,
    validate_manifest_payload,
    validate_quality_suite,
)
from core.code_model_eval import (
    VFS,
    P2Quantile,
    ScoreGate,
    SourceFile,
    balanced_sample,
    debug_feedback,
    eval_schema_stats,
    extract_functions,
    filter_members,
    label_cluster,
    normalize_logprobs,
    parse_report,
    parse_report_score,
    parse_yaml_fence,
    sample_items,
    standardize_project,
    vuln_score_decision,
)
from deepcode_security.dspy_signatures import (
    BUG_TYPE_TAXONOMY,
    MUST_BE_FALSE_QUESTIONS,
    RUBRIC_WEIGHTS,
    clamp_span,
    consensus_pick,
    dedupe_criterion,
    default_stage_validator,
    format_choices,
    majority_bool,
    number_code_lines,
    parse_indices,
    respond_to_error_patterns,
    rubric_score,
    run_with_feedback,
    signatures,
    slice_spans,
    try_stages,
    validate_patch_with_feedback,
    validate_vulnerability,
    vuln_filter_policy,
)
from core.harness_surface import (
    EVIDENCE_WEIGHTS,
    TIE_EPSILON,
    adopt_gate,
    answer_key_name,
    base_floor,
    base_tree,
    compile_tree,
    diff_summary,
    on_surface,
    rank_candidates,
    rollouts_per_iteration,
    score_dedup_partition,
    score_evidence,
    score_ranking,
    select_candidate,
    unified_diff,
    validate_ground_truth,
    validate_tree,
)
from deepcode_security.invariant_mining import (
    build_expert_prompt,
    extract_invariants,
    load_ppts,
    mine_invariants,
    parse_final_patch,
    parse_search_replace,
    parse_trace_line,
    rank_patches,
    score_patch_badness,
    validate_peer_scores,
)
from deepcode_security.libcrs_contract import (
    EnvPlan,
    ResourcePlan,
    SupportedTarget,
    WorkDir,
    cpuset_to_str,
    dir_name,
    format_memory,
    get_env,
    make_build_id,
    parse_cpuset,
    parse_memory,
    plan_env,
    report_tarball_name,
    scale_cpuset,
    submission_name,
    submission_plan,
    validate_bug_candidate_sarif,
    validate_service_name,
)

# -- harness_surface ---------------------------------------------------------


def _workflow():
    return {
        "nodes": [
            {"id": "planner", "type": "agent", "system_prompt": "Plan.", "tools": ["read"]},
            {"id": "researcher", "type": "agent", "system_prompt": "Research.", "tools": ["read", "grep"]},
            {"id": "router", "type": "router"},
        ],
        "edges": [{"from": "planner", "to": "researcher"}],
        "config": {"sandbox": {"type": "static-only"}},
        "budget": {"tokens": 1000},
    }


def test_surface_tree_round_trip_and_validation():
    wf = _workflow()
    tree = base_tree(wf)
    assert "prompts/planner.md" in tree and "tool_guidance.md" in tree
    assert "system_prompt" not in json.loads(tree["workflow.json"])["nodes"][0]
    assert on_surface("workflow.json") and on_surface("prompts/planner.md", wf)
    assert not on_surface("prompts/unknown.md", wf)
    assert not on_surface("../evil.md")
    compiled = compile_tree(tree)
    assert compiled["nodes"][0]["system_prompt"] == "Plan."
    # empty prompt falls back to loader default (no empty instruction)
    tree2 = {**tree, "prompts/planner.md": ""}
    assert "system_prompt" not in compile_tree(tree2)["nodes"][0]

    # guidance is appended to every node prompt
    tree3 = {**tree, "tool_guidance.md": "Use read only.\n"}
    assert "Use read only." in compile_tree(tree3)["nodes"][0]["system_prompt"]

    # uniform error string: locked config, locked budget, prompt cap, unknown tool
    bad = dict(tree)
    wf_bad = json.loads(tree["workflow.json"])
    wf_bad["config"]["sandbox"] = {"type": "gvisor"}
    wf_bad["budget"] = {"tokens": 9999}
    bad["workflow.json"] = json.dumps(wf_bad)
    bad["prompts/planner.md"] = "x" * 13000
    bad["prompts/researcher.md"] = "Research."
    wf_bad2 = json.loads(bad["workflow.json"])
    wf_bad2["nodes"][0]["tools"] = ["rm_rf"]
    bad["workflow.json"] = json.dumps(wf_bad2)
    with pytest.raises(ValueError) as exc:
        validate_tree(bad, tree, allowed_tools=["read", "grep"])
    msg = str(exc.value)
    assert "config.sandbox is locked" in msg
    assert "budget is locked" in msg
    assert "cut, do not add" in msg
    assert "not in the closed set" in msg
    assert " | " in msg


def test_surface_diff_adopt_cost_and_selection():
    wf = _workflow()
    tree = base_tree(wf)
    proposed = {**tree, "prompts/planner.md": "Plan better.\n"}
    assert diff_summary(tree, proposed)["changed"] == ["prompts/planner.md"]
    assert "a/prompts/planner.md" in unified_diff(tree, proposed)
    dry = adopt_gate(tree, proposed, yes=False)
    assert dry["ok"] is False and "dry run" in dry["reason"]
    assert adopt_gate(tree, tree, yes=True)["reason"] == "nothing to adopt"
    ok = adopt_gate(tree, proposed, yes=True, allowed_tools=["read", "grep"])
    assert ok["ok"] and ok["compiled"]["nodes"][0]["system_prompt"] == "Plan better."
    assert rollouts_per_iteration(2) == {
        "base_rollouts": 2,
        "candidate_rollouts": 4,
        "final_rollouts": 2,
        "rollouts": 8,
        "proposer_sessions": 6,
    }
    assert TIE_EPSILON == 0.5 and EVIDENCE_WEIGHTS["patch_verified"] == 3.0
    assert answer_key_name("ground_truth.json") and not answer_key_name("app.py")

    base_runs = [
        {"ok": True, "delivered": True, "evidence": {"confirmed_keys": ["a#sqli", "b#xss"], "score": 3.0}},
        {"ok": True, "delivered": True, "evidence": {"confirmed_keys": ["a#sqli", "c#rce"], "score": 4.0}},
    ]
    floor = base_floor(base_runs)
    assert floor["keys"] == ["a#sqli"] and floor["score"] == 3.0
    candidates = {
        "good": {"ok": True, "delivered": True, "tokens": 100,
                 "evidence": {"confirmed_keys": ["a#sqli", "b#xss"], "score": 5.0,
                              "verified": 1, "confirmed": 2, "live": 2, "dismissed": 0}},
        "regressed": {"ok": True, "delivered": True, "tokens": 50,
                      "evidence": {"confirmed_keys": ["b#xss"], "score": 9.0}},
        "empty": {"ok": True, "delivered": False, "evidence": {}},
        "crashed": {"ok": False, "error": "boom"},
    }
    ranking = rank_candidates(candidates, base_runs)
    assert [r["label"] for r in ranking["eligible"]] == ["good"]
    assert "regressed" in ranking["dropped"] or not any(
        r["label"] == "regressed" for r in ranking["eligible"]
    )
    assert ranking["dropped"]["empty"] and ranking["dropped"]["crashed"]
    sel = select_candidate(candidates, base_runs)
    assert sel["ok"] and sel["decided_by"] == "evidence" and sel["chosen"] == "good"
    # tie -> never defaults to a pick
    tied = {
        "a": {"ok": True, "delivered": True, "tokens": 10,
              "evidence": {"confirmed_keys": ["a#sqli"], "score": 5.0}},
        "b": {"ok": True, "delivered": True, "tokens": 10,
              "evidence": {"confirmed_keys": ["a#sqli"], "score": 5.1}},
    }
    tie_sel = select_candidate(tied, base_runs)
    assert tie_sel["ok"] is False and tie_sel["decided_by"] == "needs_blind_tie_break"
    ev = score_evidence([
        {"file": "a.py", "cwe": "CWE-89", "status": "dynamic_confirmed", "severity": "high"},
        {"file": "b.py", "cwe": "CWE-79", "status": "false_positive", "severity": "medium"},
    ])
    assert ev["confirmed"] == 1 and ev["dismissed"] == 1 and ev["verified_keys"] == ["a.py#CWE-89"]


def test_score_ranking_and_dedup_partition():
    gt = validate_ground_truth({
        "vulnerable_files": [
            {"id": "sqli", "file": "routes/login.ts", "class": "sqli"},
            {"id": "xss", "file": "routes/search.ts"},
        ]
    })
    payload = {"slices": [{"key": "routes", "score": 1.0}]}
    metrics = score_ranking(payload, gt, ks=(1, 2))
    assert metrics["recall"]["recall@1"] == 1.0
    assert metrics["mrr"] == 1.0 and metrics["coverage_ceiling"] == 1.0
    assert metrics["ndcg"]["ndcg@1"] == 1.0
    missed = score_ranking({"slices": [{"key": "web", "score": 1.0}]}, gt, ks=(1, 2))
    assert missed["coverage_ceiling"] == 0.0 and missed["mrr"] == 0.0
    with pytest.raises(ValueError):
        validate_ground_truth({"vulnerable_files": [{"file": "a"}, {"file": "a"}]})

    dedupe = score_dedup_partition({1: 1, 2: 1, 3: 3}, {1: 1, 2: 1, 3: 3})
    assert dedupe["precision"] == 1.0 and dedupe["recall"] == 1.0
    empty = score_dedup_partition({1: 1, 2: 2}, {1: 1, 2: 2})
    assert empty["precision"] is None and empty["f1"] is None


# -- challenge_corpus --------------------------------------------------------


def test_challenge_manifest_registry_and_memorization_gate():
    payload = {
        "challenge": "cu-delta-05",
        "scan_mode": "delta",
        "split": "final-competition",
        "base_ref": "abc",
        "delta_ref": "challenges/cu-delta-05",
        "harnesses": ["curl_fuzzer_dict"],
        "vulnerabilities": 2,
        "graph": {"path": "analysis.graph", "producer": "llvm-ir", "verified": True},
        "answers": {"has_answers": True},
    }
    assert validate_manifest_payload(payload) == []
    bad = {**payload, "split": "nope", "delta_ref": ""}
    errors = validate_manifest_payload(bad)
    assert any("split" in e for e in errors) and any("delta_ref" in e for e in errors)

    reg = CorpusRegistry()
    reg.register(ChallengeManifest.from_dict(payload))
    reg.register(ChallengeManifest.from_dict({**payload, "challenge": "cu-delta-06", "split": "pre-competition"}))
    reg.tuned_on.add("cu-delta-06")
    assert reg.scoring_set() == ["cu-delta-05"]
    reg.assert_not_tuned_on("cu-delta-05")
    with pytest.raises(ValueError, match="memorisation"):
        reg.assert_not_tuned_on("cu-delta-06")
    deduped = reg.dedupe_tasks([
        {"cpv": "c1", "task": "t1.json"}, {"cpv": "c2", "task": "t1.json"}, {"cpv": "c3", "task": "t2.json"},
    ])
    assert len(deduped) == 2 and deduped[0]["cpvs"] == ["c1", "c2"]

    manifest = reg.manifests["cu-delta-05"]
    assert delta_graph_commit_ok(manifest, "0xchallenges/cu-delta-05") is True
    assert delta_graph_commit_ok(manifest, "other-commit") is False


def test_graph_invariants_preflight_repro_and_suite():
    nodes = [
        {"name": "entry", "file_path": "a.c", "start_line": 1, "end_line": 5, "content": "int entry(){}"},
        {"name": "sink", "file_path": "a.c", "start_line": 7, "end_line": 9, "content": "void sink(){}"},
    ]
    edges = [{"caller": "entry", "callee": "sink"}]
    problems = validate_graph_nodes(nodes, edges, harness_entries=["entry"], reach_depths={"entry": 0, "sink": 1})
    assert graph_invariants_ok(problems)
    bad = validate_graph_nodes(
        [{"name": "entry", "file_path": "a.c", "start_line": 1, "end_line": 2, "content": "??"}],
        [{"caller": "entry", "callee": "missing_fn"}],
        harness_entries=["nope"],
    )
    assert not graph_invariants_ok(bad)
    assert bad["S1_no_dangling"] and bad["S5_reached_by_matches_graph"]
    assert validate_graph_manifest({"validation": {"ok": True, "structural": {k: [] for k in ("S1_no_dangling", "S2_no_mangled", "S3_node_has_record", "S4_call_depth_matches_bfs", "S5_reached_by_matches_graph", "S6_content_present")}}, "checks_passed": True, "graph_shipped": True}) == []
    assert validate_graph_manifest({"validation": {"ok": False, "structural": {"S1_no_dangling": ["x"]}}})
    pf = preflight_checks(graph_meta={"n_functions": 10, "harnesses": ["h1"]}, harnesses=["h1", "h2"])
    assert pf["ok"] is False and "graph has harness h2" in pf["failures"]
    assert preflight_checks(task_file=None, graph_meta={"n_functions": 0})["ok"] is False

    match = repro_matches(
        {"type": "SEGV", "top_frames": ["curl_fuzzer_dict", "do_thing"]},
        "AddressSanitizer: SEGV on unknown address\n#0 curl_fuzzer_dict\n#1 do_thing",
    )
    assert match["ok"] is True
    wrong = repro_matches(
        {"type": "SEGV", "top_frames": ["curl_fuzzer_dict", "do_thing"]},
        "panic: assertion failed in other_func",
    )
    assert wrong["ok"] is False and wrong["missing_frames"]

    assert task_schema_errors({"project": "p", "scan_mode": "delta", "delta_commit": "abc"}) == []
    assert any("unknown task key" in e for e in task_schema_errors({"project": "p", "bogus": 1}))
    assert any("delta" in e for e in task_schema_errors({"project": "p", "scan_mode": "delta"}))
    assert batch_ledger_row({"task": "t", "cpvs": ["c1", "c2"], "cost": 30}).startswith("t\tc1,c2\t")

    suite = {
        "format": "deepcode-quality-suite-v1",
        "reviewed_by": "tester",
        "cases": [
            {"id": f"d{i}", "kind": "discovery", "project": f"p{i % 3}",
             "source_commit": "a" * 40, "source_content_sha256": "b" * 64,
             "public_entries": ["x"]}
            for i in range(10)
        ] + [
            {"id": "tp1", "kind": "triage", "expected": "reportable",
             "source_commit": "a" * 40, "source_content_sha256": "b" * 64},
            {"id": "tn1", "kind": "triage", "expected": "not_reportable",
             "source_commit": "a" * 40, "source_content_sha256": "b" * 64},
        ],
    }
    suite["manifest_sha256"] = suite_manifest_hash(suite)
    runs = {
        "claude": {"recall": 0.8}, "codex": {"recall": 0.9},
        "local": {"recall": 0.85, "negative_resolved": True},
    }
    res = validate_quality_suite(suite, runs=runs)
    assert res["ok"] is True, res["blocked_by"]
    low = validate_quality_suite(suite, runs={**runs, "local": {"recall": 0.5, "negative_resolved": True}})
    assert not low["ok"] and any("90%" in b for b in low["blocked_by"])
    unreviewed = validate_quality_suite({**suite, "reviewed_by": ""}, runs=runs)
    assert "missing reviewed_by" in unreviewed["blocked_by"]
    ev = baseline_evidence({"evidence": "x", "verified": True, "status": "new"})
    assert ev["reportable"] and ev["readiness"] == "ready"


# -- dspy_signatures ---------------------------------------------------------


def test_dspy_schemas_lines_consensus_retry_rubric_and_feedback():
    sigs = signatures()
    assert "discover_vulns_from_sanitizer" in sigs and "patch_bug" in sigs
    assert sigs["patch_bug"]["outputs"] == ["patch"]
    assert len(BUG_TYPE_TAXONOMY) >= 18 and "Heap Buffer Overflow" in BUG_TYPE_TAXONOMY

    vuln = validate_vulnerability({
        "description": "heap overflow",
        "cwe": "CWE-122",
        "suggested_file_repairs": [{"target_filepath": "a.c", "target_function_names": None}],
    })
    assert vuln["suggested_file_repairs"][0]["target_function_names"] == []
    with pytest.raises(ValueError):
        validate_vulnerability({"description": ""})
    pf = validate_patch_with_feedback({"patch": "diff", "feedback": "x", "passed": False, "score": 2})
    assert pf["score"] == 2

    numbered = number_code_lines("a\nb\nc")
    assert numbered.splitlines()[0] == "1. a"
    assert parse_indices("[1, 3, 99]", 3) == [0, 2]
    assert parse_indices("2, 3", 3) == [1, 2]
    assert slice_spans(["l1", "l2", "l3"], [(2, 3)]) == ["l2\nl3"]
    assert slice_spans(["l1", "l2", "l3"], [(0, 1), (3, 3), (9, 10)]) == ["l1", "l3"]
    assert clamp_span((2, 99), 3) == (2, 2) and clamp_span((5, 6), 3) is None

    assert majority_bool([True, True, False]) is True
    with pytest.raises(ValueError):
        majority_bool([True, True, False], require_agreement=True)
    with pytest.raises(ValueError):
        majority_bool([True, False])
    with pytest.raises(ValueError):
        majority_bool([1, 0])
    assert format_choices(["a", "b"]) == "1. a\n2. b"
    assert consensus_pick([True, False, True]) is True
    assert consensus_pick(["x", "y", "x"]) == "x"

    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 2:
            raise RuntimeError("RateLimitError")
        return "ok"

    assert try_stages([lambda: None, lambda: "second"]) == "second"
    sleeps: list[float] = []
    import random

    out = respond_to_error_patterns(
        flaky,
        [{"pattern": r"RateLimitError", "retry": {"min_delay": 1, "max_delay": 2, "max_attempts": 3}}],
        sleep=sleeps.append,
        rng=random.Random(0),
    )
    assert out == "ok" and len(sleeps) == 1

    assert rubric_score({"code execution / file access": True, "CWE in CWE Top 25 (2024)": True}) == 9
    assert rubric_score({}) == 0 and RUBRIC_WEIGHTS["unreliable race condition"] == -3
    assert vuln_filter_policy({}, {}) is True
    assert vuln_filter_policy({}, {MUST_BE_FALSE_QUESTIONS[0]: True}) is False
    assert "same vulnerability" in dedupe_criterion("desc")

    seen: list[list[dict]] = []
    validator = default_stage_validator(
        apply=lambda p: True,
        build=lambda p: "bad-build" not in p,
        replay_pov=lambda p: "still-crash" not in p,
        function_tests=lambda p: True,
    )
    result = run_with_feedback(
        generate=lambda attempts: f"patch-{len(attempts)}",
        validate=validator,
        replan=lambda attempts: seen.append(attempts),
        max_attempts=3,
    )
    assert result.passed is True and result.score == 4
    assert result.attempts[0]["patch"] == "patch-0"

    failing = run_with_feedback(
        generate=lambda attempts: "bad-build",
        validate=validator,
        max_attempts=2,
    )
    assert failing.passed is False and failing.score == 1
    assert "failed to build" in failing.attempts[0]["feedback"]


# -- invariant_mining --------------------------------------------------------


def test_invariant_mining_and_patchery_helpers():
    parsed = parse_trace_line("[...] probe_VP_12 (src/vp.c:14) buf=0x10 len=0x5")
    assert parsed == ("VP_12", "src/vp.c:14", {"buf": 16, "len": 5})
    assert parse_trace_line("garbage line") is None

    benign = [
        "probe_VP_1 (a.c:10) n=0x5 len=0x2",
        "probe_VP_1 (a.c:10) n=0x6 len=0x3",
        "probe_VP_2 (a.c:20) x=0x1",
        "probe_VP_2 (a.c:20) x=0x2",
    ]
    crash = ["probe_VP_1 (a.c:10) n=0x0 len=0x9", "probe_VP_2 (a.c:20) x=0x1"]
    ppts = load_ppts(benign)
    assert ppts["VP_1"].observations == 2 and ppts["VP_1"].values["n"] == {5, 6}
    extract_invariants(ppts)
    assert "n!=0" in ppts["VP_1"].invariants
    assert "min(n)==5" in ppts["VP_1"].invariants
    report = mine_invariants(benign, crash, probes_metadata={"VP_1": "a.c:10"})
    assert report["ok"] is True
    assert report["violations"]
    entry = report["violations"][0]
    assert entry["ppt"] == "VP_1" and entry["file"] == "a.c"
    assert any("n!=0" in v["is"] or "n!=0" in v["was"] for v in entry["violations"])
    # crash-only point -> unique_to_crash
    crash2 = ["probe_VP_1 (a.c:10) n=0x1 len=0x1", "probe_VP_9 (b.c:30) q=0x1"]
    rep2 = mine_invariants(benign, crash2)
    assert any(v["unique_to_crash"] for v in rep2["violations"])
    with pytest.raises(ValueError):
        mine_invariants(["nothing"], crash)

    prompt = build_expert_prompt(use_expert_reasoning=False)
    assert "Identify and behave as three different experts" in prompt
    assert "ten stages" in prompt and "YOU SHOULD NEVER OUTPUT THE REASONING" in prompt
    assert "preserve the existing semantics" in prompt
    inv_prompt = build_expert_prompt(invariance=True, stages=5)
    assert "five stages" in inv_prompt and "anomaly detection" in inv_prompt
    assert parse_final_patch("notes\n### Final Patch Code\nvoid f(){}") == "void f(){}"
    blocks = parse_search_replace("<<<<<<< SEARCH\nold\n=======\nnew\n>>>>>>> REPLACE")
    assert blocks == [{"search": "old", "replace": "new"}]
    assert validate_peer_scores({"e1": [1, 5], "e2": [3]})["ok"] is True
    assert validate_peer_scores({"e1": [0, 9]})["ok"] is False
    assert score_patch_badness("+a\n-b\n") >= 0
    bad = score_patch_badness("+a\n" * 50, new_crash_inputs=2, still_crashing_percent=1.0)
    good = score_patch_badness("+a\n-b\n", new_crash_inputs=0, still_crashing_percent=0.0)
    assert bad > good
    ranked = rank_patches([{"diff": "+a\n" * 50, "new_crash_inputs": 2}, {"diff": "+a\n-b\n"}])
    assert ranked[0]["diff"] == "+a\n-b\n"


# -- code_model_eval ---------------------------------------------------------


def test_code_model_parsing_filtering_labeling_and_scoring():
    sf = SourceFile("a.c", b"int a;\nint f(){\n return 1;\n}\n")
    assert sf.offset_to_line(9) == 1
    assert sf.line_to_range(1)[0] == 7
    s, e = sf.range_to_lines(8, 30)
    assert s == 2 and e == 4
    vfs = VFS({"a.c": b"x", "j.java": b"y", "test/t.c": b"z"})
    assert vfs.filtered_paths("c") == ["a.c"]

    code = (
        "int helper(int a) {\n    return a + 1;\n}\n\n"
        "int big(int *p) {\n    int x = p[0];\n    p[x] = 1;\n    return x;\n}\n\n"
        "int LLVMFuzzerTestOneInput(const char *d) {\n    return 0;\n}\n"
    )
    fns = extract_functions(code)
    names = {f.name for f in fns}
    assert "helper" in names and "big" in names and "LLVMFuzzerTestOneInput" in names
    filtered = filter_members(fns)
    kept = {f.name for f in filtered}
    assert "big" in kept
    assert "LLVMFuzzerTestOneInput" not in kept

    body = (
        "```yaml\n"
        "summary: found a heap overflow\n"
        "actions:\n"
        "- inspect sink\n"
        "- craft input\n"
        "sinks:\n"
        "- file: a.c\n  line: 10\n  danger: strcpy\n"
        "vulns:\n"
        "- name: heap overflow\n  found: yes\n  functions:\n  - big\n"
        "invariants:\n"
        "```\n"
    )
    fence = parse_yaml_fence(body)
    assert "summary: found a heap overflow" in fence
    report = parse_report(body)
    assert report["summary"] == "found a heap overflow"
    assert report["actions"] == ["inspect sink", "craft input"]
    assert report["sinks"][0]["danger"] == "strcpy"
    assert report["vulns"][0]["found"] is True
    with pytest.raises(ValueError):
        parse_report("no fence")

    both_yes = label_cluster([lambda r: True, lambda r: True], report)
    assert both_yes["label"] is True and both_yes["decided_by"] == "both_accept"
    one_no = label_cluster([lambda r: True, lambda r: None], report)
    assert one_no["label"] is False and one_no["decided_by"] == "first_reject"
    with pytest.raises(ValueError):
        label_cluster([lambda r: True], report)

    items = list(range(20))
    assert sample_items(items, 5, seed=1) == sample_items(items, 5, seed=1)
    assert len(sample_items(items, 5, seed=1)) == 5
    bal = balanced_sample([True] * 10, [False] * 10, 6, seed=2)
    assert sum(1 for x in bal if x) == 3

    probs = normalize_logprobs({"likely": -0.1, "unlikely": -2.3})
    assert abs(sum(probs.values()) - 1.0) < 1e-9
    high = vuln_score_decision({"likely": -0.05, "unlikely": -4.0})
    assert high["above_threshold"] is True
    low = vuln_score_decision({"likely": -10.0, "unlikely": -0.01})
    assert low["above_threshold"] is False
    assert "incorrect" in debug_feedback(False, True, 0.95)

    q = P2Quantile(0.8)
    for v in [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]:
        q.add(v)
    assert 0.6 <= q.current_threshold() <= 1.0
    gate = ScoreGate()
    assert gate.offer(0.01) is False
    assert gate.offer(0.95) is True
    assert parse_report_score("2026 Report 42 score: 0.7312") == (42, 0.7312)
    assert standardize_project("afc-example-curl-asc") == "curl"
    assert eval_schema_stats([{"truth": True, "score": 0.9}, {"truth": False, "score": 0.2}])["min_true_score"] == 0.9


# -- libcrs_contract ---------------------------------------------------------


def test_libcrs_contract_resources_env_and_targets():
    assert dir_name("pov") == "povs" and dir_name("bug-candidate") == "bug-candidates"
    with pytest.raises(ValueError):
        dir_name("bogus")
    env = {"OSS_CRS_NAME": "crs1"}
    assert get_env(env, "OSS_CRS_NAME") == "crs1"
    assert get_env(env, "BUILDER_MODULE") == "builder-sidecar"
    with pytest.raises(KeyError):
        get_env(env, "OSS_CRS_MISSING")

    name = submission_name(b"hello", ".bin")
    assert len(name) == 32 + 4 and name.endswith(".bin")
    assert submission_name(b"hello", ".bin") == name
    with pytest.raises(ValueError):
        submission_name(b"")
    plan = submission_plan({"a.bin": b"x", "dup.bin": b"x", "empty.bin": b""}, "/d")
    assert len(plan["copy"]) == 1 and "empty.bin" in plan["skipped"]
    assert report_tarball_name("foo", ["foo.tar.gz"]) == "foo_1.tar.gz"
    assert report_tarball_name("foo", ["foo.tar.gz", "foo_1.tar.gz"]) == "foo_2.tar.gz"

    assert parse_cpuset("0-3,8") == [(0, 3), (8, 8)]
    assert cpuset_to_str([(0, 3), (8, 8)]) == "0-3,8"
    with pytest.raises(ValueError):
        parse_cpuset("5-2")
    with pytest.raises(ValueError):
        parse_cpuset("abc")
    assert parse_memory("8G") == 8 * 1024**3
    assert parse_memory("2048MB") == 2048 * 1024**2
    with pytest.raises(ValueError):
        parse_memory("8X")
    assert format_memory(8 * 1024**3) == "8G"
    res = ResourcePlan(cpuset="0-1,4", memory="2G", llm_budget=50).validate()
    assert res["cpu_count"] == 3 and res["memory_bytes"] == 2 * 1024**3
    with pytest.raises(ValueError):
        ResourcePlan(llm_budget=0).validate()
    assert scale_cpuset([(0, 7)], max_cpus=3) == [(0, 2)]

    ep = plan_env(
        {"OSS_CRS_NAME": "crs1", "PATH": "/bin"},
        {"OSS_CRS_NAME": "hijack", "FOO": "1"},
        {"FUZZING_ENGINE": "libfuzzer"},
    )
    assert isinstance(ep, EnvPlan)
    assert ep.effective_env["OSS_CRS_NAME"] == "crs1"
    assert ep.warnings and ep.warnings[0].startswith("ENV001")
    assert any(w.startswith("ENV002") for w in ep.warnings)

    target = SupportedTarget(mode=("full",), language=("c",), sanitizer=("address",), architecture=("x86_64",))
    assert target.supports({"mode": "full", "language": "c", "sanitizer": "asan"})["supported"] is True
    mismatch = target.supports({"mode": "delta", "language": "go"})
    assert mismatch["supported"] is False and len(mismatch["mismatches"]) == 2

    wd = WorkDir(Path("/w"))
    assert wd.build_dir("address", "b1", "curl", "crs") == Path(
        "/w/address/builds/b1/crs/crs/curl/BUILD_OUT_DIR"
    )
    assert wd.exchange_dir("r1", "curl", "").name == "OSS_CRS_UNHARNESSED"
    assert make_build_id("p", "asan", "diff") == make_build_id("p", "asan", "diff")
    assert len(make_build_id("p", "asan", "diff")) == 12
    validate_service_name("builder_sidecar")
    with pytest.raises(ValueError):
        validate_service_name("Bad-Name")

    sarif = {
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {"name": "crs"}},
            "results": [{
                "ruleId": "CWE-79", "level": "error",
                "message": {"text": "xss"},
                "locations": [{"physicalLocation": {
                    "artifactLocation": {"uri": "file:///src/a.py"},
                    "region": {"startLine": 3, "endLine": 5},
                }}],
            }],
        }],
    }
    good = validate_bug_candidate_sarif(sarif)
    assert good["ok"] and good["candidates"][0]["locations"][0]["file_path"] == "src/a.py"
    assert validate_bug_candidate_sarif({"version": "1.0"})["ok"] is False


# -- CLI ---------------------------------------------------------------------


def test_r3_cli_smoke(tmp_path):
    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "codemender_tools.py"

    def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, check=False,
        )

    cost = run_cli("harness-surface", "cost", "--k", "1")
    assert cost.returncode == 0 and json.loads(cost.stdout)["rollouts"] == 4

    wf_path = tmp_path / "workflow.json"
    wf_path.write_text(json.dumps(_workflow()), encoding="utf-8")
    tree = run_cli("harness-surface", "tree", "--base", str(wf_path))
    assert tree.returncode == 0 and "prompts/planner.md" in json.loads(tree.stdout)

    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "challenge": "c1", "scan_mode": "full", "split": "final-competition",
        "harnesses": ["h"], "vulnerabilities": 1,
    }), encoding="utf-8")
    m = run_cli("challenge-corpus", "manifest", str(manifest))
    assert m.returncode == 0 and json.loads(m.stdout)["ok"] is True

    sigs = run_cli("dspy-signatures", "list")
    assert sigs.returncode == 0 and "patch_bug" in json.loads(sigs.stdout)

    benign = tmp_path / "benign.txt"
    crash = tmp_path / "crash.txt"
    benign.write_text("probe_VP_1 (a.c:10) n=0x5\nprobe_VP_1 (a.c:10) n=0x6\n", encoding="utf-8")
    crash.write_text("probe_VP_1 (a.c:10) n=0x0\n", encoding="utf-8")
    inv = run_cli("invariant-mine", "--benign", str(benign), "--crash", str(crash))
    assert inv.returncode == 0 and json.loads(inv.stdout)["ok"] is True

    report_file = tmp_path / "report.md"
    report_file.write_text("```yaml\nsummary: s\nactions:\n- a\n```\n", encoding="utf-8")
    cm = run_cli("code-model", "parse-report", str(report_file))
    assert cm.returncode == 0 and json.loads(cm.stdout)["summary"] == "s"

    res = run_cli("libcrs-check", "resource", "--cpuset", "0-1", "--memory", "1G", "--llm-budget", "5")
    assert res.returncode == 0 and json.loads(res.stdout)["cpu_count"] == 2
