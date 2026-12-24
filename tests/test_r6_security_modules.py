"""R6 security-agent learnings tests: fuzzgen_toolkit, roboduck_agents,
userspace_orchestration, artiphishell_extra, wiring + bounty MCP tools."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from deepcode_security.artiphishell_extra import (
    apply_grammar_changes,
    beta_prior_score,
    changed_index_functions,
    cluster_crashes,
    function_signature_key,
    grammar_status,
    hunks_overlapping_range,
    identify_target,
    normalize_telemetry_attrs,
    parse_grammar_changes,
    parse_linker_errors,
    parse_tri_state,
    rank_code_blocks,
    replay_consistency,
    sarif_precheck,
    score_code_block,
    semgrep_weight,
    split_configurations,
)
from deepcode_security.fuzzgen_toolkit import (
    AnalysisResult,
    BuildResult,
    RunResult,
    aggregate_benchmark,
    best_analysis_result,
    best_result,
    builder_for_language,
    classify_compile_error,
    estimate_tokens,
    extract_c_diagnostics,
    extract_jvm_errors,
    extract_rust_errors,
    fix_instructions,
    fix_temperature,
    is_retryable_error,
    parse_code_block_by_marker,
    parse_triage_text,
    pick_longest_candidate,
    post_process_generated_code,
    render_prompt_with_budget,
    retry_delay_seconds,
    select_examples,
    strip_code_blocks,
    strip_corpus_script,
)
from deepcode_security.roboduck_agents import (
    P2Gate,
    SpendLimiter,
    analyze_priority,
    branch_flip_decision,
    branch_flip_priority,
    cap_tool_result,
    compress_messages,
    decoder_may_terminate,
    dedupe_decision,
    dedupe_options,
    encoder_may_terminate,
    normalize_probabilities,
    parse_xml_fields,
    patch_failure_nudge,
    pov_outcome,
    reasoning_effort_for_model,
    sanity_check_patch_path,
    tool_error_message,
    triage_budget_plan,
    work_desc,
)
from core.userspace_orchestration import (
    CrashCollector,
    artifacts_for_mode,
    attribute_submission,
    bootstrap_mode,
    build_c_llm_mutator_prompt,
    core_num_for_per_cp_services,
    first_bug_latency_s,
    next_fuzzer_mode,
    parse_byte_array,
    parse_dockerfile_workdir,
    parse_fuzzer_log_line,
    reachability_policy,
    sanitizer_flags,
    seed_origin_index,
    validate_cp_config,
)

# -- fuzzgen_toolkit ---------------------------------------------------------


def test_fuzzgen_error_extraction_prompt_budget_and_results():
    log = (
        "In file included from src/a.c:1:\n"
        "src/a.c:10:5: error: no member named 'foo' in 'struct bar'\n"
        "src/a.c:12:1: error: unknown type name 'size_t'\n"
        "undefined reference to `helper_fn'\n"
        "2 errors generated.\n"
    )
    classes = classify_compile_error(log)
    assert classes["no_member"] == "struct bar" or "bar" in classes["no_member"]
    assert "unknown_type" in classes and classes["undefined_ref"] == "helper_fn"
    diags = extract_c_diagnostics(log, "a.c")
    assert any(d["severity"] == "error" for d in diags)
    assert extract_jvm_errors("Foo.java:1: error: bad\nERROR:__main__:Building fuzzers failed.") == [
        "Foo.java:1: error: bad"
    ]
    assert extract_rust_errors("error[E0001]: x\nerror: could not compile") == ["error[E0001]: x"]
    instr = fix_instructions(classes, language="c")
    assert any("standard library" in i for i in instr)
    assert fix_temperature(0) == 0.5 and fix_temperature(3) == 0.38
    assert pick_longest_candidate([("a", "aa"), ("b", "bbbb")]) == ("b", "bbbb")

    text = "notes\n```c\nint LLVMFuzzerTestOneInput(){return 0;}\n```\n</solution>\nmore"
    assert "LLVMFuzzerTestOneInput" in strip_code_blocks(text)
    marked = parse_code_block_by_marker("<solution>\nint f(){}\n</solution>\n<solution>\nint LLVMFuzzerTestOneInput(){}\n</solution>")
    assert "LLVMFuzzerTestOneInput" in marked
    assert parse_triage_text("False because driver")["verdict"] == "DRIVER"
    assert parse_triage_text("True")["verdict"] == "PROJECT"
    assert parse_triage_text("dunno")["verdict"] == "-"

    ex = [("p" * 100, "s" * 100, f"t{i}") for i in range(10)]
    picked = select_examples(ex, prompt_size=100, context_window=160)
    assert len(picked) <= 1
    rendered = render_prompt_with_budget("prim", "prob", ["e1", "e2"], context_window=8000)
    assert "<error>" in rendered and "<prim>" not in rendered
    assert render_prompt_with_budget("p", "q", [], context_window=8000) == "p\nq\n"
    assert post_process_generated_code("int f(){}", language="c").startswith("#include <stdio.h>")
    assert "System.out" not in post_process_generated_code("System.out.println(1);\nclass A{}", language="jvm")
    assert builder_for_language("jvm") == "DefaultJvmTemplateBuilder"
    with pytest.raises(ValueError):
        builder_for_language("cobol")
    assert estimate_tokens("abcd" * 10) >= 1
    assert retry_delay_seconds(0) >= 6
    assert is_retryable_error("RateLimitError", api_errors=("RateLimitError",))

    agg = aggregate_benchmark([{"compiles": True, "coverage": 10.0}, {"crashes": True, "coverage": 30.0}])
    assert agg["trial_count"] == 2 and agg["coverage"] == 30.0
    assert aggregate_benchmark([])["build_success_rate"] == 0.0
    assert build_result_ok()

    a = AnalysisResult(run=RunResult(crashes=True), feasible=True)
    b = AnalysisResult(run=RunResult(crashes=False))
    assert best_analysis_result([b, a]) is a
    assert best_result([RunResult(coverage=1.0), RunResult(coverage=2.0)]).coverage == 2.0
    assert strip_corpus_script("<results>```python\nprint(1)\n```</results>") == "print(1)"
    assert strip_corpus_script("") == "import os"


def build_result_ok() -> bool:
    br = BuildResult(compiles=True, binary_exists=True, is_function_referenced=True)
    d = br.to_dict()
    return d["success"] is True and d["schema_version"] == 1


# -- roboduck_agents ---------------------------------------------------------


def test_roboduck_agent_loop_helpers():
    msgs = [{"role": "system"}, {"role": "user"}, {"role": "assistant"}, {"role": "tool"},
            {"role": "assistant"}, {"role": "tool"}, {"role": "assistant"}]
    compressed = compress_messages(msgs)
    assert compressed[0] == {"role": "system"}
    assert compressed[2]["content"].startswith("[some messages were removed")
    assert compressed[3]["role"] == "assistant"

    assert tool_error_message("json") == "ERROR: failed to decode tool arguments as proper JSON"
    assert "Available tools: a,b" in tool_error_message("undefined", "x", available=["a", "b"])
    assert cap_tool_result("z" * 50_000)["error"].startswith("Tool call output was too large")
    assert cap_tool_result("ok") == "ok"

    parsed = parse_xml_fields("<summary>\nhello\n</summary>\n<patch>\ncode\n</patch>", {"summary": {}, "patch": {}})
    assert parsed["summary"] == "hello" and parsed["patch"] == "code"
    assert normalize_probabilities({"a": 2, "b": 2}) == {"a": 0.5, "b": 0.5}
    opts = dedupe_options(["vuln one", "vuln two"])
    assert opts[2].startswith("new vulnerability")
    dec = dedupe_decision({"0": 0.2, "2": 0.8}, new_key=2)
    assert dec["new"] is True and dec["duplicate_of"] is None
    assert dedupe_decision({"0": 0.9, "2": 0.1})["duplicate_of"] == 0
    plan = triage_budget_plan()
    assert [p["max_iters"] for p in plan] == [30, 10, 1]

    assert branch_flip_decision(classifier_prob=0.9, statically_reachable=False, flips_used=0, age_seconds=1300)["proceed"]
    assert not branch_flip_decision(classifier_prob=0.9, statically_reachable=True, flips_used=0, age_seconds=1300)["proceed"]
    assert not branch_flip_decision(classifier_prob=0.6, statically_reachable=False, flips_used=0, age_seconds=1300)["proceed"]
    assert branch_flip_priority(4.0) == 0.75

    assert decoder_may_terminate(parsed=True, debugged=True)
    assert not decoder_may_terminate(parsed=True, debugged=False)
    assert encoder_may_terminate(qualifying_queries=10, decoder_tested=True)
    assert not encoder_may_terminate(qualifying_queries=9, decoder_tested=True)
    assert pov_outcome(success=True, confirmed=False)["success"] is False
    assert pov_outcome(success=True, confirmed=True)["success"] is True

    assert sanity_check_patch_path("fuzz_target.c")["ok"] is False
    assert sanity_check_patch_path("src/bug.c")["ok"] is True
    assert patch_failure_nudge(4) is not None and patch_failure_nudge(3) is None

    desc = work_desc("PATCH_VULN")
    assert desc.attempts == 5 and desc.timeout_s == 7200
    assert analyze_priority(0.8) == 0.2
    assert reasoning_effort_for_model("o4-mini") == "high"
    assert reasoning_effort_for_model("claude-3-7-thinking") == "medium"


def test_roboduck_spend_limiter_and_quantile_gate():
    import asyncio

    limiter = SpendLimiter({"x": {"max": 2, "deposit": 1}})
    r1 = asyncio.run(limiter.reserve("x"))
    assert r1["ok"] and r1["deposit"] == 1
    limiter.settle("x", deposit=1, actual=0.5)
    assert limiter.can_afford("x")
    limiter.spend["x"] = 2
    assert not limiter.can_afford("x")
    assert asyncio.run(limiter.reserve("x"))["ok"] is False

    gate = P2Gate(q=0.8, floor=0.1)
    results = [gate.add(v) for v in [0.1, 0.2, 0.3, 0.4, 0.5, 0.9]]
    assert results[-1] is True and results[0] is False


# -- userspace_orchestration -------------------------------------------------


def test_userspace_orchestration_helpers():
    assert bootstrap_mode(True, False) == "delta"
    assert bootstrap_mode(False, False) == "full"
    assert next_fuzzer_mode("libafl") == "afl"
    assert next_fuzzer_mode("afl") == "libfuzzer"
    assert core_num_for_per_cp_services(4) == 0
    assert core_num_for_per_cp_services(16) == 2
    assert "fsanitize=address" in sanitizer_flags("address")
    assert "fsanitize=memory" in sanitizer_flags("memory")
    assert artifacts_for_mode("symcc") == ["cc_wrapper", "cxx_wrapper", "libsymcc-rt.so", "concolicd"]
    assert artifacts_for_mode("libfuzzer") == []
    assert parse_dockerfile_workdir("FROM x\nWORKDIR /src/app\n") == "/src/app"

    policy = reachability_policy({"h1": "strong", "h2": "weak", "h3": "unreachable"})
    assert policy["disabled"] == ["h2", "h3"]
    policy2 = reachability_policy({"h2": "weak", "h3": "unreachable"})
    assert policy2["disabled"] == ["h3"]

    collector = CrashCollector(max_checksums=2, batch_size=10)
    assert collector.add("h", b"12345") is True
    assert collector.add("h", b"12345") is False
    assert collector.add("h", b"678901") is True
    assert collector.batches and len(collector.flush()) == 0

    prompt = build_c_llm_mutator_prompt(harness_source="int LLVMInputTest(){}", corpus_sample=b"\x01\x02")
    assert "explore all the code paths" in prompt and "0x0102" in prompt
    assert parse_byte_array("1 255 0") == b"\x01\xff\x00"
    assert parse_byte_array("not bytes") is None

    line = "info harness=h1 coverage=12.5 exec_sec=100.0"
    assert parse_fuzzer_log_line(line) == {"harness": "h1", "coverage": 12.5, "exec_sec": 100.0}
    events = [
        {"ts": 100.0, "action": "fuzzer_manager", "msg": "init"},
        {"ts": 160.0, "action": "crash_collector", "msg": "->New Crash<- h1"},
    ]
    assert first_bug_latency_s(events) == 60.0
    assert validate_cp_config({"oss_fuzz_path": "/o", "cp_name": "c", "cp_src_path": "/s", "mode": "full", "task_id": "t"}) == []
    assert validate_cp_config({"mode": "bogus"})

    idx = seed_origin_index([{"data": "abc", "origin": "fuzzing", "harness_id": "h9"}])
    hit = attribute_submission({"msg": "submission:" + json.dumps({"data": "abc"})}, idx)
    assert hit["matched"] and hit["origin"] == "fuzzing"


# -- artiphishell_extra ------------------------------------------------------


def test_artiphishell_extra_helpers():
    scored = score_code_block([{"name": "gets", "weight": 8.0}, {"name": "semgrep", "weight": 10.0}])
    assert scored["priority_score"] == 18.0
    assert score_code_block([{"name": "gets", "weight": 8.0}], is_test=True)["priority_score"] == 0.0
    ranked = rank_code_blocks([{"priority_score": 0.0}, {"priority_score": 5.0}, {"priority_score": 9.0}])
    assert [r["priority_score"] for r in ranked] == [9.0, 5.0]
    assert semgrep_weight("ERROR") == 10.0 and semgrep_weight("INFO", is_negative=True) == -2.0

    assert grammar_status("<coverage_status>fully covered</coverage_status>")["terminal"] is True
    changes = parse_grammar_changes(
        "<grammar_report><change><type>modify</type><line><start>2</start><end>2</end></line>"
        "<grammar>new_rule</grammar></change></grammar_report>"
    )
    assert changes and changes[0]["type"] == "modify"
    assert apply_grammar_changes(["a", "b", "c"], changes) == ["a", "new_rule", "c"]

    diff = "--- a/x.c\n+++ b/x.c\n@@ -1,3 +1,4 @@\n a\n+b\n c\n@@ -20,1 +21,1 @@\n-z\n+y\n"
    kept = hunks_overlapping_range(diff, 1, 5)
    assert "+b" in kept and "+y" not in kept
    assert parse_tri_state("Maybe, uncertain")["verdict"] == "Maybe"
    assert sarif_precheck({"runs": []})["verdict"] == "FP"
    assert sarif_precheck({"runs": [{"results": [{}]}]})["ok"] is True

    assert identify_target({"a", "b"} | {"configure.ac", "png.c", "png.h", "libpng-config.in"})["target"] == "libpng"
    assert not identify_target({"a"})["matched"]
    assert function_signature_key("a.c", 1, 2, "int f()") == "a.c:1:2::int f()"
    changed = changed_index_functions({"src": ["a.json", "b.json"]}, {"src": ["b.json", "c.json"]})
    assert changed == ["src/c.json"]
    assert changed_index_functions({"src": ["a.json"]}, {"src": ["a.json", "b.json"]}, was_directly_compiled=["src/b.json"], base_build_failed=True) == []

    replay = replay_consistency([["address", "undefined"], ["address"]])
    assert replay["consistent"] == ["address"] and replay["inconsistent"] == ["undefined"]
    assert parse_linker_errors("x.c:1: undefined reference to `foo'\ny.c:2: undefined reference to `bar'") == ["foo", "bar"]
    assert beta_prior_score(2, 2) == 0.75
    assert beta_prior_score(0, 0) == 0.0

    clusters = cluster_crashes(dedup_tokens={"pov1": ["t1"], "pov2": ["t1"], "pov3": ["t2"]})
    assert ["pov1", "pov2"] in clusters and ["pov3"] in clusters
    split = split_configurations(arches=["x86_64"], sanitizers=["address", "undefined"], harnesses=["h1"])
    assert split["num_build_configs"] == 2
    assert normalize_telemetry_attrs({"a": {"k": 1}, "b": 3})["a"] == '{"k": 1}'
    assert normalize_telemetry_attrs({"b": 3})["b"] == "3"


# -- wiring + MCP ------------------------------------------------------------


def test_r6_wiring_and_mcp_tools(tmp_path):
    import asyncio

    from core.harness.tools.patch import ApplyPatchTool

    tool = ApplyPatchTool(str(tmp_path), diagnostics=lambda *a, **k: [])
    result = asyncio.run(
        tool.execute(
            patch="*** Begin Patch\n*** Add File: fuzz_target.c\n+int LLVMFuzzerTestOneInput(){}\n*** End Patch\n"
        )
    )
    assert result.startswith("Error:") and "fuzzer harness files is prohibited" in result

    mcp_dir = str(Path(__file__).resolve().parent.parent / "deepcode_security" / "mcp_servers")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    from deepcode_security.mcp_servers import bounty_mcp as bm

    tools = {t.name: t for t in bm.mcp._tool_manager.list_tools()}
    for name in (
        "bounty_fuzzgen_toolkit",
        "bounty_roboduck_agent",
        "bounty_userspace_orchestration",
        "bounty_artiphishell_extra",
    ):
        assert name in tools, name

    def call(name: str, action: str, payload: dict | None = None) -> dict:
        return json.loads(tools[name].fn(action, json.dumps(payload or {})))

    assert call("bounty_fuzzgen_toolkit", "fix-temperature", {"fix_id": 2})["temperature"] == 0.42
    assert call("bounty_roboduck_agent", "patch-path", {"path": "fuzzer_harness.c"})["ok"] is False
    assert call("bounty_userspace_orchestration", "sanitizer-flags", {"sanitizer": "memory"})["flags"].startswith("-fsanitize=memory")
    assert call("bounty_artiphishell_extra", "tri-state", {"text": "Yes"})["tri"]["verdict"] == "Yes"
