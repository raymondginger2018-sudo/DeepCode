"""R5 security-agent learnings tests: fuzzing_infra, patch_platform,
code_intel_modules, fuzz_agent_loop, artiphishell_tools + CLI + MCP tools."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from deepcode_security.artiphishell_tools import (
    coverage_guy_summary,
    cpv_matches_poi,
    grammar_guy_plan,
    manager_stage_for,
    parse_asan_frames,
    parse_test_output,
    poiguy_pick_top,
    summarize_asan_report,
    symcts_plan,
    validate_root_cause,
)
from deepcode_security.artiphishell_tools import (
    tester_for_language as _tester_for_language,
)
from deepcode_security.artiphishell_tools import (
    testguy_metadata as _testguy_metadata,
)
from core.code_intel_modules import (
    CoverageStore,
    Editor,
    PathSuffixTree,
    ReachabilityGraph,
    SymbolIndex,
    asan_options,
    crash_bucket_name,
    crash_dedup_token,
    decode_gtags_lines,
    disambiguate_definition,
    find_func_for_line,
    harness_accept_match,
    new_covered_lines,
    parse_crash_stack,
    parse_lcov,
    plan_fuzz_workers,
    sarif_fallback,
    static_result_limit,
    trim_tool_output,
)
from deepcode_security.fuzz_agent_loop import (
    SEMANTIC_FP_MEMLEAK,
    SEMANTIC_FP_TIMEOUT,
    SEMANTIC_NO_ERR,
    SEMANTIC_NOT_APPLICABLE,
    SEMANTIC_NULL_DEREF,
    SemanticError,
    ToolDispatch,
    classify_semantic_error,
    compute_coverage_metrics,
    extract_symptom,
    role_contract,
    score_trials,
    validate_role_output,
)
from deepcode_security.fuzzing_infra import (
    BuildIndex,
    CrashDedupSet,
    FunctionCoverageMap,
    ReliableQueue,
    TaskRegistry,
    TelemetryAttributes,
    build_ready,
    builder_should_ack,
    derive_build_jobs,
    exit_code_status,
    fuzzer_accept_crash,
    merge_corpus,
    region_lines_from_llvm,
    resolve_expansion,
    resolve_settings,
    sample_corpus,
    weighted_harness_choice,
)
from deepcode_security.patch_platform import (
    CreteRun,
    PatchPool,
    check_patch_ladder,
    choose_best_action,
    evaluate_patch_stages,
    make_action,
    parse_line_range_patch,
    reflect_last_action,
    sarif_match_action,
    sarif_request_key,
    schedule_round_robin,
    submission_terminal,
    verify_line_context,
)

# -- fuzzing_infra -----------------------------------------------------------


def test_reliable_queue_redelivery_and_registry():
    q = ReliableQueue(task_timeout_ms=100)
    q.push({"a": 1})
    first = q.pop(now_ms=0)
    assert first["id"] == "1-0" and first["delivered"] == 1
    assert q.pop(now_ms=50) is None
    redelivered = q.pop(now_ms=150)
    assert redelivered["delivered"] == 2
    assert q.ack(first["id"])
    assert q.times_delivered(first["id"]) >= 1

    reg = TaskRegistry()
    reg.register("TaskA", deadline=100)
    assert reg.key("TaskA") == "taska"
    assert not reg.should_stop("taska", now=50)
    assert reg.should_stop("taska", now=150)
    reg.register("TaskB", deadline=100)
    reg.cancel("TaskB")
    assert reg.should_stop("taskb", now=10)
    assert reg.live_tasks(now=10) == ["taska"]


def test_build_index_weighted_selection_and_coverage():
    assert weighted_harness_choice([{"name": "x", "weight": 0}]) is None
    picked = weighted_harness_choice([{"name": "x", "weight": 2}, {"name": "y", "weight": 0}])
    assert picked["name"] == "x"
    assert not build_ready({"fuzz": []}, ["fuzz"])
    assert build_ready({"fuzz": [{}]}, ["fuzz"])

    idx = BuildIndex()
    idx.add_build("t1", "FUZZER", "address", payload={"ok": True})
    assert idx.get_builds("t1", "FUZZER") == [{"ok": True}]
    with pytest.raises(ValueError):
        idx.add_build("t1", "FUZZER", "address", patch_id="p1")

    cov = FunctionCoverageMap()
    assert cov.update(harness="h", package="p", task_id="t", function_name="f",
                      function_paths=["b.c", "a.c"], total_lines=10, covered_lines=3)
    assert not cov.update(harness="h", package="p", task_id="t", function_name="f",
                          function_paths=["a.c", "b.c"], total_lines=10, covered_lines=2)
    assert cov.get(harness="h", package="p", task_id="t", function_name="f",
                   function_paths=["a.c", "b.c"]) == {"total_lines": 10, "covered_lines": 3}

    lines = region_lines_from_llvm([
        [1, 0, 3, 10, 1, 0, 0, 0],
        [5, 0, 7, 10, 0, 0, 0, 3],  # gap -> skipped
        [8, 0, 8, 10, 1, 0, 0, 1],  # expansion -> counted
    ])
    assert lines["total"] == {1, 2, 3, 8}
    assert lines["covered"] == {1, 2, 3, 8}
    expand = resolve_expansion(
        ("a.c", 1, 0, 1, 0),
        {("a.c", 1, 0, 1, 0): [[1, 0, 1, 0, 0, "a.c", 0, 1]]},
    )
    assert expand["total"] == frozenset({1})


def test_corpus_merge_hash_and_bot_helpers():
    res = merge_corpus({"a", "b"}, {"b"})
    assert res["local_only"] == {"a"} and res["push_remotely"] == {"a"}
    assert res["delete_locally"] == set()
    assert sample_corpus(["a", "b"], 0) == ["a", "b"]
    assert has_hashed_name_ok()

    assert builder_should_ack(4, max_tries=3)
    assert not builder_should_ack(2, max_tries=3)
    assert fuzzer_accept_crash(10) and not fuzzer_accept_crash(3 * 1024 * 1024)
    dedup = CrashDedupSet()
    assert dedup.add("p", "h", "t", "address", "#0  f") is True
    assert dedup.add("p", "h", "t", "address", "#0 f") is False
    assert exit_code_status(77)["status"] == "no_corpus"
    assert exit_code_status(124)["status"] == "timeout"
    assert exit_code_status(139)["signal"] == 11
    assert exit_code_status(0)["ok"] is True

    attrs = TelemetryAttributes(action_category="fuzzing", action_name="fuzz",
                                instance_id="i", task_metadata={"k": "v"})
    assert attrs.to_dict()["crs.action.category"] == "fuzzing"
    settings = resolve_settings({"timeout": 5})
    assert settings["timeout"] == 5 and settings["max_tries"] == 3
    jobs = derive_build_jobs("t1")
    assert {j["build_type"] for j in jobs} == {"FUZZER", "COVERAGE"}
    assert plan_fuzz_workers(9) == {"core_share": 9, "secondary_jobs": 3, "primary_cores": 6}


def has_hashed_name_ok() -> bool:
    from deepcode_security.fuzzing_infra import has_hashed_name

    return has_hashed_name("a" * 64) and not has_hashed_name("a" * 63)


# -- patch_platform ----------------------------------------------------------


def test_crete_actions_evaluator_and_reflector():
    assert make_action("sound")["variant"] == "sound"
    with pytest.raises(ValueError):
        make_action("nope")
    best = choose_best_action([make_action("wrong"), make_action("sound")])
    assert best["variant"] == "sound"

    stages = evaluate_patch_stages(
        apply=lambda: True, build=lambda: True, run_pov=lambda: True, run_tests=lambda: True
    )
    assert stages["variant"] == "sound"
    failed = evaluate_patch_stages(apply=lambda: True, build=lambda: False)
    assert failed["variant"] == "uncompilable" and failed["stage"] == "build"
    pov = evaluate_patch_stages(apply=lambda: True, build=lambda: True, run_pov=lambda: False)
    assert pov["variant"] == "vulnerable"

    text = reflect_last_action([make_action("wrong", diff="d", stdout="o", stderr="e")])
    assert "not a valid format" in text and "Stdout: o" in text
    assert reflect_last_action([make_action("sound")]) is None


def test_line_patch_protocol_and_pool_and_sarif():
    resp = (
        "<original_code>def f():\n    return 1</original_code>"
        "<code_lines_to_replace>a.py:1-2</code_lines_to_replace>"
        "<patched_code>def f():\n    return 2</patched_code>"
    )
    parsed = parse_line_range_patch(resp)
    assert parsed["ok"] and parsed["patch"]["file"] == "a.py"
    assert parsed["patch"]["start"] == 1 and parsed["patch"]["end"] == 2

    ctx = verify_line_context(parsed["patch"], ["def f():", "    return 1"])
    assert ctx["ok"] is True
    bad = verify_line_context({**parsed["patch"], "original": "def g():\n    return 9"}, ["def f():", "    return 1"])
    assert bad["ok"] is False

    ladder = check_patch_ladder(applicable=True, buildable=True, pov_ok=True, tests_ok=False, run_tests=False)
    assert ladder["ok"] and ladder["stages"]["tests"] is True
    ladder_fail = check_patch_ladder(applicable=True, buildable=True, pov_ok=False)
    assert not ladder_fail["ok"] and ladder_fail["reason"] == "pov still reproduces"

    pool = PatchPool()
    pool.add_patch("pov1", {"diff": "d1"})
    assert pool.is_pov_blocked("pov2") and not pool.is_pov_blocked("pov1")
    assert not pool.remove_patch("pov1", "passed")
    assert pool.remove_patch("pov1", "failed")
    assert submission_terminal("passed") and not submission_terminal("accepted")

    assert "pov-match-request-" == sarif_request_key("pov_match", "")
    assert sarif_match_action("MATCHED")["assessment"] == "correct"
    assert sarif_match_action("RETRIEVE")["next"] == "retriever"

    sched = schedule_round_robin(["a", "b"], last_variant="sound")
    assert sched["agents"] == [] and sched["early_exit"]
    assert len(schedule_round_robin(["a", "b"])["agents"]) == 2

    run = CreteRun(agents=("a", "b"))
    run.record("a", make_action("wrong"))
    run.record("b", make_action("compilable"))
    assert run.best()["variant"] == "compilable"


# -- code_intel_modules ------------------------------------------------------


def test_symbol_index_path_tree_coverage_and_graph():
    idx = SymbolIndex()
    idx.add_definition("foo", "file.c:10")
    assert idx.definitions("foo") == ["file.c:10"]
    assert idx.partial("fo") == ["foo"]
    assert decode_gtags_lines("7 @n 42-1,16-1,20") == [42, 43, 59, 60, 80]
    assert find_func_for_line([(1, "a"), (10, "b")], 12) == "b"
    assert disambiguate_definition([{"file": "a.c", "start": 1}])["ok"]
    amb = disambiguate_definition([{"file": "a.c"}, {"file": "b.c"}])
    assert not amb["ok"] and "multiple files" in amb["error"]

    tree = PathSuffixTree(["src/a.c", "src/b.c", "lib/unique.c"])
    assert tree.normalize_path("unique.c") == "lib/unique.c"
    assert tree.get_full_paths("src/a.c") == ["src/a.c"]

    long_text = "x" * 50_000
    trimmed = trim_tool_output(long_text, limit=100)
    assert len(trimmed) < 200 and "\n[...]\n" in trimmed

    lcov = "SF:src/a.c\nFNDA:2,foo\nDA:1,1\nDA:2,0\nend_of_record\n"
    parsed = parse_lcov(lcov)
    assert parsed["lines"] == {"src/a.c": [1]} and parsed["functions"]["src/a.c"]["foo"] == 2
    assert new_covered_lines([1, 2], [2, 3, 4]) == [3, 4]

    store = CoverageStore()
    input_id = store.store_hits(b"abc", [(1, "src/a.c", 5), (1, "src/a.c", 9)])
    assert store.covered_lines(1, "src/a.c") == [5, 9]
    again = store.store_hits(b"abc", [(1, "src/a.c", 5)])
    assert again == input_id
    assert len(store.dedup_frontiers([(1, "t", "c", input_id), (1, "t", "c", input_id)])) == 1

    graph = ReachabilityGraph()
    main = graph.node_desc("a.c", 1, 20, "main")
    sink = graph.node_desc("a.c", 30, 40, "sink")
    graph.add_edge(main, sink)
    frontier = graph.add_new_hits([main], input_id=7)
    assert sink in frontier and graph.frontier()[0]["target"] == sink
    assert graph.node_hit_score(main) >= 2
    assert graph.best_node_for_line([(1, 20, main), (30, 40, sink)], 33) == sink


def test_editor_patch_stack_and_crash_helpers():
    ed = Editor(files={"a.py": ["x=1", "y=2", "z=3"]})
    ed.apply_edit("a.py", 1, 2, ["y=20"])
    assert ed.files["a.py"] == ["x=1", "y=20", "z=3"]
    assert ed.fixup_line("a.py", 3) == 3
    assert ed.undo_last_patch() == {"total_edits": 0}
    assert ed.files["a.py"] == ["x=1", "y=2", "z=3"]
    diff = ed.rewrite_lines("a.py", 0, 1, ["x=10"])
    assert "x=10" in diff

    assert harness_accept_match(["a"]) and not harness_accept_match(["a", "b"])
    assert "dedup_token_length=5" in asan_options()
    token = crash_dedup_token("DEDUP_TOKEN: a/b\nDEDUP_TOKEN: c")
    assert token == "a|b==c"
    assert len(crash_dedup_token("plain")) == 64
    assert parse_crash_stack("Stack Frame #0 in foo\nStack Frame #1 bar") == ["foo", "bar"]
    assert len(crash_bucket_name("a/b")) == 40
    assert crash_bucket_name("ok|tok") == "ok|tok"
    assert static_result_limit([{"path": "/abs", "score": 9}, {"path": "rel", "score": 1}]) == [{"path": "rel", "score": 1}]
    assert sarif_fallback({"x": 1})["function"] == "unknown"
    assert plan_fuzz_workers(4)["primary_cores"] == 3


# -- fuzz_agent_loop ---------------------------------------------------------


def test_fuzz_agent_semantic_taxonomy_and_metrics():
    assert extract_symptom("SCARINESS: 10 (null-deref)\n") == "null-deref"
    assert extract_symptom("ERROR: AddressSanitizer: stack-overflow on x\n").startswith("ASAN-")
    assert extract_symptom("ERROR: libFuzzer: timeout after 25s\n").startswith("libFuzzer-")

    no_compile = classify_semantic_error(fuzzlog="", compile_ok=False, crashed=False, cov_increased=None)
    assert no_compile.err_type == SEMANTIC_NOT_APPLICABLE
    ok = classify_semantic_error(fuzzlog="", compile_ok=True, crashed=False, cov_increased=True)
    assert ok.err_type == SEMANTIC_NO_ERR and not ok.has_err
    leak = classify_semantic_error(fuzzlog="LeakSanitizer: leak detected", compile_ok=True, crashed=True, cov_increased=None)
    assert leak.err_type == SEMANTIC_FP_MEMLEAK
    timeout = classify_semantic_error(fuzzlog="ERROR: libFuzzer: timeout after 25s", compile_ok=True, crashed=True, cov_increased=None)
    assert timeout.err_type == SEMANTIC_FP_TIMEOUT
    null = classify_semantic_error(fuzzlog="SCARINESS: 10 (null-deref)", compile_ok=True, crashed=True, cov_increased=None)
    assert null.err_type == SEMANTIC_NULL_DEREF
    desc, detail = leak.error_info()
    assert "Memory leak" in desc and detail == []
    stackerr = SemanticError("FP_TARGET_CRASH", "SEGV", crash_stacks=[["#0 f"]])
    assert stackerr.error_detail()[0] == "Crash stacks:"

    metrics = compute_coverage_metrics(covered_lines=50, total_lines=100, baseline_covered=20)
    assert metrics["coverage"] == 50.0 and metrics["line_coverage_diff"] == 30.0
    summary = score_trials([
        {"compile_ok": True, "crash_type": "SEGV", "coverage": 40.0},
        {"compile_ok": False, "crash_type": "", "coverage": 10.0},
    ])
    assert summary["compile_rate"] == 0.5 and summary["best_coverage"] == 40.0

    tools = ToolDispatch("agent", {"search": lambda q: f"hit {q}"})
    assert tools.dispatch("search", q="x") == "hit x"
    assert tools.log_prompt(1, "p").startswith("<CHAT PROMPT:ROUND 01>")
    assert tools.remaining_rounds(1) == 2
    assert role_contract("prototyper")["output_tags"] == ["fuzz target", "build script"]
    assert validate_role_output("prototyper", "<fuzz target>x</fuzz target>") == ["missing <build script>"]


# -- artiphishell_tools ------------------------------------------------------


def test_artiphishell_asan_dyva_and_testguy():
    sample = (
        "ERROR: AddressSanitizer: heap-buffer-overflow\n"
        "    #0 0x4f2a1b in copy src/buf.c:42:5\n"
        "    #1 0x4f2b2c in main src/main.c:10\n"
        "    #2 0x4f2c3d in libc_start libc.so.6\n"
    )
    frames = parse_asan_frames(sample)
    assert frames[0]["src_loc"] == "src/buf.c:42" and frames[0]["line"] == 42
    assert frames[2]["type"] == "binary"
    summary = summarize_asan_report(sample)
    assert summary["source_frames"] == 2 and summary["top_source"] == "src/buf.c:42"

    cpv = {"harness": ["h1"], "consistent_sanitizers": ["address"],
           "dedup_tokens": {"top": ["t1"]}}
    poi_ok = {"cp_harness_name": "h1", "consistent_sanitizers": ["address", "memory"],
              "additional_information": {"asan_report_data": {"dedup_tokens": {"top": ["t1"]}}}}
    assert cpv_matches_poi(cpv, poi_ok)
    assert not cpv_matches_poi(cpv, {**poi_ok, "cp_harness_name": "h2"})

    errors = validate_root_cause({"locations": [{"file": "a.c", "start_line": 1, "end_line": 30}]})
    assert errors and "spans 30 lines" in errors[0]
    assert validate_root_cause({"locations": [{"file": "a.c", "start_line": 1, "end_line": 5}]}) == []

    assert manager_stage_for("taint") == "preprocess" and manager_stage_for("seed") == "postprocessor"
    assert _tester_for_language("Java") == "Tester4Java" and _tester_for_language("cobol") is None
    assert parse_test_output("./x (Wstat: 0 Tests: 12 Failed: 2)") == {"tests": 12, "failed": 2}
    assert _testguy_metadata("r", "p", {"tests": 1})["run_script"] == "r"
    assert grammar_guy_plan(["f1", "f2"], ["f1"])["refine_for"] == ["f2"]
    assert symcts_plan()["engine"] == "symcc"
    assert coverage_guy_summary(["a"])["files"] == 1
    assert poiguy_pick_top([{"score": 1}, {"score": 5}], limit=1)[0]["score"] == 5


# -- MCP + CLI ---------------------------------------------------------------


def test_r5_mcp_tools_and_cli(tmp_path):
    mcp_dir = str(Path(__file__).resolve().parent.parent / "deepcode_security" / "mcp_servers")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    from deepcode_security.mcp_servers import bounty_mcp as bm

    tools = {t.name: t for t in bm.mcp._tool_manager.list_tools()}
    for name in (
        "bounty_fuzzing_infra",
        "bounty_patch_platform",
        "bounty_code_intel",
        "bounty_fuzz_agent_loop",
        "bounty_artiphishell",
    ):
        assert name in tools, name

    def call(name: str, action: str, payload: dict | None = None) -> dict:
        return json.loads(tools[name].fn(action, json.dumps(payload or {})))

    assert call("bounty_fuzzing_infra", "exit-code", {"returncode": 124})["status"]["status"] == "timeout"
    assert call("bounty_patch_platform", "choose-best", {"actions": [{"variant": "wrap"}]})["ok"] is False
    xml_patch = (
        "<original_code>a\nb</original_code>"
        "<code_lines_to_replace>x.c:1-2</code_lines_to_replace>"
        "<patched_code>a\nc</patched_code>"
    )
    parsed = call("bounty_patch_platform", "parse-line-patch", {"text": xml_patch})
    assert parsed["ok"] is True and parsed["patch"]["file"] == "x.c"
    assert call("bounty_code_intel", "decode-gtags", {"loc_desc": "7 @n 3-1"})["lines"] == [3, 4]
    assert call("bounty_fuzz_agent_loop", "symptom", {"fuzzlog": "SCARINESS: 10 (null-deref)\n"})["symptom"] == "null-deref"
    assert call("bounty_artiphishell", "testguy-dispatch", {"language": "c"})["tester"] == "Tester4C"

    script = Path(__file__).resolve().parent.parent / "scripts" / "codemender_tools.py"
    proc = subprocess.run(
        [sys.executable, str(script), "libcrs-check", "resource", "--cpuset", "0", "--memory", "1G"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0
