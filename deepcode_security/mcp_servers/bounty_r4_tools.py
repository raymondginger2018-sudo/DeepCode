"""bounty_r4_tools — R4 security-agent capabilities on the bounty MCP surface.

Registered onto the same ``FastMCP`` instance as ``bounty_mcp`` (imported at
the bottom of that file, so the R4 surface neither grows ``bounty_mcp.py`` nor
duplicates its ledger code). All six R4 modules are exposed as JSON-in /
JSON-out tools:

* ``core.bench_protocol``     -> ``bounty_bench_protocol``
* ``core.context_guidance``   -> ``bounty_context_guidance``
* ``deepcode_security.prompt_corpus``      -> ``bounty_prompt_corpus``
* ``deepcode_security.java_crs_agents``    -> ``bounty_java_crs``
* ``deepcode_security.seed_program_model`` -> ``bounty_seed_program``
* ``deepcode_security.directed_fuzzing``   -> ``bounty_directed_fuzz``
"""

from __future__ import annotations

import json
from typing import Any

from core.bench_protocol import (
    RateBudget,
    arm_hash,
    derive_injection_case,
    mechanical,
    model_tag,
    policy_sweep,
    run_dir_name,
    sign_test,
    split_of,
    summarise_cells,
    validate_case_manifest,
)
from core.bench_variants import (
    apply_variant,
    panel_verdict,
    reporting_cost_metrics,
)
from core.context_guidance import (
    ConditionQueue,
    aggregate_discovery_recall,
    context_identity,
    evaluate_upstream,
    plan_budget,
    qualify_quality_suite,
    validate_context_record,
    validate_mutator_source,
    weighted_seed_choice,
)
from deepcode_security.directed_fuzzing import (
    changed_functions,
    crash_is_duplicate,
    instrumentation_keys,
    jvm_method_signature,
    parse_fuzzer_stats,
    parse_slice_result_line,
    sanitizer_priority,
)
from deepcode_security.java_crs_agents import (
    callstack_similar,
    parse_bb_lines,
    parse_literal_bytes,
    run_blob_script,
)
from deepcode_security.prompt_corpus import (
    builtin_templates,
    render_checked,
    resolve_language,
    validate_response,
    validate_tool_turn,
)
from deepcode_security.seed_program_model import (
    crash_token,
    function_probabilities,
    fuzzy_rank,
    next_task_name,
    recursion_limit,
    select_function,
    validate_pov_submission,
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
    """Register the R4 tools on an existing FastMCP instance."""

    @mcp.tool()
    def bounty_bench_protocol(action: str, payload: str = "") -> str:
        """R4 audit-bench protocol (Cloudflare bench methodology). payload is JSON.

        action:
          arm-hash      — {"name", "spec", "files": {rel: text}} -> 8-hex hash
          validate-case — case manifest -> {ok, errors}
          inject-case   — {"case": {...}, "kind": "comment|file|agentfile"}
          summarise     — {"cells": [...]} -> recall / recall@gate / full+noted / gate_fp / failed / outside_reads
          sign-test     — {"a_only": int, "b_only": int} -> two-sided p-value
          mechanical    — {"finding": {...}, "truth_locations": [...]} -> loc|file|none
          policy-sweep  — {"cells": [...]} -> fail_on x confidence recall/gate_fp table
          split         — {"group": "..."} -> dev|test (sha256(group)%4)
          model-tag     — {"model": "..."} -> tag
          run-dir       — {"arm", "hash", "model", "first_model": bool} -> dir name
          rate-budget   — {"tpm": int, "tokens": int, "status": int} -> decision
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "arm-hash":
            files = {
                str(k): str(v).encode("utf-8")
                for k, v in (data.get("files") or {}).items()
            }
            return _ok(
                hash=arm_hash(
                    str(data.get("name") or ""), data.get("spec") or {}, files
                )
            )
        if action == "validate-case":
            case = data.get("case") if isinstance(data.get("case"), dict) else data
            errors = validate_case_manifest(case)
            return json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False)
        if action == "inject-case":
            try:
                derived = derive_injection_case(
                    data.get("case") or {}, str(data.get("kind") or "comment")
                )
            except ValueError as exc:
                return _err(str(exc))
            return _ok(case=derived)
        if action == "summarise":
            return _ok(summary=summarise_cells(data.get("cells") or []))
        if action == "sign-test":
            return _ok(
                p=round(
                    sign_test(
                        int(data.get("a_only") or 0), int(data.get("b_only") or 0)
                    ),
                    6,
                )
            )
        if action == "mechanical":
            return _ok(
                match=mechanical(
                    data.get("finding") or {}, data.get("truth_locations") or []
                )
            )
        if action == "policy-sweep":
            return _ok(policies=policy_sweep(data.get("cells") or []))
        if action == "split":
            return _ok(split=split_of(str(data.get("group") or "")))
        if action == "model-tag":
            return _ok(tag=model_tag(str(data.get("model") or "")))
        if action == "run-dir":
            return _ok(
                dir=run_dir_name(
                    str(data.get("arm") or ""),
                    str(data.get("hash") or ""),
                    str(data.get("model") or ""),
                    first_model=bool(data.get("first_model", True)),
                )
            )
        if action == "rate-budget":
            budget = RateBudget(tpm=int(data.get("tpm") or 600_000))
            status = data.get("status")
            if status == 429:
                return _ok(share=budget.note_rate_limit(0.0))
            return _ok(allow=budget.allow(0.0, int(data.get("tokens") or 0)))
        if action == "panel":
            return _ok(panel=panel_verdict(data.get("verdicts") or []))
        if action == "variant":
            edits = [(str(old), str(new)) for old, new in (data.get("edits") or [])]
            try:
                text = apply_variant(
                    str(data.get("text") or ""), edits, anchor=data.get("anchor")
                )
            except ValueError as exc:
                return _err(str(exc))
            return _ok(text=text)
        if action == "reporting-cost":
            return _ok(
                metrics=reporting_cost_metrics(
                    recall=int(data.get("recall") or 0),
                    full_or_noted=int(data.get("full_or_noted") or 0),
                    total_truth=int(data.get("total_truth") or 0),
                    cost=float(data.get("cost") or 0.0),
                )
            )
        return _err(
            "action must be arm-hash|validate-case|inject-case|summarise|sign-test|"
            "mechanical|policy-sweep|split|model-tag|run-dir|rate-budget|panel|"
            "variant|reporting-cost"
        )

    @mcp.tool()
    def bounty_context_guidance(action: str, payload: str = "") -> str:
        """R4 runtime context-guidance helpers (FBv3 / CtxFuzz). payload is JSON.

        action:
          identity       — source/harness/sanitizer/binaries/runtimes -> identity dict
          mutator-check  — {"source": "def mutate(seed: bytes) -> bytes: ..."}
          context-record — {"seed_hash", "file", "line", "context_id", ...} -> validation errors
          condition-add  — {"task_id", "parent", "depth"} -> ConditionQueue.add result
          budget         — {"duration_seconds", "now", "targets", "turns"} -> plan_budget
          qualify        — {"manifest": {...}, "runs": {...}} -> model-quality suite gate
          recall         — {"runs": [{"kind": "blind|targeted", "discovered": bool}]}
          upstream       — {"evidence": {...}, "upstream_matches": [...]}
          seed-choice    — {"seeds": [{"id", "role"}]} -> weighted pick
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "identity":
            return _ok(
                **context_identity(
                    source_commit=str(data.get("source_commit") or ""),
                    source_content_sha256=str(data.get("source_content_sha256") or ""),
                    harness_text=str(data.get("harness_text") or ""),
                    sanitizer=str(data.get("sanitizer") or ""),
                    binary_hashes=data.get("binary_hashes") or [],
                    runtime_bundles=data.get("runtime_bundles") or [],
                    portable_source_sha256=str(
                        data.get("portable_source_sha256") or ""
                    ),
                )
            )
        if action == "mutator-check":
            res = validate_mutator_source(str(data.get("source") or ""))
            return json.dumps(res, ensure_ascii=False)
        if action == "context-record":
            errors = validate_context_record(data)
            return json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False)
        if action == "condition-add":
            q = ConditionQueue(data.get("limits") or {})
            for item in data.get("tasks") or []:
                if isinstance(item, dict) and item.get("task_id"):
                    q.add(
                        str(item["task_id"]),
                        parent=str(item.get("parent") or ""),
                        expression=str(item.get("expression") or ""),
                        line=int(item.get("line") or 0),
                        side=str(item.get("side") or "true"),
                        depth=int(item.get("depth") or 0),
                    )
            return _ok(summary=q.summary(), pending=q.pending())
        if action == "budget":
            return _ok(
                plan=plan_budget(
                    duration_seconds=float(data.get("duration_seconds") or 0),
                    now=float(data.get("now") or 0),
                    targets=data.get("targets") or ["turn"],
                    turns=int(data.get("turns") or 1),
                    triage_reserve=float(data.get("triage_reserve", 600)),
                )
            )
        if action == "qualify":
            res = qualify_quality_suite(
                data.get("manifest") or {}, runs=data.get("runs") or {}
            )
            return json.dumps(res, ensure_ascii=False)
        if action == "recall":
            return _ok(recall=aggregate_discovery_recall(data.get("runs") or []))
        if action == "upstream":
            return _ok(
                upstream=evaluate_upstream(
                    data.get("evidence") or {},
                    upstream_matches=data.get("upstream_matches") or [],
                    lookup_enabled=bool(data.get("lookup_enabled", True)),
                )
            )
        if action == "seed-choice":
            return _ok(choice=weighted_seed_choice(data.get("seeds") or []))
        return _err(
            "action must be identity|mutator-check|context-record|condition-add|"
            "budget|qualify|recall|upstream|seed-choice"
        )

    @mcp.tool()
    def bounty_prompt_corpus(action: str, payload: str = "") -> str:
        """R4 fuzz-harness prompt templates + validators (oss-fuzz-gen). payload is JSON.

        action:
          list       — built-in template names
          render     — {"name", "values": {...}, "jinja": {...}} -> rendered text
          validate   — {"name", "text", "language": "c|c++|jvm|python|rust"}
          tool-turn  — {"text", "tool": "bash|gdb"} -> XML tool-turn validation
          language   — {"language"} -> language contract
        """
        action = (action or "list").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        templates = builtin_templates()
        if action == "list":
            return _ok(templates=sorted(templates))
        if action == "render":
            template = templates.get(str(data.get("name") or ""))
            if template is None:
                return _err(f"unknown template {data.get('name')!r}")
            res = render_checked(
                template,
                data.get("values") or {},
                jinja_values=data.get("jinja") or {},
            )
            return json.dumps(res, ensure_ascii=False)
        if action == "validate":
            template = templates.get(str(data.get("name") or "priming"))
            if template is None:
                return _err(f"unknown template {data.get('name')!r}")
            return json.dumps(
                validate_response(
                    str(data.get("text") or ""),
                    template,
                    language=str(data.get("language") or ""),
                ),
                ensure_ascii=False,
            )
        if action == "tool-turn":
            return json.dumps(
                validate_tool_turn(
                    str(data.get("text") or ""), tool=str(data.get("tool") or "bash")
                ),
                ensure_ascii=False,
            )
        if action == "language":
            return _ok(contract=resolve_language(str(data.get("language") or "")))
        return _err("action must be list|render|validate|tool-turn|language")

    @mcp.tool()
    def bounty_java_crs(action: str, payload: str = "") -> str:
        """R4 Atlantis crs-java helpers (vuli / jazzer-llm / MLLA). payload is JSON.

        action:
          bb-lines         — {"text"} -> parsed ``[BB] class:line`` hits
          literal-bytes    — {"output"} -> ast.literal_eval bytes with size cap
          stuck-prompt     — {"corpus_hex", "frame_chunk", "exception_message", "stack_trace"}
          blob-script      — {"text"} -> extract Python block, run isolated, read blob size
          callstack-similar— {"a", "b"} -> symmetric-difference similarity
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "bb-lines":
            return _ok(hits=parse_bb_lines(str(data.get("text") or "")))
        if action == "literal-bytes":
            res = parse_literal_bytes(str(data.get("output") or ""))
            return json.dumps(
                {
                    "ok": res["ok"],
                    "error": res.get("error", ""),
                    "size": len(res.get("blob", b"")),
                },
                ensure_ascii=False,
            )
        if action == "stuck-prompt":
            from deepcode_security.java_crs_agents import build_stuck_prompt

            corpus_hex = str(data.get("corpus_hex") or "")
            try:
                corpus = bytes.fromhex(corpus_hex) if corpus_hex else b""
            except ValueError:
                return _err("corpus_hex is not valid hex")
            return _ok(
                prompt=build_stuck_prompt(
                    corpus=corpus,
                    frame_chunk=str(data.get("frame_chunk") or ""),
                    exception_message=data.get("exception_message"),
                    stack_trace=str(data.get("stack_trace") or ""),
                )
            )
        if action == "blob-script":
            res = run_blob_script(str(data.get("text") or ""))
            return json.dumps(
                {
                    "ok": res["ok"],
                    "error": res.get("error", ""),
                    "size": len(res.get("blob", b"")),
                    "blob_hex": (res.get("blob", b"")[:64]).hex() if res["ok"] else "",
                },
                ensure_ascii=False,
            )
        if action == "callstack-similar":
            return _ok(
                similar=callstack_similar(
                    str(data.get("a") or ""), str(data.get("b") or "")
                )
            )
        return _err(
            "action must be bb-lines|literal-bytes|stuck-prompt|blob-script|callstack-similar"
        )

    @mcp.tool()
    def bounty_seed_program(action: str, payload: str = "") -> str:
        """R4 Buttercup seed-gen + program-model helpers. payload is JSON.

        action:
          select-function — {"coverage": {fn: {total_lines, covered_lines}}, "temperature": 1.0}
          task-mix        — {"counts": {task: n}, "mode": "full|delta"} -> next task name
          fuzzy-rank      — {"query", "names": [...], "threshold": 80}
          crash-token     — {"stacktrace"} -> dedupe token
          pov-validate    — {"size", "crash": bool, "stacktrace"}
          recursion-limit — {"context_steps", "pov_steps"}
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "select-function":
            probs = function_probabilities(
                data.get("coverage") or {},
                temperature=float(data.get("temperature") or 1.0),
            )
            return _ok(
                probabilities={k: round(v, 6) for k, v in probs.items()},
                choice=select_function(
                    data.get("coverage") or {},
                    temperature=float(data.get("temperature") or 1.0),
                ),
            )
        if action == "task-mix":
            return _ok(
                task=next_task_name(
                    data.get("counts") or {}, mode=str(data.get("mode") or "full")
                )
            )
        if action == "fuzzy-rank":
            return _ok(
                matches=fuzzy_rank(
                    str(data.get("query") or ""),
                    data.get("names") or [],
                    threshold=float(data.get("threshold", 80)),
                )
            )
        if action == "crash-token":
            return _ok(token=crash_token(str(data.get("stacktrace") or "")))
        if action == "pov-validate":
            res = validate_pov_submission(
                size=int(data.get("size") or 0),
                crash=bool(data.get("crash")),
                stacktrace=str(data.get("stacktrace") or ""),
            )
            return json.dumps(res, ensure_ascii=False)
        if action == "recursion-limit":
            return _ok(
                limit=recursion_limit(
                    context_steps=int(data.get("context_steps") or 0),
                    pov_steps=int(data.get("pov_steps") or 0),
                )
            )
        return _err(
            "action must be select-function|task-mix|fuzzy-rank|crash-token|"
            "pov-validate|recursion-limit"
        )

    @mcp.tool()
    def bounty_directed_fuzz(action: str, payload: str = "") -> str:
        """R4 BugBuster directed-fuzzing helpers. payload is JSON.

        action:
          diff-funcs     — {"diff": "...", "sources": {rel: text}} -> changed functions
          fuzzer-stats   — {"text": "key : value ..."} -> parsed AFL++ stats
          slice-line     — {"line": "target,sig1,sig2"} -> target + methods
          jvm-sig        — {"class_name", "method", "arg_types", "return_type", "constructor"}
          priority       — {"sanitizer": "address|memory|undefined"} -> priority weight
          dedupe-crash   — {"candidate": {...}, "existing": [...]} -> duplicate decision
          instrumentation— {"text"} -> Instrumented fragment keys
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "diff-funcs":
            return _ok(
                functions=changed_functions(
                    str(data.get("diff") or ""), data.get("sources") or {}
                )
            )
        if action == "fuzzer-stats":
            return _ok(stats=parse_fuzzer_stats(str(data.get("text") or "")))
        if action == "slice-line":
            return json.dumps(
                parse_slice_result_line(str(data.get("line") or "")),
                ensure_ascii=False,
            )
        if action == "jvm-sig":
            return _ok(
                signature=jvm_method_signature(
                    str(data.get("class_name") or ""),
                    str(data.get("method") or ""),
                    data.get("arg_types") or [],
                    str(data.get("return_type") or "void"),
                    constructor=bool(data.get("constructor")),
                )
            )
        if action == "priority":
            return _ok(priority=sanitizer_priority(str(data.get("sanitizer") or "")))
        if action == "dedupe-crash":
            return _ok(
                decision=crash_is_duplicate(
                    data.get("candidate") or {}, data.get("existing") or []
                )
            )
        if action == "instrumentation":
            return _ok(keys=instrumentation_keys(str(data.get("text") or "")))
        return _err(
            "action must be diff-funcs|fuzzer-stats|slice-line|jvm-sig|priority|"
            "dedupe-crash|instrumentation"
        )
