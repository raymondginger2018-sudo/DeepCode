#!/usr/bin/env python3
"""R2–R6 operator commands for codemender_tools (moved out to keep the entry
script under the repo's 1200-line limit).

Each function takes an ``argparse.Namespace`` and returns the process exit
code; ``codemender_tools.py`` imports them and wires the subparsers.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deepcode_security.backdoor_screen import select_outlier_functions, suspicious_score
from core.bench_protocol import (
    arm_hash,
    derive_injection_case,
    mechanical,
    model_tag,
    sign_test,
    split_of,
    summarise_cells,
    validate_case_manifest,
)
from deepcode_security.challenge_corpus import (
    ChallengeManifest,
    CorpusRegistry,
    preflight_checks,
    repro_matches,
    task_schema_errors,
    validate_graph_nodes,
    validate_manifest_payload,
    validate_quality_suite,
)
from deepcode_security.citation_verify import check_citations
from deepcode_security.citation_verify import summarize as citation_summary
from core.code_model_eval import (
    P2Quantile,
    extract_functions,
    filter_members,
    parse_report,
    sample_items,
    standardize_project,
)
from core.context_guidance import (
    aggregate_discovery_recall,
    context_identity,
    evaluate_upstream,
    plan_budget,
    qualify_quality_suite,
    validate_mutator_source,
    weighted_seed_choice,
)
from core.depth_dial import render_depth_directive, resolve_depth_profile
from deepcode_security.directed_fuzzing import (
    changed_functions,
    jvm_method_signature,
    parse_fuzzer_stats,
    parse_slice_result_line,
    sanitizer_priority,
)
from deepcode_security.dspy_signatures import RUBRIC_WEIGHTS, signatures, validate_vulnerability
from core.harness_surface import (
    adopt_gate,
    base_tree,
    diff_summary,
    rollouts_per_iteration,
    score_ranking,
    select_candidate,
    validate_ground_truth,
    validate_tree,
)
from core.history_status import describe_history_status, detect_history_status
from deepcode_security.invariant_mining import (
    mine_invariants,
)
from deepcode_security.java_crs_agents import (
    build_stuck_prompt,
    callstack_similar,
    parse_bb_lines,
    parse_literal_bytes,
    run_blob_script,
)
from deepcode_security.libcrs_contract import (
    DataType,
    ResourcePlan,
    SupportedTarget,
    plan_env,
    validate_bug_candidate_sarif,
)
from core.memory_gate import parse_experience_blocks
from deepcode_security.prompt_corpus import (
    builtin_templates,
    render_checked,
    resolve_language,
    validate_response,
    validate_tool_turn,
)
from deepcode_security.review_protocol import deterministic_dedupe
from core.safe_read import SafeReadError, safe_read_text
from core.sandbox_evidence import classify_sandbox_output


def _cmd_harness_surface(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action == "cost":
        print(json.dumps(rollouts_per_iteration(args.k), ensure_ascii=False, indent=2))
        return 0
    base = json.loads(Path(args.base).read_text(encoding="utf-8"))
    if action == "tree":
        tree = base_tree(base)
        print(json.dumps(tree, ensure_ascii=False, indent=2))
        return 0
    if action == "validate":
        proposed = base_tree(base)
        if args.proposed:
            proposed.update(json.loads(Path(args.proposed).read_text(encoding="utf-8")))
        try:
            res = validate_tree(proposed, base_tree(base))
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
        return 0
    if action == "adopt":
        proposed = base_tree(base)
        if args.proposed:
            proposed.update(json.loads(Path(args.proposed).read_text(encoding="utf-8")))
        res = adopt_gate(base_tree(base), proposed, yes=args.yes)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if action == "rank":
        payload = json.loads(Path(args.slices).read_text(encoding="utf-8"))
        gt_raw = json.loads(Path(args.ground_truth).read_text(encoding="utf-8"))
        metrics = score_ranking(payload, validate_ground_truth(gt_raw))
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
        return 0
    if action == "select":
        payload = json.loads(Path(args.candidates).read_text(encoding="utf-8"))
        base_runs = payload.get("base_runs") or []
        cands = payload.get("candidates") or {}
        print(json.dumps(select_candidate(cands, base_runs), ensure_ascii=False, indent=2))
        return 0
    if action == "diff":
        proposed = json.loads(Path(args.proposed).read_text(encoding="utf-8"))
        print(json.dumps(diff_summary(base_tree(base), proposed), ensure_ascii=False))
        return 0
    print("action must be cost|tree|validate|adopt|rank|select|diff", file=sys.stderr)
    return 2


def _cmd_challenge_corpus(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action == "manifest":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        errors = validate_manifest_payload(payload)
        manifest = ChallengeManifest.from_dict(payload)
        print(json.dumps({"ok": not errors, "errors": errors, "split": manifest.split,
                          "scan_mode": manifest.scan_mode}, ensure_ascii=False, indent=2))
        return 0 if not errors else 1
    if action == "graph":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        problems = validate_graph_nodes(
            payload.get("nodes") or [],
            payload.get("edges") or [],
            harness_entries=payload.get("harness_entries") or [],
            reach_depths=payload.get("reach_depths") or {},
        )
        ok = all(not v for v in problems.values())
        print(json.dumps({"ok": ok, "problems": problems}, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    if action == "preflight":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        res = preflight_checks(
            task_file=payload.get("task_file"),
            graph_path=payload.get("graph_path"),
            graph_meta=payload.get("graph_meta"),
            harnesses=payload.get("harnesses") or [],
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    if action == "repro":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        res = repro_matches(
            payload.get("expected_crash") or {},
            payload.get("observed_output") or "",
            exit_code=payload.get("exit_code"),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    if action == "task":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        errors = task_schema_errors(payload)
        print(json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False, indent=2))
        return 0 if not errors else 1
    if action == "registry":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        reg = CorpusRegistry()
        for item in payload.get("manifests") or []:
            reg.register(ChallengeManifest.from_dict(item))
        for ch in payload.get("tuned_on") or []:
            reg.tuned_on.add(str(ch))
        print(json.dumps({"scoring": reg.scoring_set(), "tuning": reg.tuning_set()},
                         ensure_ascii=False, indent=2))
        return 0
    if action == "suite":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        res = validate_quality_suite(payload.get("suite") or {}, runs=payload.get("runs") or {})
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    print("action must be manifest|graph|preflight|repro|task|registry|suite", file=sys.stderr)
    return 2


def _cmd_dspy_signatures(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action == "list":
        print(json.dumps(signatures(), ensure_ascii=False, indent=2))
        return 0
    if action == "rubric":
        print(json.dumps(RUBRIC_WEIGHTS, ensure_ascii=False, indent=2))
        return 0
    if action == "validate":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        try:
            res = validate_vulnerability(payload)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps({"ok": True, "vulnerability": res}, ensure_ascii=False, indent=2))
        return 0
    print("action must be list|rubric|validate", file=sys.stderr)
    return 2


def _cmd_invariant_mine(args: argparse.Namespace) -> int:
    benign: list[str] = []
    for path in args.benign:
        benign.extend(Path(path).read_text(encoding="utf-8", errors="replace").splitlines())
    crash: list[str] = []
    for path in args.crash:
        crash.extend(Path(path).read_text(encoding="utf-8", errors="replace").splitlines())
    meta = {}
    if args.meta:
        meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    try:
        res = mine_invariants(benign, crash, probes_metadata=meta)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 2


def _cmd_code_model(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action == "parse-report":
        text = Path(args.path).read_text(encoding="utf-8")
        try:
            report = parse_report(text)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if action == "functions":
        text = Path(args.path).read_text(encoding="utf-8")
        fns = filter_members(extract_functions(text), min_lines=args.min_lines)
        print(json.dumps(
            [{"name": f.name, "start": f.start_line, "end": f.end_line} for f in fns],
            ensure_ascii=False, indent=2,
        ))
        return 0
    if action == "standardize":
        print(standardize_project(args.name))
        return 0
    if action == "quantile":
        q = P2Quantile(args.q)
        for raw in args.values:
            q.add(float(raw))
        print(json.dumps({"threshold": q.current_threshold(), "count": q.count}))
        return 0
    if action == "sample":
        items = json.loads(Path(args.path).read_text(encoding="utf-8"))
        chosen = sample_items(items, samples=args.samples, seed=args.seed)
        print(json.dumps(chosen, ensure_ascii=False, indent=2))
        return 0
    print("action must be parse-report|functions|standardize|quantile|sample", file=sys.stderr)
    return 2


def _cmd_libcrs_check(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action == "resource":
        try:
            res = ResourcePlan(cpuset=args.cpuset, memory=args.memory,
                               llm_budget=args.llm_budget or None).validate()
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
        return 0
    if action == "env":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        plan = plan_env(payload.get("base") or {}, payload.get("user") or {},
                        payload.get("system") or {})
        print(json.dumps({"effective": plan.effective_env, "warnings": plan.warnings},
                         ensure_ascii=False, indent=2))
        return 0
    if action == "supported":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        spec = payload.get("supported") or {}
        target = SupportedTarget(**{k: tuple(v) for k, v in spec.items()})
        res = target.supports(payload.get("requested") or {})
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["supported"] else 1
    if action == "sarif":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        res = validate_bug_candidate_sarif(payload)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    if action == "dir":
        try:
            print(json.dumps({"dir": DataType(args.type).value}, ensure_ascii=False))
        except ValueError:
            print("unknown data type", file=sys.stderr)
            return 1
        return 0
    print("action must be resource|env|supported|sarif|dir", file=sys.stderr)
    return 2


def _cmd_bench_protocol(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action == "arm-hash":
        spec = json.loads(args.spec) if args.spec else {}
        print(arm_hash(args.name, spec))
        return 0
    if action == "validate-case":
        case = json.loads(Path(args.path).read_text(encoding="utf-8"))
        errors = validate_case_manifest(case)
        print(json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False, indent=2))
        return 0 if not errors else 1
    if action == "inject-case":
        case = json.loads(Path(args.path).read_text(encoding="utf-8"))
        try:
            derived = derive_injection_case(case, args.kind)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps(derived, ensure_ascii=False, indent=2))
        return 0
    if action == "summarise":
        cells = json.loads(Path(args.path).read_text(encoding="utf-8"))
        print(json.dumps(summarise_cells(cells), ensure_ascii=False, indent=2))
        return 0
    if action == "sign-test":
        print(json.dumps({"p": round(sign_test(args.a, args.b), 6)}))
        return 0
    if action == "mechanical":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        print(mechanical(payload.get("finding") or {}, payload.get("truth_locations") or []))
        return 0
    if action == "split":
        print(split_of(args.group))
        return 0
    if action == "model-tag":
        print(model_tag(args.name))
        return 0
    print(
        "action must be arm-hash|validate-case|inject-case|summarise|sign-test|mechanical|split|model-tag",
        file=sys.stderr,
    )
    return 2


def _cmd_context_guidance(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action == "identity":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        res = context_identity(
            source_commit=str(payload.get("source_commit") or ""),
            source_content_sha256=str(payload.get("source_content_sha256") or ""),
            harness_text=str(payload.get("harness_text") or ""),
            sanitizer=str(payload.get("sanitizer") or ""),
            binary_hashes=payload.get("binary_hashes") or [],
            runtime_bundles=payload.get("runtime_bundles") or [],
            portable_source_sha256=str(payload.get("portable_source_sha256") or ""),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if action == "mutator-check":
        res = validate_mutator_source(Path(args.path).read_text(encoding="utf-8"))
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["ok"] else 1
    if action == "budget":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        res = plan_budget(
            duration_seconds=float(payload.get("duration_seconds") or 0),
            now=float(payload.get("now") or 0),
            targets=payload.get("targets") or [],
            turns=int(payload.get("turns") or 1),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if action == "qualify":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        res = qualify_quality_suite(
            payload.get("manifest") or {}, runs=payload.get("runs") or {}
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["qualified"] else 1
    if action == "recall":
        runs = json.loads(Path(args.path).read_text(encoding="utf-8"))
        print(json.dumps(aggregate_discovery_recall(runs), ensure_ascii=False, indent=2))
        return 0
    if action == "upstream":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        res = evaluate_upstream(
            payload.get("evidence") or {},
            upstream_matches=payload.get("upstream_matches") or [],
            lookup_enabled=bool(payload.get("lookup_enabled", True)),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if action == "seed-choice":
        seeds = json.loads(Path(args.path).read_text(encoding="utf-8"))
        print(weighted_seed_choice(seeds) or "")
        return 0
    print(
        "action must be identity|mutator-check|budget|qualify|recall|upstream|seed-choice",
        file=sys.stderr,
    )
    return 2


def _cmd_prompt_corpus(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action == "list":
        print(json.dumps(sorted(builtin_templates()), ensure_ascii=False))
        return 0
    if action == "render":
        templates = builtin_templates()
        template = templates.get(args.name)
        if template is None:
            print(json.dumps({"ok": False, "error": f"unknown template {args.name!r}"}))
            return 1
        values = json.loads(args.values) if args.values else {}
        res = render_checked(template, values)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    if action == "validate":
        templates = builtin_templates()
        template = templates.get(args.name or "priming")
        if template is None:
            print(json.dumps({"ok": False, "error": f"unknown template {args.name!r}"}))
            return 1
        text = Path(args.path).read_text(encoding="utf-8")
        res = validate_response(text, template, language=args.language)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    if action == "tool-turn":
        text = Path(args.path).read_text(encoding="utf-8")
        res = validate_tool_turn(text, tool=args.tool)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["ok"] else 1
    if action == "language":
        print(json.dumps(resolve_language(args.language), ensure_ascii=False, indent=2))
        return 0
    print("action must be list|render|validate|tool-turn|language", file=sys.stderr)
    return 2


def _cmd_java_crs(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action == "bb-lines":
        text = Path(args.path).read_text(encoding="utf-8")
        print(json.dumps(parse_bb_lines(text), ensure_ascii=False))
        return 0
    if action == "literal-bytes":
        text = Path(args.path).read_text(encoding="utf-8")
        res = parse_literal_bytes(text)
        print(json.dumps({"ok": res["ok"], "error": res.get("error", ""), "size": len(res.get("blob", b""))}))
        return 0 if res["ok"] else 1
    if action == "stuck-prompt":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        prompt = build_stuck_prompt(
            corpus=str(payload.get("corpus") or "").encode(),
            frame_chunk=str(payload.get("frame_chunk") or ""),
            exception_message=payload.get("exception_message"),
            stack_trace=str(payload.get("stack_trace") or ""),
        )
        print(prompt)
        return 0
    if action == "blob-script":
        text = Path(args.path).read_text(encoding="utf-8")
        res = run_blob_script(text)
        print(json.dumps({"ok": res["ok"], "error": res.get("error", ""), "size": len(res.get("blob", b""))}))
        return 0 if res["ok"] else 1
    if action == "callstack-similar":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        res = callstack_similar(str(payload.get("a") or ""), str(payload.get("b") or ""))
        print(json.dumps(res, ensure_ascii=False))
        return 0
    print("action must be bb-lines|literal-bytes|stuck-prompt|blob-script|callstack-similar", file=sys.stderr)
    return 2


def _cmd_directed_fuzz(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action == "diff-funcs":
        diff_text = Path(args.path).read_text(encoding="utf-8")
        sources: dict[str, str] = {}
        for item in args.source:
            if "=" in item:
                rel, path = item.split("=", 1)
                sources[rel] = Path(path).read_text(encoding="utf-8", errors="replace")
        print(json.dumps(changed_functions(diff_text, sources), ensure_ascii=False, indent=2))
        return 0
    if action == "stats":
        print(json.dumps(parse_fuzzer_stats(Path(args.path).read_text(encoding="utf-8")), ensure_ascii=False, indent=2))
        return 0
    if action == "slice-line":
        print(json.dumps(parse_slice_result_line(Path(args.path).read_text(encoding="utf-8")), ensure_ascii=False, indent=2))
        return 0
    if action == "jvm-sig":
        payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
        sig = jvm_method_signature(
            str(payload.get("class_name") or ""),
            str(payload.get("method") or ""),
            payload.get("arg_types") or [],
            str(payload.get("return_type") or "void"),
            constructor=bool(payload.get("constructor")),
        )
        print(sig)
        return 0
    if action == "priority":
        print(sanitizer_priority(args.sanitizer))
        return 0
    print("action must be diff-funcs|stats|slice-line|jvm-sig|priority", file=sys.stderr)
    return 2


def _cmd_depth(args: argparse.Namespace) -> int:
    profile = resolve_depth_profile(args.depth)
    if args.json:
        print(json.dumps(profile.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(render_depth_directive(profile))
    return 0


def _cmd_citation_check(args: argparse.Namespace) -> int:
    result = check_citations(args.locators, args.repo)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"ok={result['ok']} checked={result['checked']} "
            f"unverifiable={len(result['unverifiable'])}"
        )
        if result["problems"]:
            print(citation_summary(result), file=sys.stderr)
    return 0 if result["ok"] else 1


def _cmd_history_status(args: argparse.Namespace) -> int:
    payload = describe_history_status(detect_history_status(args.repo))
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"{payload['history_status']}: {payload['note']}")
    return 0


def _cmd_safe_read(args: argparse.Namespace) -> int:
    try:
        result = safe_read_text(args.root, args.rel, start=args.start, end=args.end)
    except SafeReadError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2) if args.json else result.content)
    return 0


def _cmd_dedupe(args: argparse.Namespace) -> int:
    items = json.loads(Path(args.path).read_text(encoding="utf-8"))
    kept: list[dict] = []
    decisions: list[dict] = []
    for item in items if isinstance(items, list) else []:
        decision = deterministic_dedupe(item, kept)
        decisions.append({"item": item, **decision.to_dict()})
        if not decision.duplicate:
            kept.append(item)
    payload = {"kept": kept, "decisions": decisions}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"kept={len(kept)} dropped={len(decisions) - len(kept)}")
    return 0


def _cmd_sandbox_class(args: argparse.Namespace) -> int:
    text = (
        Path(args.file).read_text(encoding="utf-8", errors="replace")
        if args.file
        else sys.stdin.read()
    )
    result = classify_sandbox_output(
        stdout=text, stderr="", expected_nonce=args.nonce, returncode=args.returncode
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{result['class']}: {result['reason']} (retry={result['retry']})")
    return 0


def _cmd_backdoor_screen(args: argparse.Namespace) -> int:
    root = Path(args.directory)
    functions: dict[str, str] = {}
    for path in sorted(root.rglob("*.py")):
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        try:
            functions[str(path.relative_to(root))] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    flagged = [
        {"name": name, **suspicious_score(functions[name])}
        for name in select_outlier_functions(functions)
    ]
    if args.json:
        print(json.dumps({"outliers": flagged}, ensure_ascii=False, indent=2))
    else:
        for item in flagged:
            print(f"{item['name']} entropy={item['entropy']} score={item['score']} hits={item['token_hits']}")
    return 0


def _cmd_memory_gate(args: argparse.Namespace) -> int:
    text = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
    result = parse_experience_blocks(text)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"entered={len(result['entered'])} rejected={len(result['rejected'])} "
            f"contradiction={result['contradiction']}"
        )
    return 0


def _cmd_structural_index(args: argparse.Namespace) -> int:
    from core.structural_index import build_index, open_index

    state_dir = args.state_dir or None
    if args.action == "build":
        manifest = build_index(args.root, state_dir=state_dir)
        if args.json:
            print(json.dumps(manifest, ensure_ascii=False, indent=2))
        else:
            counts = manifest.get("counts", {})
            print(
                f"status={manifest['status']} files={manifest['files_indexed']}/{manifest['files_total']} "
                f"symbols={counts.get('symbols', 0)} edges={counts.get('call_edges', 0)} "
                f"resolved={counts.get('resolved_call_edges', 0)} reused={manifest.get('reused')}"
            )
        return 0
    idx = open_index(args.root, state_dir=state_dir)
    if args.action == "status":
        payload = idx.coverage_summary()
    elif args.action == "find":
        payload = {"results": idx.find_symbol(args.name, kind=args.kind or None, file_path=args.file or None, limit=args.limit)}
    elif args.action == "callers":
        payload = {"results": idx.find_callers(args.name, limit=args.limit)}
    elif args.action == "callees":
        payload = {"results": idx.find_callees(args.name, limit=args.limit)}
    elif args.action == "boundary":
        payload = {"result": idx.function_at(args.file, args.line)}
    else:  # coverage
        payload = idx.coverage_summary()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif args.action in ("find", "callers", "callees"):
        for row in payload.get("results", []):
            if args.action == "find":
                print(f"{row['file_path']}:{row['start_line']}-{row['end_line']} {row['kind']} {row['qualified_name']}")
            elif args.action == "callers":
                print(f"{row.get('caller_file')}:{row.get('caller_line')} caller={row.get('caller_qualified_name')} call_line={row.get('call_line')}")
            else:
                target = row.get("callee_qualified_name") or row.get("callee_name")
                print(f"line={row.get('call_line')} -> {target} resolved={row.get('resolved')}")
        if not payload.get("results"):
            print("(no results; index is a hint, fall back to direct read)")
    elif args.action == "boundary":
        row = payload.get("result")
        print(f"{row['file_path']}:{row['start_line']}-{row['end_line']} {row['qualified_name']}" if row else "(no boundary)")
    else:
        print(
            f"status={payload['status']} snapshot={payload['snapshot_id']} "
            f"files={payload['files_indexed']}/{payload['files_total']} hint_only=True"
        )
    return 0


