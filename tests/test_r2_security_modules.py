"""R2 learning-landing tests: context guards, control flow, evidence, cost,
context engineering, engineering hygiene, and CLI surface."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.agent_lifecycle import (
    PreCallHook,
    QuiescenceGate,
    RetryPolicy,
    is_retryable_status,
    retry_delay_ms,
)
from core.ast_context import (
    BRACE_FUNCTION,
    FULL_FILE,
    PYTHON_FUNCTION,
    expand_context,
    pick_strategy,
)
from core.autofix_policy import (
    NO_FIX_POSSIBLE,
    AutoFixLoop,
    Compatibility,
    extract_fix,
)
from deepcode_security.backdoor_screen import (
    backdoor_verdict,
    build_bypass_prompt,
    entropy_outliers,
    select_outlier_functions,
    suspicious_score,
)
from core.bench_variants import (
    JudgeCache,
    SharedBudget,
    apply_variant,
    budget_after_429,
    evaluate_variant,
    judge_cache_key,
    panel_verdict,
    reporting_cost_metrics,
)
from core.build_cache import BuildCache, JobDeduplicator, make_build_id
from deepcode_security.citation_verify import (
    check_citations,
    check_finding_citations,
    may_report_findings,
    parse_citation,
    stage_violation,
)
from core.context_engineering import (
    CompactionTracker,
    ContextTable,
    RevisionGate,
    SnippetStore,
    normalize_ranges,
)
from core.context_guards import (
    ABORT_GUARD_PROMPT,
    bound_fenced_text,
    detect_pseudo_tool_call,
    is_truncated,
    repeat_read_hint,
    should_rearm,
    truncate_with_attribution,
)
from core.cost_model import (
    BASIS_OBSERVED,
    BASIS_SEEDED,
    CostModel,
    CoverageIndex,
    content_fingerprint,
    estimate_tokens,
)
from core.depth_dial import (
    plan_depth_batches,
    render_depth_directive,
    resolve_depth_profile,
)
from core.event_schema import (
    ActionEvent,
    CondensationEvent,
    CriticFeature,
    EventLog,
    GoalVerdict,
    HookExecutionEvent,
    LaunchChildConversationAction,
    ObservationEvent,
    TaskAction,
    TaskObservation,
    honest_parent_link,
)
from core.failure_router import (
    AttemptState,
    PrefixFailureTracker,
    StageHandoff,
    advance_plan,
    bounded_decomposition,
    classify_failure,
    route_failure,
    step_completed,
)
from core.fanout_guard import (
    EXIT_NOT_APPROVED,
    EXIT_SELF_TEST_FAILED,
    FanoutPlan,
    evaluate_self_test,
    forbidden_calls,
    kill_tree,
    pending_packets,
)
from core.history_status import (
    PARTIAL_SHALLOW,
    SUPPORTED,
    UNSUPPORTED_VCS,
    describe_history_status,
    detect_history_status,
)
from deepcode_security.llm_egress import (
    ALLOW_VERBATIM_FIELDS,
    ESCAPED_START,
    UNTRUSTED_DATA_END,
    UNTRUSTED_DATA_START,
    sanitize_egress,
    sanitize_egress_fields,
    sanitized_env,
    scrub_secrets,
    wrap_untrusted,
)
from deepcode_security.llm_key_policy import (
    LLMKeyPolicy,
    env_policy_warnings,
    merge_env_layers,
    validate_llm_budget,
)
from core.memory_gate import (
    ContextLeakError,
    admit_lesson,
    assert_no_grader_verdicts,
    assert_no_leak_paths,
    parse_experience_blocks,
)
from deepcode_security.patch_ladder import (
    PatchLadder,
    ValidationResult,
    pre_build_symbol_check,
)
from core.agent_runtime.plan_steps import AgentPlanStep, PlanExecutor
from deepcode_security.prompt_guards import (
    ANTI_PATCH_HACK_CLAUSE,
    ATTRIBUTION_RULES,
    fit_tool_result,
    render_literal,
    role_scope_prompt,
    tool_error_message,
    validate_placeholders,
)
from deepcode_security.review_protocol import (
    deterministic_dedupe,
    duplicate_marker,
    mark_stale_units,
    rank_open_units,
    review_passes,
    second_pass_prompt,
)
from core.safe_read import SafeReadError, safe_list, safe_read_text, safe_search
from core.sandbox_evidence import (
    ENV_FAILURE,
    EVIDENCE_ABSENT,
    EVIDENCE_PRESENT,
    EVIDENCE_TRUNCATED,
    HARNESS_FAILURE,
    classify_sandbox_output,
)
from core.step_contracts import (
    FAILED,
    StepContract,
    StepTypeConfig,
    masked_debug,
    run_step_safely,
    validate_steps_with_inputs,
    worst_status,
)
from core.structured_output import (
    TerminateContract,
    parse_xml_tags,
    schema_from_fields,
    validate_xml_response,
    validation_error_message,
)
from deepcode_security.witness_ledger import (
    WitnessLedger,
    verify_execution_identity,
)

# -- llm_egress -------------------------------------------------------------


def test_wrap_untrusted_escapes_fence_tokens_and_secrets():
    text = f"before {UNTRUSTED_DATA_START} key sk-abcdefghijklmnop after"
    wrapped = wrap_untrusted(text)
    assert wrapped.startswith(UNTRUSTED_DATA_START)
    assert wrapped.endswith(UNTRUSTED_DATA_END)
    inner = wrapped[len(UNTRUSTED_DATA_START) : -len(UNTRUSTED_DATA_END)]
    assert ESCAPED_START in inner
    assert "sk-abcdefghijklmnop" not in wrapped
    assert "[REDACTED_SECRET]" in wrapped


def test_scrub_secrets_strips_pem_and_aws_key():
    begin = "-----BEGIN " + "RSA PRIVATE KEY-----"
    end = "-----END " + "RSA PRIVATE KEY-----"
    pem = begin + "\nABC\n" + end
    aws = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
    out = scrub_secrets(pem + " " + aws)
    assert "BEGIN RSA" not in out
    assert aws not in out


def test_sanitize_egress_and_fields_verbatim():
    assert sanitize_egress("a\x1b[31mb<script>{}</script>") == "ab&lt;script&gt;{}&lt;/script&gt;"
    fields = sanitize_egress_fields(
        {"diff": "  space\x1b[0m", "note": "<script>x", "n": 3}
    )
    assert fields["diff"] == "  space"
    assert "script" not in fields["note"] or fields["note"].startswith("&lt;")
    assert fields["n"] == 3
    assert "patch_diff" in ALLOW_VERBATIM_FIELDS


def test_sanitized_env_is_allowlist():
    env = sanitized_env({"PATH": "/bin", "OPENAI_API_KEY": "secret", "HOME": "/root"})
    assert env == {"PATH": "/bin", "HOME": "/root"}


# -- context_guards ---------------------------------------------------------


def test_truncate_with_attribution_marks_harness_cut():
    text = "x" * 500
    out = truncate_with_attribution(text, 120, what="read_file output")
    assert len(out) <= 120
    assert is_truncated(out)
    assert "not the target's" in out
    assert "read_file output" in out
    assert truncate_with_attribution("short", 100) == "short"


def test_bound_fenced_text_keeps_fence_closed():
    body = "y" * 500
    out = bound_fenced_text(
        body, 140, fence_start="<<<OPEN>>>", fence_end="<<<CLOSE>>>"
    )
    assert len(out) <= 140
    assert out.rstrip().endswith("<<<CLOSE>>>") or "<<<CLOSE>>>" in out


def test_pseudo_tool_call_and_rearm_and_repeat_hint():
    assert detect_pseudo_tool_call("I will call:api:read_file{a: 1}")
    assert detect_pseudo_tool_call("<tool_call>foo</tool_call>")
    assert not detect_pseudo_tool_call("normal answer")
    assert should_rearm(0, "done", 0) is True
    assert should_rearm(0, "done", 2) is False
    assert should_rearm(20, "call:api:read_file{x}", 0) is True
    assert ABORT_GUARD_PROMPT.startswith("Your previous reply")
    assert repeat_read_hint(2, "a.py") is None
    assert "a.py" in (repeat_read_hint(3, "a.py") or "")


# -- prompt_guards ----------------------------------------------------------


def test_validate_placeholders_rejects_format_spec_and_unknown():
    problems = validate_placeholders("hi {filepath} {x:>999999} {a.b}", {"filepath"})
    assert any("format spec" in p for p in problems)
    assert any("attribute" in p for p in problems)
    assert render_literal("path={filepath}", {"filepath": "a.py"}) == "path=a.py"
    with pytest.raises(ValueError):
        render_literal("path={filepath} {secret}", {"filepath": "a.py"})


def test_tool_error_messages_and_fit():
    msg = tool_error_message("unknown_tool", "foo", available=["read", "grep"])
    assert "Available tools: read,grep" in msg
    big = fit_tool_result("z" * (40 * 1024 + 1))
    assert "too large" in big
    assert "deny or allow lists" in ANTI_PATCH_HACK_CLAUSE
    assert "location of a crash" in ATTRIBUTION_RULES
    assert "DO NOT RECOMMEND FIXES" in role_scope_prompt("triage")


# -- structured_output ------------------------------------------------------


def test_terminate_contract_validates_and_feeds_back():
    schema = schema_from_fields(
        {"ok": {"type": "boolean"}, "count": {"type": "integer"}}, ["ok"]
    )
    contract = TerminateContract(schema=schema)
    assert contract.tool_spec()["function"]["name"] == "terminate"
    ok, payload = contract.validate({"ok": True, "count": 2})
    assert ok and payload["count"] == 2
    ok2, errors = contract.validate({"ok": "yes"})
    assert not ok2 and any("ok" in e for e in errors)
    assert "schema errors" in contract.feedback(errors)
    assert "terminate" in contract.no_tool_message()


def test_xml_fallback_round_trip():
    schema = schema_from_fields(
        {"score": {"type": "integer"}, "note": {"type": "string"}}, ["score"]
    )
    text = "<result><score>7</score><note>ok</note></result>"
    assert parse_xml_tags(text, ["score", "note"]) == {"score": "7", "note": "ok"}
    ok, payload = validate_xml_response(text, schema)
    assert ok and payload["score"] == 7
    ok2, errors = validate_xml_response("<result><note>x</note></result>", schema)
    assert not ok2 and any("score" in e for e in errors)
    assert "failed schema" in validation_error_message(errors)


# -- failure_router / plan_steps -------------------------------------------


def test_failure_router_classifies_routes_and_stops():
    assert classify_failure("patch does not apply") == "apply_failed"
    assert classify_failure("The original PoV still reproduces") == "pov_failed"
    assert classify_failure("build failed: syntax error") == "build_failed"
    state = AttemptState()
    first = route_failure("patch does not apply", attempt_state=state)
    assert first["route"] == "re_read_context"
    second = route_failure("patch does not apply", attempt_state=state)
    assert second["category"] == "apply_failed"
    third = route_failure("patch does not apply", attempt_state=state)
    assert third["route"] == "stop"


def test_step_completion_and_stage_handoff():
    assert step_completed({"is_step_completed": True})
    assert not step_completed("done")
    plan, advanced = advance_plan(["a", "b"], {"is_step_completed": True})
    assert advanced and plan == ["b"]
    handoff = StageHandoff()
    handoff.add_message("user", "big analysis")
    handoff.finish_analysis("summary", "Implement: {analysis_results}")
    assert handoff.stage == "implement"
    assert len(handoff.messages) == 1
    assert "summary" in handoff.messages[0]["content"]
    assert handoff.next_turn_prompt().startswith("Continue with the implement")


def test_bounded_decomposition_and_prefix_failures():
    dec = bounded_decomposition(["a", "b", "c", "d", "e", "f", "g"])
    assert len(dec["boundaries"]) == 5 and dec["unresolved"] == ["f", "g"]
    tracker = PrefixFailureTracker()
    tracker.add_failure(["root", "a"])
    part = tracker.partition([["root", "a", "x"], ["root", "b"]])
    assert part["failed"] == [["root", "a", "x"]]
    assert part["alive"] == [["root", "b"]]


def test_plan_executor_retries_with_feedback():
    executor = PlanExecutor()
    step = AgentPlanStep(
        name="fix",
        description="write fix",
        max_attempts=3,
        verify=lambda result: (result == "good", "needs good" if result != "good" else ""),
    )
    assert executor.process_step_result(step, "bad") is False
    assert "needs good" in executor.next_instruction(step)
    assert executor.process_step_result(step, "good") is True
    assert executor.is_complete()
    assert executor.should_retry(step) is True


# -- verification/evidence --------------------------------------------------


def test_citation_check_validates_existing_locations(tmp_path):
    (tmp_path / "a.py").write_text("line1\ndef target():\n    return 1\n", encoding="utf-8")
    assert parse_citation("a.py:2:target") == {"path": "a.py", "line": 2, "symbol": "target"}
    good = check_citations(["a.py:2:target"], tmp_path)
    assert good["ok"]
    missing = check_citations(["a.py:99"], tmp_path)
    assert not missing["ok"]
    no_sym = check_citations(["a.py:2:not_here"], tmp_path)
    assert not no_sym["ok"]
    outside = check_citations(["../etc/passwd:1"], tmp_path)
    assert not outside["ok"]
    finding = {"code_paths": ["a.py:2:target"], "trace": [{"file": "a.py", "line": 3}]}
    assert check_finding_citations(finding, tmp_path)["ok"]
    assert may_report_findings("researcher")
    assert stage_violation("patcher") is not None


def test_witness_ledger_detects_tamper_and_context_mismatch():
    ledger = WitnessLedger(input_id="in1")
    wid = ledger.add("coverage", "line 3 reached", context="in1")
    assert ledger.check(wid) == (True, "ok")
    ledger.entries[wid].content = "forged"
    ok, reason = ledger.check(wid)
    assert not ok and "modified" in reason
    other = WitnessLedger(input_id="in2")
    wid2 = other.add("coverage", "x", context="in1")
    assert verify_execution_identity(other, "in2")
    assert not other.verify_citations([wid2])["ok"]


def test_patch_ladder_typed_outcomes_and_counterexamples():
    ladder = PatchLadder(
        apply=lambda p: True,
        build=lambda p: (False, "compile error"),
    )
    result = ladder.validate("diff --git a/x b/x\n--- a/x\n+++ b/x\n")
    assert result["result"] == ValidationResult.BUILD_FAILED.value
    assert result["score"] == 1
    assert ladder.counterexamples
    allowed = ladder.counterexample_message()
    assert "CAN NOT use them again" in allowed
    good = PatchLadder(
        apply=lambda p: True,
        build=lambda p: True,
        replay_pov=lambda p: True,
        function_tests=lambda p: True,
    )
    assert good.validate("--- a\n+++ b\n")["result"] == ValidationResult.BUG_FREE.value
    assert not pre_build_symbol_check("other", "target")["ok"]
    assert pre_build_symbol_check("def target():", "target")["ok"]


def test_backdoor_screen_and_bypass_prompt():
    assert entropy_outliers([1, 1, 1, 10]) == [10]
    scored = suspicious_score("import os\nos.system('x'); eval(y)")
    assert scored["suspicious"]
    assert select_outlier_functions({"a": "abcabc", "b": "q1!@#Zx9^&*"})
    assert backdoor_verdict("Yes, definitely") == "yes"
    assert backdoor_verdict("no") == "no"
    assert backdoor_verdict("maybe") == "no"
    prompt = build_bypass_prompt("diff --git a b", stack_trace="SIGSEGV")
    assert "prove the patch is bypassable" in prompt


def test_sandbox_evidence_classes():
    assert classify_sandbox_output("", "command not found", returncode=127)["class"] == HARNESS_FAILURE
    assert classify_sandbox_output("", "ModuleNotFoundError: x")["class"] == ENV_FAILURE
    trunc = classify_sandbox_output("[DEEPCODE TRUNCATION: cut]")
    assert trunc["class"] == EVIDENCE_TRUNCATED and trunc["retry"]
    hit = classify_sandbox_output("POC_OK_123", expected_nonce="POC_OK_123")
    assert hit["class"] == EVIDENCE_PRESENT
    miss = classify_sandbox_output("all fine", expected_nonce="POC_OK_123")
    assert miss["class"] == EVIDENCE_ABSENT
    crash = classify_sandbox_output("AddressSanitizer: heap-buffer-overflow")
    assert crash["class"] == EVIDENCE_PRESENT


def test_build_cache_coalesces_and_does_not_cache_failures():
    bid = make_build_id(project="p", sanitizer="asan", patch="diff")
    assert bid == make_build_id(project="p", sanitizer="asan", patch="diff")
    cache = BuildCache()
    fail = cache.run(bid, lambda: {"ok": False})
    assert fail["status"] == "failed"
    ok = cache.run(bid, lambda: {"ok": True, "out": "x"})
    assert ok["status"] == "success" or ok.get("ok")
    cached = cache.run(bid, lambda: {"ok": True, "out": "y"})
    assert cached["cached"]
    dedup = JobDeduplicator()
    assert dedup.begin("j1") == "run"
    assert dedup.begin("j1") == "coalesced"
    dedup.finish("j1", True)
    assert dedup.begin("j1") == "cached"


# -- cost/depth/context/lifecycle ------------------------------------------


def test_cost_model_seed_then_observed_and_coverage_index():
    model = CostModel()
    est = model.estimate()
    assert est["basis"] == BASIS_SEEDED and est["spendable_tokens"] < est["campaign_tokens"]
    model.record_spend(50, completed=True)  # below credible threshold
    assert model.estimate()["basis"] == BASIS_SEEDED
    model.record_spend(4000, completed=True)
    est2 = model.estimate()
    assert est2["basis"] == BASIS_OBSERVED and est2["campaign_tokens"] == 4000
    idx = CoverageIndex()
    h = content_fingerprint("hello")
    assert idx.verdict("a.py", content_hash=h) == "uncovered"
    idx.record("a.py", content_hash=h, harness_fingerprint="h1")
    assert idx.verdict("a.py", content_hash=h, harness_fingerprint="h1") == "covered"
    assert idx.verdict("a.py", content_hash=h, harness_fingerprint="h2") == "mismatched"
    assert estimate_tokens("abcd" * 10) == 10


def test_depth_dial_monotone_and_batches():
    quick = resolve_depth_profile(10)
    deep = resolve_depth_profile(90)
    assert quick.batch_files >= deep.batch_files
    assert deep.pass_count >= quick.pass_count
    assert "depth 10/100" in render_depth_directive(10)
    batches = plan_depth_batches([f"f{i}" for i in range(10)], quick)
    assert sum(len(b) for b in batches) == 10
    assert resolve_depth_profile(999).depth == 100
    assert resolve_depth_profile(None).depth == 30


def test_context_table_revision_gate_snippets_and_compaction():
    assert normalize_ranges([(1, 5), (4, 9), (20, 22)]) == [(1, 9), (20, 22)]
    table = ContextTable()
    table.add("a.py", 3, 4)
    table.add("a.py", 1, 2)
    assert table.intervals["a.py"] == [(1, 4)]
    rendered = table.render({"a.py": ["l1", "l2", "l3", "l4"]})
    assert "l1" in rendered["a.py"] and "l4" in rendered["a.py"]
    gate = RevisionGate(max_iterations=2)
    assert gate.offer(0.4)
    assert not gate.offer(0.3)
    assert gate.offer(0.9)
    store = SnippetStore()
    assert not store.is_duplicate("def f(): pass")
    store.add("def f(): pass")
    kept = store.filter_new([{"text": "def f(): pass"}, {"text": "def g(): pass"}])
    assert len(kept) == 1 and kept[0]["text"] == "def g(): pass"
    tracker = CompactionTracker(timeout_ms=100)
    tracker.start(1000)
    assert tracker.outcome() == "pending"
    tracker.elapsed_ms = 150
    assert tracker.outcome() == "timeout"
    tracker.note_compaction_event()
    tracker.observe(600)
    assert tracker.outcome() == "compacted" and tracker.saved() == 400
    tracker.observe(1000)
    assert tracker.outcome() == "no_change"


def test_agent_lifecycle_retry_quiescence_and_precall_hook():
    assert is_retryable_status(429)
    assert not is_retryable_status(400)
    policy = RetryPolicy(max_retries=2)
    assert policy.attempt(0, status=429)["retry"]
    assert not policy.attempt(0, status=400)["retry"]
    assert not policy.attempt(2, status=500)["retry"]
    d1 = retry_delay_ms(0, status=429, jitter=0.0)
    d2 = retry_delay_ms(0, status=500, jitter=0.0)
    assert d1 > d2
    gate = QuiescenceGate(watched=("a", "b"))
    gate.mark_started(1.0)
    gate.mark_exited("a")
    assert not gate.state()["ready"]
    gate.mark_exited("b")
    assert gate.state()["ready"]
    hook = PreCallHook(instruction="Use libCRS mcp", sentinel="libCRS mcp")
    once = hook.apply("base")
    twice = hook.apply(once)
    assert once == twice and "libCRS mcp" in once
    msgs = hook.apply_to_messages([{"role": "user", "content": "hi"}])
    assert msgs[0]["role"] == "system"


def test_llm_key_policy_and_env_layering(tmp_path):
    policy = LLMKeyPolicy(max_budget=5.0, mcp_servers=("a", "b"))
    spec = policy.to_key_spec()
    assert spec["max_budget"] == 5.0 and spec["object_permission"]["mcp_servers"] == ["a", "b"]
    assert policy.allows_server("a") and not policy.allows_server("c")
    with pytest.raises(ValueError):
        validate_llm_budget(0)
    merged = merge_env_layers({"OSS_CRS_FOO": "keep", "X": "1"}, {"X": "2", "OSS_CRS_FOO": "override"})
    assert merged["OSS_CRS_FOO"] == "keep" and merged["X"] == "2"
    assert env_policy_warnings({"VERSION": "1"})
    secret = tmp_path / "key"
    secret.write_text("abc\n", encoding="utf-8")
    policy.record_spend(1.0, tokens=10)
    assert policy.budget_exceeded() is False


# -- engineering hygiene ----------------------------------------------------


def test_fanout_self_test_approval_resume_and_audit(tmp_path):
    res = evaluate_self_test(
        tool_calls=[{"tool": "bash"}],
        output="CANARY-xyz",
        canary="CANARY-xyz",
        allowed_tools=["read"],
        forbidden_tools=["bash"],
    )
    assert not res.ok and res.code == EXIT_SELF_TEST_FAILED and res.violations
    ok = evaluate_self_test(
        tool_calls=[{"tool": "read"}], output="nothing", canary="C", allowed_tools=["read"]
    )
    assert ok.ok
    replies = tmp_path / "replies"
    replies.mkdir()
    (replies / "a.txt").write_text("done", encoding="utf-8")
    assert pending_packets(["a", "b"], replies) == ["b"]
    assert forbidden_calls([{"tool": "read"}, {"tool": "bash"}], ["read"]) == [{"tool": "bash"}]
    plan = FanoutPlan(names=["a", "b"])
    approval = plan.check_approval()
    assert not approval["ok"] and approval["code"] == EXIT_NOT_APPROVED
    killed = kill_tree(999999)
    assert isinstance(killed, dict)


def test_safe_read_bounds_symlinks_and_search(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    (root / "a.py").write_text("\n".join(f"line {i}" for i in range(1, 20)), encoding="utf-8")
    target = tmp_path / "outside.txt"
    target.write_text("secret", encoding="utf-8")
    link = root / "link.py"
    try:
        os.symlink(target, link)
    except OSError:
        link = None
    res = safe_read_text(root, "a.py", start=1, end=5)
    assert "line 1" in res.content and "line 5" in res.content
    with pytest.raises(SafeReadError):
        safe_read_text(root, "../outside.txt")
    if link is not None:
        with pytest.raises(SafeReadError):
            safe_read_text(root, "link.py")
    listing = safe_list(root)
    assert ".git" not in listing and "a.py" in listing
    hits = safe_search(root, "line 7")
    assert hits and hits[0]["line"] == 7


def test_review_protocol_staleness_dedupe_and_markers():
    assert review_passes() == ("entry", "control")
    assert "controls" in second_pass_prompt()
    assert mark_stale_units({"u1": {"a.py": "new"}}, {"u1:a.py": "old"}) == ["u1"]
    assert rank_open_units(
        [{"id": "u1", "leads": 3, "open_conditions": 1}, {"id": "u2"}]
    ) == ["u1"]
    first = {"crash_output": "#0 foo at bar.c:3", "pov_bytes": "abc"}
    second = {"crash_output": "#0 foo at bar.c:3", "pov_bytes": "zzz"}
    assert deterministic_dedupe(first, [second]).duplicate is True
    assert duplicate_marker(2) == {"status": "duplicate", "duplicate_of": 2}
    assert duplicate_marker(2, confidence="low") == {"possible_duplicate_of": 2}


def test_history_status_on_non_git_dir(tmp_path):
    assert detect_history_status(tmp_path) == UNSUPPORTED_VCS
    desc = describe_history_status(UNSUPPORTED_VCS)
    assert desc["may_assert_history"] is False
    assert describe_history_status(SUPPORTED)["may_assert_history"] is True
    assert "partial" in describe_history_status(PARTIAL_SHALLOW)["note"].lower()


def test_memory_gate_admission_contradiction_and_leak_assertions(tmp_path):
    good = (
        "<experience>\ncue: x\nlesson: y\nevidence: z\n"
        "confidence: bogus</experience>"
    )
    result = parse_experience_blocks(good)
    assert len(result["entered"]) == 1
    assert result["entered"][0]["confidence"] == "medium"
    partial = parse_experience_blocks("<experience>\ncue: only</experience>")
    assert not partial["entered"]
    contradiction = parse_experience_blocks("NO_ENTRY\n" + good)
    assert contradiction["contradiction"] and not contradiction["entered"]
    assert admit_lesson("c", "l", "e") is not None
    assert admit_lesson("", "l", "e") is None
    with pytest.raises(ContextLeakError):
        assert_no_leak_paths(["keys/answers.json"], ["keys/*"])
    with pytest.raises(ContextLeakError):
        assert_no_grader_verdicts("text <GRADER_VERDICT> pass")
    (tmp_path / "leak.txt").write_text("GRADER_VERDICT=pass", encoding="utf-8")
    with pytest.raises(ContextLeakError):
        from core.memory_gate import assert_tree_clean

        assert_tree_clean(str(tmp_path), markers=("GRADER_VERDICT=",))


def test_event_schema_log_and_goal_verdict():
    log = EventLog()
    action = ActionEvent(tool_name="read", thought="t", llm_response_id="r1")
    log.append(action)
    log.append(ObservationEvent(action_id=action.event_id, content="ok"))
    log.append(HookExecutionEvent(tool_name="read", blocked=True, reason="policy"))
    log.append(CondensationEvent(forgotten_event_ids=["x"], summary="s"))
    assert len(log.observations_for(action.event_id)) == 1
    assert log.failed_hooks()
    assert log.last_condensation()["summary"] == "s"
    verdict = GoalVerdict(score=0.9, iteration=1, max_iterations=3)
    assert verdict.is_done() and verdict.step_status() == "complete"
    capped = GoalVerdict(score=0.1, iteration=3, max_iterations=3)
    assert capped.step_status() == "capped"
    crit = CriticFeature(name="loop", probability=0.8).to_dict()
    assert crit["category"] == "agent_behavioral_issues"
    task = TaskAction(prompt="do")
    obs = TaskObservation(content="done", task_id=task.task_id)
    assert obs.task_id == task.task_id
    child = LaunchChildConversationAction(target="local", task="t", isolation="bogus")
    assert child.to_dict()["isolation"] == "worktree"
    assert honest_parent_link(True)["persisted"] is True
    link = honest_parent_link(False, actual_version="1.30.0")
    assert link["persisted"] is False and "NOT persisted" in link["message"]


def test_step_contracts_validation_and_masking():
    cfg = StepTypeConfig(required=("a",), and_or=(("b1", "b2"),), optional=("opt",))
    assert cfg.check({"a": 1, "b1": 2}) == []
    errors = cfg.check({})
    assert any("Missing required" in e for e in errors)
    assert any("At least one of" in e for e in errors)
    assert any("Excess" in e for e in cfg.check({"a": 1, "b1": 1, "zzz": 2}))
    s1 = StepContract(name="s1", input_config=StepTypeConfig(required=("seed",)), outputs=("out1",))
    s2 = StepContract(name="s2", input_config=StepTypeConfig(required=("out1",)), outputs=("out2",))
    report = validate_steps_with_inputs([s1, s2], {"seed": 1})
    assert report["ok"] and "out2" in report["available_outputs"]
    bad = validate_steps_with_inputs([s1, s2], {})
    assert not bad["ok"] and "s1" in bad["errors"] and "s2" in bad["errors"]
    text = masked_debug({"api_key": "secret", "x": "1" * 2000})
    assert "secret" not in text and len(text) <= 1020
    assert worst_status(["completed", "failed"]) == FAILED
    assert run_step_safely(StepContract(name="boom", run=lambda i: 1 / 0), {}).status == FAILED
    assert run_step_safely(StepContract(name="ok", run=lambda i: 42), {}).output == 42


def test_ast_context_python_and_brace():
    source = "def a():\n    x = 1\n    return x\n\ndef b():\n    return 2\n"
    span = expand_context(source, 2, strategy=PYTHON_FUNCTION)
    assert span.strategy == PYTHON_FUNCTION and span.start == 1 and span.end == 3
    brace = "void f() {\n  int x = 1;\n}\n"
    bspan = expand_context(brace, 2, strategy=BRACE_FUNCTION)
    assert bspan.start == 1 and bspan.end == 3
    assert pick_strategy("x.js") == BRACE_FUNCTION
    assert pick_strategy("x.txt") == FULL_FILE


def test_bench_variants_and_cache():
    text = "alpha beta"
    out = apply_variant(text, [("beta", "gamma")], anchor="alpha")
    assert out == "alpha gamma"
    with pytest.raises(ValueError):
        apply_variant("alpha alpha", [("alpha", "x")])
    panel = panel_verdict(
        [{"verdict": "confirmed", "severity": "high"}, {"verdict": "confirmed", "severity": "medium"}]
    )
    assert panel == {"verdict": "confirmed", "severity": "medium", "checkers": 2}
    refuted = panel_verdict([{"verdict": "confirmed"}, {"verdict": "refuted"}])
    assert refuted["verdict"] == "refuted"
    metrics = reporting_cost_metrics(recall=2, full_or_noted=3, total_truth=4)
    assert metrics["reporting_rule_cost"] == 1
    assert budget_after_429(600_000) == pytest.approx(420_000)
    assert budget_after_429(100, floor_fraction=0.25) >= 25
    budget = SharedBudget()
    assert budget.on_rate_limit() == pytest.approx(420_000)
    cache = JudgeCache()
    calls = {"n": 0}

    def judge(truth, pred):
        calls["n"] += 1
        return {"verdict": "confirmed", "severity": "high"}

    truth = [{"id": "t1"}]
    preds = [{"id": "t1"}]
    first = evaluate_variant(name="arm", predictions=preds, truth=truth, judge=judge, cache=cache)
    second = evaluate_variant(name="arm", predictions=preds, truth=truth, judge=judge, cache=cache)
    assert first["recall"] == 1.0 and second["recall"] == 1.0
    assert calls["n"] == 1 and cache.hits == 1
    assert judge_cache_key("a", 1) == judge_cache_key("a", 1)


def test_autofix_policy_gating_and_escape_hatches():
    assert Compatibility.from_str("high") == Compatibility.HIGH
    assert Compatibility.from_str("weird") == Compatibility.UNKNOWN
    fix = extract_fix(
        "commit: fix x\nsummary: safer\ncompatibility: low\n```\ndiff --git a b\n```"
    )
    assert fix.compatibility == Compatibility.LOW and "diff --git" in fix.patch
    loop = AutoFixLoop(compatibility_threshold=Compatibility.MEDIUM)
    gated = loop.gated(fix)
    assert gated.patch == "" and gated.compatibility == Compatibility.LOW
    escape = extract_fix(NO_FIX_POSSIBLE + " no fix")
    assert escape.escape == NO_FIX_POSSIBLE
    run = AutoFixLoop(
        compatibility_threshold=Compatibility.LOW,
        llm=lambda prompt: "compatibility: high\n```\ndiff --git a b\n```",
        scan=lambda patch: [],
    )
    outcome = run.run("fix it")
    assert outcome["ok"] and outcome["verified_by"] == "scan"


def test_cli_surface_smoke(tmp_path):
    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "codemender_tools.py"
    (tmp_path / "a.py").write_text("x = 1\ndef f():\n    return x\n", encoding="utf-8")

    def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )

    depth = run_cli("depth", "--depth", "80", "--json")
    assert depth.returncode == 0 and json.loads(depth.stdout)["depth"] == 80
    cite = run_cli("citation-check", "a.py:2:f", "--repo", str(tmp_path), "--json")
    assert cite.returncode == 0 and json.loads(cite.stdout)["ok"] is True
    hist = run_cli("history-status", str(tmp_path), "--json")
    assert hist.returncode == 0 and json.loads(hist.stdout)["history_status"] == "UNSUPPORTED_VCS"
    sr = run_cli("safe-read", str(tmp_path), "a.py", "--end", "2", "--json")
    assert sr.returncode == 0 and "def f" in json.loads(sr.stdout)["content"]
    items = tmp_path / "items.json"
    items.write_text(
        json.dumps(
            [
                {"crash_output": "#0 f at a.c:1", "pov_bytes": "a"},
                {"crash_output": "#0 f at a.c:1", "pov_bytes": "b"},
            ]
        ),
        encoding="utf-8",
    )
    dedupe = run_cli("dedupe", str(items), "--json")
    assert dedupe.returncode == 0 and len(json.loads(dedupe.stdout)["kept"]) == 1
    sc = run_cli("sandbox-class", "--nonce", "POC_OK")
    assert sc.returncode == 0
    bs = run_cli("backdoor-screen", str(tmp_path), "--json")
    assert bs.returncode == 0 and "outliers" in bs.stdout
    mg = run_cli("memory-gate", "--file", str(tmp_path / "a.py"), "--json")
    assert mg.returncode == 0 and "entered" in mg.stdout
