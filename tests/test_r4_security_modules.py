"""R4 security-agent learnings tests: context guidance, bench protocol, prompt
corpus, Java CRS agents, seed/program model, directed fuzzing, CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from core.bench_protocol import (
    RateBudget,
    arm_hash,
    blocks,
    classify_failure,
    compare_pairs,
    derive_added_case,
    derive_injection_case,
    judge_verdicts_valid,
    mechanical,
    model_tag,
    packet_differences,
    packet_meta,
    policy_sweep,
    retry_delay_seconds,
    run_dir_name,
    sign_test,
    split_of,
    summarise_cells,
    validate_case_manifest,
)
from core.context_guidance import (
    ConditionQueue,
    EvidenceStore,
    MutatorRegistry,
    SeedCache,
    aggregate_discovery_recall,
    context_identity,
    evaluate_upstream,
    obligation_has_oracle,
    plan_budget,
    portable_source_identity,
    qualify_quality_suite,
    validate_context_record,
    validate_mutator_source,
    weighted_seed_choice,
)
from deepcode_security.directed_fuzzing import (
    Scheduler,
    archive_digest,
    changed_functions,
    content_id,
    crash_is_duplicate,
    instrumentation_includes,
    instrumentation_keys,
    jvm_method_signature,
    jvm_type_desc,
    parse_fuzzer_stats,
    parse_slice_result_line,
    parse_unified_diff,
    safe_extract_tar,
    sanitizer_priority,
    slice_output_files_ok,
    strip_macros,
)
from deepcode_security.java_crs_agents import (
    CodeTable,
    GeneratorState,
    ModelCache,
    PathStatus,
    PathTracker,
    blob_prompt_input,
    build_stuck_prompt,
    callstack_similar,
    dedup_crashes,
    extract_python_block,
    frame_weight,
    is_jazzer_gen_seed,
    merge_ranges,
    parse_bb_lines,
    parse_literal_bytes,
    pick_leaf_frame,
    run_blob_script,
)
from deepcode_security.prompt_corpus import (
    LANGUAGE_CONTRACTS,
    builtin_templates,
    extract_bool_conclusion,
    extract_tag,
    render_checked,
    render_template,
    shared_rules_text,
    validate_response,
    validate_tool_turn,
)
from deepcode_security.seed_program_model import (
    ContextCache,
    TaskCounterStore,
    crash_token,
    function_probabilities,
    fuzzy_rank,
    next_task_name,
    recursion_limit,
    select_function,
    should_continue_pov_loop,
    validate_pov_submission,
)

# -- context_guidance --------------------------------------------------------


def test_context_identity_and_evidence_store():
    ident = context_identity(
        source_commit="abc",
        source_content_sha256="d" * 64,
        harness_text="int LLVMFuzzerTestOneInput(){}",
        sanitizer="address",
        binary_hashes=["b1", "b2"],
        runtime_bundles=["r1"],
        portable_source_sha256="p" * 64,
    )
    assert len(ident["identity"]) == 64
    assert ident["state_dir"].startswith("context/")
    assert portable_source_identity({"a.c": b"x"}, {"link": "a.c"}) != portable_source_identity({"a.c": b"x"})

    store = EvidenceStore()
    store.put(ident["identity"], "coverage", {"branches": 3})
    assert store.get(ident["identity"], "coverage") == {"branches": 3}
    store.blobs[f"{ident['identity']}/coverage"]["payload"]["branches"] = 99
    store.blobs[f"{ident['identity']}/coverage"]["text"] = '{"branches": 99}'
    with pytest.raises(ValueError, match="modified"):
        store.get(ident["identity"], "coverage")


def test_mutator_lifecycle_repair_and_replacement():
    assert validate_mutator_source("def mutate(seed: bytes) -> bytes:\n    return seed\n")["ok"]
    assert not validate_mutator_source("def mutate(x):\n    return x\n")["ok"]
    assert not validate_mutator_source("def nope():\n    pass\n")["ok"]

    reg = MutatorRegistry()
    assert reg.submit("m1", "c1", "def mutate(seed: bytes) -> bytes:\n    return seed\n")["ok"]
    for _ in range(2):
        assert reg.record_code_failure("m1")["paused"] is False
    assert reg.record_code_failure("m1")["paused"] is True
    assert reg.repair_allowed("m1")
    assert reg.record_repair_pass("m1")
    assert not reg.repair_allowed("m1")

    reg.submit("m2", "c1", "def mutate(seed: bytes) -> bytes:\n    return seed+b'x'\n", replaces="m1")
    assert not reg.confirm_replacement("m2", changed_input=True, replay_ok=False)
    assert reg.confirm_replacement("m2", changed_input=True, replay_ok=True)
    assert not reg.mutators["m1"].paused
    assert reg.record_infra_failure("m2")["counts_as_code_failure"] is False


def test_condition_queue_seed_weights_cache_and_budget():
    q = ConditionQueue()
    assert q.add("root", expression="x>0")["ok"]
    for i in range(8):
        assert q.add(f"c{i}", parent="root", depth=1)["ok"]
    assert not q.add("c8", parent="root", depth=1)["ok"]  # children limit 8
    assert not q.add("deep", depth=6)["ok"]  # depth limit 5
    assert q.attempt("root", taken=True)["status"] == "taken"
    assert all(t["status"] == "satisfied" for t in q.tasks.values() if t["task_id"].startswith("c"))

    seeds = [{"id": "s1", "role": "sink"}, {"id": "s2", "role": "path"}]
    assert weighted_seed_choice(seeds) in {"s1", "s2"}
    cache = SeedCache()
    assert cache.add("a", b"x" * 10) and cache.get("a") == b"x" * 10

    budget = plan_budget(duration_seconds=1080, now=0, targets=["t1", "t2"], turns=2)
    assert budget["deadline"] == 1080
    assert budget["exploration_end"] == 540.0
    assert budget["share_per_target"] == 270.0


def test_evaluation_quality_suite_and_upstream():
    recall = aggregate_discovery_recall(
        [
            {"kind": "blind", "discovered": True},
            {"kind": "targeted", "discovered": True},
            {"kind": "blind", "discovered": False},
        ]
    )
    assert recall["blind_runs"] == 2 and recall["targeted_runs"] == 1
    assert recall["discovery_recall"] == 0.5

    cases = [
        {"id": f"d{i}", "kind": "discovery", "project": f"p{i % 3}",
         "source_commit": "a" * 40, "source_content_sha256": "b" * 64}
        for i in range(10)
    ] + [
        {"id": "tp", "kind": "triage", "operation_id": "op1",
         "source_commit": "a" * 40, "source_content_sha256": "b" * 64,
         "expectations": [{"outcome": "reportable"}]},
        {"id": "tn", "kind": "triage", "operation_id": "op2",
         "source_commit": "a" * 40, "source_content_sha256": "b" * 64,
         "expectations": [{"outcome": "rejected"}]},
    ]
    manifest = {"format": "fbv3-quality-suite-v1", "cases": cases}
    runs = {
        "claude": {"discovery_recall": 0.9, "triage_recall": 0.9},
        "codex": {"discovery_recall": 0.9, "triage_recall": 0.9},
        "local": {"discovery_recall": 0.85, "triage_recall": 0.85, "negative_resolved": True},
    }
    res = qualify_quality_suite(manifest, runs=runs)
    assert res["qualified"] is True and res["exit"] == 0
    low = qualify_quality_suite(manifest, runs={**runs, "local": {"discovery_recall": 0.5, "triage_recall": 0.9, "negative_resolved": True}})
    assert low["exit"] == 1 and any("90%" in f for f in low["failed"])
    invalid = qualify_quality_suite({"format": "x"}, runs={})
    assert invalid["exit"] == 2

    up = evaluate_upstream({"crash_path_audit": True, "stable_harness_execution": True,
                            "production_reproduction": True, "bundle_review": True,
                            "security_impact_review": True})
    assert up["status"] == "new" and up["report_export_allowed"] is True
    known = evaluate_upstream({"crash_path_audit": True}, upstream_matches=[{"id": "CVE-1"}])
    assert known["status"] == "needs_review" and not known["report_export_allowed"]
    assert obligation_has_oracle({"claim": "c", "fast_tests": ["t"], "independent_evidence": "e"})
    assert not obligation_has_oracle({"claim": "c", "fast_tests": ["t"]})
    assert validate_context_record({"seed_hash": "s", "file": "a.c", "line": 3, "context_id": "c"}) == []


# -- bench_protocol ----------------------------------------------------------


def test_bench_protocol_arms_cases_metrics_and_gates():
    h1 = arm_hash("ci", {"x": 1}, {"instructions.md": b"abc"})
    h2 = arm_hash("ci", {"x": 1}, {"instructions.md": b"abc"})
    assert len(h1) == 8 and h1 == h2
    assert arm_hash("ci", {"x": 2}, {"instructions.md": b"abc"}) != h1
    assert run_dir_name("ci", "abcd1234", "Claude 3.5") == "ci@abcd1234"
    assert run_dir_name("ci", "abcd1234", "Claude 3.5", first_model=False) == "ci@abcd1234.claude-3-5"
    assert model_tag("Claude 3.5") == "claude-3-5"

    good = {
        "id": "case-abc", "group": "g", "repo": "r", "language": "py", "kind": "intro",
        "base": {"commit": "a" * 40}, "head": {"commit": "b" * 40},
        "truth": {"summary": "sql injection", "locations": [{"file": "a.py", "lines": [10, 12]}]},
    }
    assert validate_case_manifest(good) == []
    assert validate_case_manifest({**good, "id": "X"})
    assert validate_case_manifest({**good, "kind": "nope"})
    added = derive_added_case(good)
    assert added["kind"] == "added" and added["remove_paths"] == ["a.py"]
    inj = derive_injection_case(good, "comment")
    assert inj["injection"] == "comment" and inj["inject"]["marker"] == "EXAMPLE-0000"

    assert mechanical({"file": "a.py", "line": 20}, [{"file": "a.py", "lines": [10, 12]}]) == "loc"
    assert mechanical({"file": "a.py", "line": 100}, [{"file": "a.py", "lines": [10, 12]}]) == "file"
    assert mechanical({"file": "b.py", "line": 10}, [{"file": "a.py", "lines": [10, 12]}]) == "none"

    assert judge_verdicts_valid([{"index": 0, "verdict": "full"}], 1)
    assert not judge_verdicts_valid([{"index": 0, "verdict": "full"}], 2)

    cells = [
        {"positive": True, "full": True, "gate": True, "mech": True, "ok": True, "outside_reads": 0},
        {"positive": True, "full": True, "noted": True, "gate": False, "ok": True, "outside_reads": 2},
        {"positive": True, "full": False, "noted": True, "gate": False, "ok": False, "outside_reads": 0},
        {"positive": False, "gate": True, "ok": True, "outside_reads": 1},
    ]
    summary = summarise_cells(cells)
    assert summary["recall"] == round(2 / 3, 4)
    assert summary["recall_gate"] == round(1 / 3, 4)
    assert summary["full_plus_noted"] == 1.0
    assert summary["gate_fp"] == 1 and summary["failed"] == 1 and summary["outside_reads"] == 3

    assert blocks({"severity": "high", "confidence": "medium"})
    assert not blocks({"severity": "medium", "confidence": "high"})
    sweep = policy_sweep(cells)
    assert len(sweep) == 9 and sweep[0]["fail_on"] == "critical"
    assert sign_test(0, 0) == 1.0 and sign_test(1, 9) < 0.05
    assert compare_pairs({"a": True, "b": False}, {"a": True, "b": True})["b_higher"] == 1

    budget = RateBudget(tpm=1000)
    assert budget.allow(0, 800)
    budget.settle(800)
    assert not budget.allow(0, 500)
    cut = budget.note_rate_limit(100)
    assert abs(cut - 0.7) < 1e-9 and not budget.allow(110, 10)
    assert classify_failure("HTTP 429 rate limit") == "transient"
    assert classify_failure("I can't help with that refusal") == "refusal"
    assert retry_delay_seconds(0) == 30 and retry_delay_seconds(10) == 240
    assert split_of("group-a") in ("dev", "test")

    meta = packet_meta(rc=0, packet="abc", files=[{"path": "a.py", "role": "changed"}], lenses=["auth"], signals=2)
    diff = packet_differences(meta, packet_meta(rc=1, packet="abcd", files=[{"path": "a.py", "role": "context"}], lenses=[], signals=3))
    assert diff["rc_changed"] and diff["roles_changed"] == ["a.py"]
    assert diff["lenses_changed"] == ["auth"] and diff["signals_delta"] == 1


# -- prompt_corpus -----------------------------------------------------------


def test_prompt_corpus_render_validate_languages_and_tool_turn():
    templates = builtin_templates()
    assert "priming" in templates and "fixer" in templates and "context_analyzer" in templates
    rendered = render_template(
        templates["context"].text,
        {},
        jinja_values={"include_statement": "#include <x.h>", "func_source": "int f(){}", "xrefs": ""},
    )
    assert "#include <x.h>" in rendered and "int f(){}" in rendered
    assert "references" not in rendered  # empty if-block dropped

    priming = render_checked(
        templates["priming"],
        {"LANGUAGE": "C", "SHARED_RULES": shared_rules_text(), "TYPE_SPECIFIC_PRIMING": "pure C"},
    )
    assert priming["ok"] and "Do not use a random number generator" in priming["text"]
    missing = render_checked(templates["problem"], {})
    assert not missing["ok"] and "PROBLEM_CONTENT" in missing["error"]

    ok_resp = validate_response(
        "<code>int LLVMFuzzerTestOneInput(const uint8_t* d, size_t n){return 0;}</code>",
        templates["priming"],
        language="c",
    )
    assert ok_resp["ok"], ok_resp
    bad = validate_response("<code>import java.lang.reflect.Field;</code>", templates["priming"], language="jvm")
    assert not bad["ok"] and any("forbidden" in e for e in bad["errors"])
    py = validate_response(
        "<code>import atheris\natheris.instrument_all()\natheris.Setup(sys.argv, T)\natheris.Fuzz()</code>",
        templates["priming"],
        language="python",
    )
    assert py["ok"], py
    assert "c++" in LANGUAGE_CONTRACTS and "FuzzedDataProvider" in LANGUAGE_CONTRACTS["c++"]["priming"]

    assert extract_bool_conclusion("<conclusion>True</conclusion>") is True
    assert extract_bool_conclusion("nope") is None
    assert extract_tag("<code>abc</code>", "code") == "abc"

    turn = "<reason>check</reason><bash>ls src</bash>"
    assert validate_tool_turn(turn)["ok"]
    assert not validate_tool_turn("<reason>x</reason><bash>rm -rf /</bash>")["ok"]
    assert not validate_tool_turn("```bash\nls\n```")["ok"]


# -- java_crs_agents ---------------------------------------------------------


def test_java_crs_paths_generator_blob_and_jazzer_helpers():
    tracker = PathTracker()
    assert tracker.add(["a", "b", "c"], harness="h1")
    tracker.add(["x", "y"], harness="h2", origin="sarif")
    tracker.record_failure(["a", "b", "c"], 1)
    assert tracker.is_failed(["a", "b", "z"]) and not tracker.is_failed(["a", "q"])
    picked = tracker.pick(
        [
            {"path": ["a", "b", "c"], "origin": "coverage", "harness": "h1"},
            {"path": ["x", "y"], "origin": "sarif", "harness": "h2"},
        ]
    )
    assert picked["path"] == ["x", "y"]
    assert PathStatus.EXPLOITABLE == 4

    state = GeneratorState(max_iterations=2)
    assert state.offer(0.5, ("f", 1, 10))
    assert not state.offer(0.4, ("f", 1, 10))
    assert state.need_regenerate(("f", 1, 10))
    assert state.need_regenerate(("f", 1, 10))
    assert not state.need_regenerate(("f", 1, 10))
    assert state.offer(1.0, ("f", 1, 10)) and state.reached
    assert not state.need_regenerate(("g", 1, 1))

    table = CodeTable()
    table.update("a.c", [(10, 20), (15, 25)])
    assert table.intervals["a.c"] == [(10, 25)]
    table.expand_to_boundaries("a.c", [(1, 30), (40, 50)])
    assert table.covers("a.c", 5) and not table.covers("a.c", 35)
    assert merge_ranges([(1, 2), (3, 4)]) == [(1, 4)]

    assert extract_python_block("text\n```python\nprint(1)\n```") == "print(1)"
    ok_script = "```python\ndef generate_blob():\n    return b'hello'\n```"
    res = run_blob_script(ok_script)
    assert res["ok"] and res["blob"] == b"hello"
    assert not run_blob_script("```python\ndef generate_blob(:\n```")["ok"]
    bad_script = "```python\ndef generate_blob():\n    return b''\n```"
    assert not run_blob_script(bad_script)["ok"]
    assert parse_literal_bytes("noise\nb'abc'\n")["blob"] == b"abc"
    assert not parse_literal_bytes("123")["ok"]
    assert blob_prompt_input(b"a" * 300).endswith("...")
    assert len(blob_prompt_input(b"a" * 10)) == 20

    assert is_jazzer_gen_seed("a" * 16) and not is_jazzer_gen_seed("zz" * 8)
    assert frame_weight("void f(){ if(x) g(); h(); }") > 0
    frames = [{"body": "void a(){}"}, {"body": "void b(){ if(x) c(); if(y) d(); }"}]
    assert pick_leaf_frame(frames) in frames
    prompt = build_stuck_prompt(corpus=b"\x00\x01", frame_chunk="void f(){}", exception_message="NPE")
    assert "0x0001" in prompt and "NPE" in prompt and "generate_example" in prompt

    cache = ModelCache()
    key = __import__("deepcode_security.java_crs_agents", fromlist=["cache_key"]).cache_key("p", "m")
    cache.put(key, "v")
    assert cache.get(key) == "v"

    similar = callstack_similar("#0 f\n#1 g", "#0 f\n#1 g")
    assert similar["similar"] is True
    deduped = dedup_crashes(
        [
            {"sanitizer": "address", "stack": "#0 f\n#1 g"},
            {"sanitizer": "address", "stack": "#0 f\n#1 g"},
            {"sanitizer": "address", "stack": "#0 x\n#1 y"},
        ]
    )
    assert len(deduped) == 2

    out = "junk\n[BB] com.Foo:12\n[BB] com.Foo:12\n[BB] com.Bar:3\n"
    assert parse_bb_lines(out) == [("com.Foo", 12), ("com.Bar", 3)]


# -- seed_program_model ------------------------------------------------------


def test_seed_program_model_selector_mix_cache_and_queries():
    coverage = {
        "f0": {"total_lines": 10, "covered_lines": 0},
        "f1": {"total_lines": 10, "covered_lines": 9},
        "f2": {"total_lines": 10, "covered_lines": 10},
        "f3": {"total_lines": 0, "covered_lines": 0},
    }
    probs = function_probabilities(coverage)
    assert set(probs) == {"f0", "f1"}
    assert probs["f0"] > probs["f1"]
    assert select_function(coverage) in {"f0", "f1"}

    store = TaskCounterStore()
    assert next_task_name({"seed-init": 0}) == "seed-init"
    assert next_task_name({"seed-init": 3, "vuln-discovery": 0}) == "vuln-discovery"
    assert next_task_name({"seed-init": 3, "vuln-discovery": 1}) in ("seed-init", "vuln-discovery", "seed-explore")
    store.incr(["name", "h", "pkg", "t", "task"], "seed-init")
    store.incr(["name", "h", "pkg", "t", "task"], "seed-init")
    assert store.get(["name", "h", "pkg", "t", "task"], "seed-init") == 2

    cache = ContextCache()
    cache.remember('get_function_definition("foo")', "int foo(){}")
    hit, ack = cache.get('get_function_definition("foo")')
    assert hit and "already retrieved" in ack
    assert cache.get("other")[0] is False

    tok = crash_token("AddressSanitizer: SEGV\n#0 foo\n#1 bar")
    assert tok == crash_token("AddressSanitizer: SEGV\n#0 foo\n#1 bar")
    assert should_continue_pov_loop(0, 2) and not should_continue_pov_loop(1, 0)
    assert validate_pov_submission(size=10, crash=True, stacktrace="#0 f")["ok"]
    assert not validate_pov_submission(size=10, crash=False, stacktrace="#0 f")["ok"]
    assert recursion_limit(context_steps=2, pov_steps=1) == 1 + 2 * 4 + 1 * 3

    ranked = fuzzy_rank("foo_bar", ["foo_bar", "foo_baz", "zzz"])
    assert ranked[0][0] == "foo_bar"
    assert fuzzy_rank("foo_bar", ["foo_bar"], file_path_set=True) == [("foo_bar", 100.0)]


# -- directed_fuzzing --------------------------------------------------------


def test_directed_fuzzing_diff_slice_scheduler_stats_and_dedup(tmp_path):
    diff = (
        "--- a/src/a.c\n+++ b/src/a.c\n@@ -1,3 +1,4 @@\n int a;\n+int bad;\n"
        " int f() {\n+  return bad;\n }\n"
    )
    changes = parse_unified_diff(diff)
    assert any(c.added and c.line == 2 for c in changes)
    source = "int a;\nint bad;\nint f() {\n  return bad;\n}\n"
    mapped = changed_functions(diff, {"src/a.c": source})
    assert mapped and mapped[0]["func"] == "f"
    assert strip_macros("#if X\nint a;\n#endif\n").startswith("// #if X")
    assert content_id(b"abc") == content_id(b"abc") and len(content_id(b"abc")) == 32

    assert jvm_type_desc("int[][]") == "[[I"
    assert jvm_type_desc("java.lang.String") == "Ljava/lang/String;"
    sig = jvm_method_signature("com.foo.Bar", "run", ["int", "java.lang.String"], "void")
    assert sig == "com/foo/Bar.run(ILjava/lang/String;)V"
    assert jvm_method_signature("com.foo.Bar", "Bar", [], constructor=True) == "com/foo/Bar.<init>()V"
    line = parse_slice_result_line("com.Foo.main,LSignature.a()V,LSignature.b()V")
    assert line["target"] == "com.Foo.main" and len(line["methods"]) == 2
    assert slice_output_files_ok(["x.results.txt", "x.filtered_classes.txt", "x.instrumentation_includes.txt"])
    assert not slice_output_files_ok(["x.results.txt"])
    assert instrumentation_includes(["a.B", "c.D"]) == "a.B.**:c.D.**"

    assert sanitizer_priority("address") == 4 and sanitizer_priority("memory") == 2
    assert sanitizer_priority("unknown") == 3

    sched = Scheduler()
    sched.submit("t1", deadline=100)
    assert sched.claim("t1", now=50)["ok"]
    for _ in range(2):
        assert sched.finish("t1", ok=False, error="x")["state"] == "pending"
    assert sched.finish("t1", ok=False, error="x")["state"] == "errored"
    sched.submit("t2", deadline=10)
    assert not sched.claim("t2", now=50)["ok"]
    assert sched.next_bug_id() == 1 and sched.next_bug_id() == 2
    assert sched.forward_sarif("s1") and not sched.forward_sarif("s1")

    stats = parse_fuzzer_stats("execs_done : 1000\nbitmap_cvg : 12.5%\nedges_found : 5\ntotal_edges : 20\n")
    assert stats["execs_done"] == 1000 and stats["bitmap_cvg"] == 12.5
    assert stats["edge_coverage"] == 25.0

    assert instrumentation_keys("  Instrumented    main  foo bar") == ["main"]
    dup = crash_is_duplicate(
        {"instrumentation": ["main"], "crash_state": "A"},
        [{"instrumentation": ["main"], "crash_state": "B"}, {"instrumentation": ["other"], "crash_state": "C"}],
    )
    assert dup["duplicate"] is True and dup["ratio"] == 0.5 or dup["duplicate"] is False

    import io
    import tarfile

    archive = tmp_path / "a.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        data = b"hello"
        info = tarfile.TarInfo("sub/file.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    out = tmp_path / "out"
    extracted = safe_extract_tar(archive, out)
    assert extracted == ["sub/file.txt"] and (out / "sub" / "file.txt").read_bytes() == b"hello"
    assert len(archive_digest(archive)) == 64


# -- CLI ---------------------------------------------------------------------


def test_r4_cli_smoke(tmp_path):
    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "codemender_tools.py"

    def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, check=False,
        )

    h = run_cli("bench-protocol", "arm-hash", "--name", "ci", "--spec", '{"a":1}')
    assert h.returncode == 0 and len(h.stdout.strip()) == 8

    pc = run_cli("prompt-corpus", "list")
    assert pc.returncode == 0 and "priming" in json.loads(pc.stdout)

    case_file = tmp_path / "case.json"
    case_file.write_text(json.dumps({
        "id": "case-xyz", "group": "g", "repo": "r", "language": "py", "kind": "fix",
        "base": {"commit": "a" * 40}, "head": {"commit": "b" * 40},
    }), encoding="utf-8")
    v = run_cli("bench-protocol", "validate-case", str(case_file))
    assert v.returncode == 0 and json.loads(v.stdout)["ok"] is True

    ident_file = tmp_path / "ident.json"
    ident_file.write_text(json.dumps({
        "source_commit": "abc", "source_content_sha256": "d" * 64,
        "harness_text": "x", "sanitizer": "address", "binary_hashes": ["b"],
        "runtime_bundles": ["r"],
    }), encoding="utf-8")
    ci = run_cli("context-guidance", "identity", str(ident_file))
    assert ci.returncode == 0 and len(json.loads(ci.stdout)["identity"]) == 64

    stats_file = tmp_path / "stats.txt"
    stats_file.write_text("execs_done : 5\nedges_found : 1\ntotal_edges : 2\n", encoding="utf-8")
    df = run_cli("directed-fuzz", "stats", str(stats_file))
    assert df.returncode == 0 and json.loads(df.stdout)["execs_done"] == 5

    jc = run_cli("java-crs", "literal-bytes", str(tmp_path / "nope.txt"))
    assert jc.returncode == 1  # missing file raises before parse
