"""bounty_r6_tools — R6 security-agent capabilities on the bounty MCP surface.

Registered onto the same ``FastMCP`` instance as ``bounty_mcp`` (imported at
the bottom of that file). Four R6 modules exposed as JSON-in / JSON-out tools:

* ``deepcode_security.fuzzgen_toolkit``       -> ``bounty_fuzzgen_toolkit``
* ``deepcode_security.roboduck_agents``       -> ``bounty_roboduck_agent``
* ``core.userspace_orchestration`` -> ``bounty_userspace_orchestration``
* ``deepcode_security.artiphishell_extra``    -> ``bounty_artiphishell_extra``
"""

from __future__ import annotations

import json
from typing import Any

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
    split_configurations,
)
from deepcode_security.fuzzgen_toolkit import (
    aggregate_benchmark,
    best_analysis_result,
    classify_compile_error,
    estimate_tokens,
    extract_c_diagnostics,
    fix_instructions,
    fix_temperature,
    parse_triage_text,
    post_process_generated_code,
    render_prompt_with_budget,
    retry_delay_seconds,
    select_examples,
    strip_code_blocks,
    strip_corpus_script,
)
from deepcode_security.roboduck_agents import (
    branch_flip_decision,
    compress_messages,
    decoder_may_terminate,
    dedupe_decision,
    dedupe_options,
    encoder_may_terminate,
    normalize_probabilities,
    parse_xml_fields,
    patch_failure_nudge,
    pov_outcome,
    sanity_check_patch_path,
    tool_error_message,
    triage_budget_plan,
    work_desc,
)
from core.userspace_orchestration import (
    artifacts_for_mode,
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
)


def _ok(**kw: Any) -> str:
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _err(message: str, **kw: Any) -> str:
    return json.dumps({"ok": False, "error": message, **kw}, ensure_ascii=False)


def _payload(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    if not (raw or "").strip():
        return {}, None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, f"invalid payload JSON: {exc}"
    if not isinstance(data, dict):
        return None, "payload must be a JSON object"
    return data, None


def register(mcp: Any) -> None:
    """Register the R6 tools on an existing FastMCP instance."""

    @mcp.tool()
    def bounty_fuzzgen_toolkit(action: str, payload: str = "") -> str:
        """R6 oss-fuzz-gen toolkit helpers (code_fixer / prompt budget / results). payload is JSON.

        action:
          classify-error   — {"log": "..."} -> compile error classes
          diagnostics      — {"log": "...", "target_name": "..."} -> C/C++ diagnostics
          fix-instructions — {"classes": {...}, "language": "c"}
          fix-temperature  — {"fix_id": 0} -> temperature
          strip-code       — {"text": "..."} -> extracted code
          parse-triage     — {"text": "..."} -> {verdict, detail}
          select-examples  — {"examples": [[p,s,t]], "prompt": "...", "window": int}
          render-budget    — {"priming", "problem", "errors": [...], "window"}
          post-process     — {"code", "language"}
          estimate-tokens  — {"text"}
          retry-delay      — {"attempt": int}
          aggregate        — {"results": [...]} -> benchmark summary
          best-analysis    — {"history": [{crashes, true_bug, feasible}]}
          strip-corpus     — {"raw": "..."}
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "classify-error":
            return _ok(classes=classify_compile_error(str(data.get("log") or "")))
        if action == "diagnostics":
            return _ok(
                diagnostics=extract_c_diagnostics(
                    str(data.get("log") or ""), str(data.get("target_name") or "")
                )
            )
        if action == "fix-instructions":
            return _ok(
                instructions=fix_instructions(
                    data.get("classes") or {}, language=str(data.get("language") or "c")
                )
            )
        if action == "fix-temperature":
            return _ok(temperature=fix_temperature(int(data.get("fix_id") or 0)))
        if action == "strip-code":
            return _ok(code=strip_code_blocks(str(data.get("text") or "")))
        if action == "parse-triage":
            return _ok(triage=parse_triage_text(str(data.get("text") or "")))
        if action == "select-examples":
            rows = [
                tuple(r)
                for r in (data.get("examples") or [])
                if isinstance(r, list) and len(r) == 3
            ]
            return _ok(
                examples=select_examples(
                    rows,
                    prompt_size=estimate_tokens(str(data.get("prompt") or "")),
                    context_window=int(data.get("window") or 8000),
                )
            )
        if action == "render-budget":
            return _ok(
                text=render_prompt_with_budget(
                    str(data.get("priming") or ""),
                    str(data.get("problem") or ""),
                    data.get("errors") or [],
                    context_window=int(data.get("window") or 8000),
                )
            )
        if action == "post-process":
            return _ok(
                code=post_process_generated_code(
                    str(data.get("code") or ""),
                    language=str(data.get("language") or "c"),
                )
            )
        if action == "estimate-tokens":
            return _ok(tokens=estimate_tokens(str(data.get("text") or "")))
        if action == "retry-delay":
            return _ok(delay_s=retry_delay_seconds(int(data.get("attempt") or 0)))
        if action == "aggregate":
            return _ok(summary=aggregate_benchmark(data.get("results") or []))
        if action == "best-analysis":
            from deepcode_security.fuzzgen_toolkit import AnalysisResult, RunResult

            history = []
            for row in data.get("history") or []:
                run = RunResult(crashes=bool(row.get("crashes")))
                history.append(
                    AnalysisResult(
                        run=run,
                        true_bug=row.get("true_bug"),
                        feasible=row.get("feasible"),
                    )
                )
            best = best_analysis_result(history)
            return _ok(best=best.to_dict() if best else None)
        if action == "strip-corpus":
            return _ok(source=strip_corpus_script(str(data.get("raw") or "")))
        return _err(
            "action must be classify-error|diagnostics|fix-instructions|fix-temperature|"
            "strip-code|parse-triage|select-examples|render-budget|post-process|"
            "estimate-tokens|retry-delay|aggregate|best-analysis|strip-corpus"
        )

    @mcp.tool()
    def bounty_roboduck_agent(action: str, payload: str = "") -> str:
        """R6 RoboDuck agent/app helpers. payload is JSON.

        action:
          xml-fields     — {"text": "...", "fields": {"summary": {}}} -> parsed map
          compress       — {"messages": [...]} -> compressed history
          tool-error     — {"kind": "json|undefined|cancelled", "detail": "...", "available": [...]}
          dedupe-options — {"vulns": [...]} -> options map
          dedupe-decide  — {"probabilities": {...}, "new_key": "..."}
          branch-flip    — {"classifier_prob", "statically_reachable", "flips_used", "age_seconds"}
          decoder-gate   — {"parsed": bool, "debugged": bool}
          encoder-gate   — {"qualifying_queries": int, "decoder_tested": bool}
          pov-outcome    — {"success": bool, "confirmed": bool}
          patch-path     — {"path": "..."} -> sanity check
          patch-nudge    — {"failure_count": int}
          work-desc      — {"work_type": "PRODUCE_POV"}
          spend-limits   — {} -> limit table
          triage-plan    — {} -> 3-stage budget
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "xml-fields":
            return _ok(
                fields=parse_xml_fields(
                    str(data.get("text") or ""), data.get("fields") or {}
                )
            )
        if action == "compress":
            return _ok(messages=compress_messages(data.get("messages") or []))
        if action == "tool-error":
            return _ok(
                message=tool_error_message(
                    str(data.get("kind") or "json"),
                    str(data.get("detail") or ""),
                    available=data.get("available") or [],
                )
            )
        if action == "dedupe-options":
            return _ok(options=dedupe_options(data.get("vulns") or []))
        if action == "dedupe-decide":
            probs = normalize_probabilities(data.get("probabilities") or {})
            return _ok(decision=dedupe_decision(probs, new_key=data.get("new_key")))
        if action == "branch-flip":
            return _ok(
                decision=branch_flip_decision(
                    classifier_prob=float(data.get("classifier_prob") or 0),
                    statically_reachable=bool(data.get("statically_reachable")),
                    flips_used=int(data.get("flips_used") or 0),
                    age_seconds=float(data.get("age_seconds", 1200)),
                )
            )
        if action == "decoder-gate":
            return _ok(
                allowed=decoder_may_terminate(
                    parsed=bool(data.get("parsed")), debugged=bool(data.get("debugged"))
                )
            )
        if action == "encoder-gate":
            return _ok(
                allowed=encoder_may_terminate(
                    qualifying_queries=int(data.get("qualifying_queries") or 0),
                    decoder_tested=bool(data.get("decoder_tested")),
                )
            )
        if action == "pov-outcome":
            return _ok(
                outcome=pov_outcome(
                    success=bool(data.get("success")),
                    confirmed=bool(data.get("confirmed")),
                )
            )
        if action == "patch-path":
            return json.dumps(
                sanity_check_patch_path(str(data.get("path") or "")), ensure_ascii=False
            )
        if action == "patch-nudge":
            return _ok(nudge=patch_failure_nudge(int(data.get("failure_count") or 0)))
        if action == "work-desc":
            return _ok(desc=work_desc(str(data.get("work_type") or "")).to_dict())
        if action == "spend-limits":
            from deepcode_security.roboduck_agents import SPEND_LIMITS

            return _ok(limits=SPEND_LIMITS)
        if action == "triage-plan":
            return _ok(plan=triage_budget_plan())
        return _err(
            "action must be xml-fields|compress|tool-error|dedupe-options|dedupe-decide|"
            "branch-flip|decoder-gate|encoder-gate|pov-outcome|patch-path|patch-nudge|"
            "work-desc|spend-limits|triage-plan"
        )

    @mcp.tool()
    def bounty_userspace_orchestration(action: str, payload: str = "") -> str:
        """R6 Atlantis crs-userspace orchestration + evaluation helpers. payload is JSON.

        action:
          mode-detect     — {"diff_tar_exists": bool, "ref_diff_exists": bool} -> full|delta
          fallback        — {"current": "libafl"} -> next mode
          core-alloc      — {"cpu_count": int} -> per-CP service cores
          sanitizer-flags — {"sanitizer": "address|memory|undefined"}
          mode-artifacts  — {"mode": "libafl"} -> artifact file list
          workdir         — {"dockerfile": "..."} -> WORKDIR
          reachability    — {"results": {harness: strong|weak|unreachable}}
          mutator-prompt  — {"harness_source", "corpus_hex", "frames": [...]}
          parse-bytes     — {"text": "12 255 0"}
          parse-log-line  — {"line": "... coverage=10 exec_sec=5 harness=h"}
          bug-latency     — {"events": [{"ts", "action", "msg"}]}
          configs         — {"arches": [...], "sanitizers": [...], "harnesses": [...]}
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "mode-detect":
            return _ok(
                mode=bootstrap_mode(
                    bool(data.get("diff_tar_exists")), bool(data.get("ref_diff_exists"))
                )
            )
        if action == "fallback":
            return _ok(mode=next_fuzzer_mode(str(data.get("current") or "libafl")))
        if action == "core-alloc":
            return _ok(
                cores=core_num_for_per_cp_services(int(data.get("cpu_count") or 4))
            )
        if action == "sanitizer-flags":
            try:
                flags = sanitizer_flags(str(data.get("sanitizer") or "address"))
            except ValueError as exc:
                return _err(str(exc))
            return _ok(flags=flags)
        if action == "mode-artifacts":
            try:
                arts = artifacts_for_mode(str(data.get("mode") or "libfuzzer"))
            except ValueError as exc:
                return _err(str(exc))
            return _ok(artifacts=arts)
        if action == "workdir":
            return _ok(
                workdir=parse_dockerfile_workdir(str(data.get("dockerfile") or ""))
            )
        if action == "reachability":
            return _ok(policy=reachability_policy(data.get("results") or {}))
        if action == "mutator-prompt":
            try:
                corpus = bytes.fromhex(str(data.get("corpus_hex") or ""))
            except ValueError:
                return _err("corpus_hex is not valid hex")
            return _ok(
                prompt=build_c_llm_mutator_prompt(
                    harness_source=str(data.get("harness_source") or ""),
                    corpus_sample=corpus,
                    frames=data.get("frames") or [],
                    uncovered_code=str(data.get("uncovered_code") or ""),
                )
            )
        if action == "parse-bytes":
            parsed = parse_byte_array(str(data.get("text") or ""))
            return json.dumps({"ok": parsed is not None, "size": len(parsed or b"")})
        if action == "parse-log-line":
            return _ok(parsed=parse_fuzzer_log_line(str(data.get("line") or "")))
        if action == "bug-latency":
            return _ok(latency_s=first_bug_latency_s(data.get("events") or []))
        if action == "configs":
            return _ok(
                split=split_configurations(
                    arches=data.get("arches") or ("x86_64",),
                    sanitizers=data.get("sanitizers") or ("address",),
                    harnesses=data.get("harnesses") or (),
                )
            )
        return _err(
            "action must be mode-detect|fallback|core-alloc|sanitizer-flags|mode-artifacts|"
            "workdir|reachability|mutator-prompt|parse-bytes|parse-log-line|bug-latency|configs"
        )

    @mcp.tool()
    def bounty_artiphishell_extra(action: str, payload: str = "") -> str:
        """R6 remaining Artiphishell helpers. payload is JSON.

        action:
          code-score      — {"filters": [{"name","weight"}], "is_test": bool}
          code-rank       — {"blocks": [{"priority_score": float}]}
          grammar-status  — {"text": "..."} -> coverage_status tag
          grammar-changes — {"text": "...", "lines": [...]} -> parsed changes
          diff-hunks      — {"diff": "...", "start": int, "end": int}
          tri-state       — {"text": "..."} -> Yes/Maybe/No
          sarif-precheck  — {"document": {...}}
          identify        — {"files": [...]} -> target match
          sig-key         — {"container", "start_line", "start_col", "signature"}
          changed-index   — {"base": {...}, "head": {...}}
          replay          — {"trigger_sets": [[...], [...]]}
          linker-errors   — {"output": "..."}
          beta-score      — {"successes": k, "trials": n}
          cluster         — {"dedup_tokens": {...}, "mitigated_pairs": [[patch, pov]]}
          cfg-split       — {"arches", "sanitizers", "harnesses"}
          telemetry       — {"attrs": {...}}
          lsp-frame       — {"body": "..."}
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "code-score":
            return _ok(
                score=score_code_block(
                    data.get("filters") or [], is_test=bool(data.get("is_test"))
                )
            )
        if action == "code-rank":
            return _ok(ranked=rank_code_blocks(data.get("blocks") or []))
        if action == "grammar-status":
            return _ok(status=grammar_status(str(data.get("text") or "")))
        if action == "grammar-changes":
            changes = parse_grammar_changes(str(data.get("text") or ""))
            lines = data.get("lines") or []
            return _ok(
                changes=changes,
                lines=apply_grammar_changes(lines, changes) if lines else None,
            )
        if action == "diff-hunks":
            return _ok(
                text=hunks_overlapping_range(
                    str(data.get("diff") or ""),
                    int(data.get("start") or 0),
                    int(data.get("end") or 0),
                )
            )
        if action == "tri-state":
            return _ok(tri=parse_tri_state(str(data.get("text") or "")))
        if action == "sarif-precheck":
            return _ok(precheck=sarif_precheck(data.get("document")))
        if action == "identify":
            return _ok(identified_field=identify_target(data.get("files") or []))
        if action == "sig-key":
            return _ok(
                key=function_signature_key(
                    str(data.get("container") or ""),
                    int(data.get("start_line") or 0),
                    int(data.get("start_col") or 0),
                    str(data.get("signature") or ""),
                )
            )
        if action == "changed-index":
            return _ok(
                changed=changed_index_functions(
                    data.get("base") or {}, data.get("head") or {}
                )
            )
        if action == "replay":
            return _ok(replay=replay_consistency(data.get("trigger_sets") or []))
        if action == "linker-errors":
            return _ok(symbols=parse_linker_errors(str(data.get("output") or "")))
        if action == "beta-score":
            return _ok(
                score=beta_prior_score(
                    int(data.get("successes") or 0), int(data.get("trials") or 0)
                )
            )
        if action == "cluster":
            return _ok(
                clusters=cluster_crashes(
                    dedup_tokens=data.get("dedup_tokens") or {},
                    mitigated_pairs=[
                        tuple(p) for p in (data.get("mitigated_pairs") or [])
                    ],
                )
            )
        if action == "cfg-split":
            return _ok(
                split=split_configurations(
                    arches=data.get("arches") or ("x86_64",),
                    sanitizers=data.get("sanitizers") or ("address",),
                    harnesses=data.get("harnesses") or (),
                )
            )
        if action == "telemetry":
            return _ok(attrs=normalize_telemetry_attrs(data.get("attrs") or {}))
        if action == "lsp-frame":
            from deepcode_security.artiphishell_extra import lsp_content_length

            return _ok(
                frame=lsp_content_length(str(data.get("body") or "")).decode(
                    "utf-8", "replace"
                )
            )
        return _err(
            "action must be code-score|code-rank|grammar-status|grammar-changes|diff-hunks|"
            "tri-state|sarif-precheck|identify|sig-key|changed-index|replay|linker-errors|"
            "beta-score|cluster|cfg-split|telemetry|lsp-frame"
        )
