"""bounty_r5_tools — R5 security-agent capabilities on the bounty MCP surface.

Registered onto the same ``FastMCP`` instance as ``bounty_mcp`` (imported at
the bottom of that file). All five R5 modules are exposed as JSON-in /
JSON-out tools:

* ``deepcode_security.fuzzing_infra``      -> ``bounty_fuzzing_infra``
* ``deepcode_security.patch_platform``     -> ``bounty_patch_platform``
* ``core.code_intel_modules`` -> ``bounty_code_intel``
* ``deepcode_security.fuzz_agent_loop``    -> ``bounty_fuzz_agent_loop``
* ``deepcode_security.artiphishell_tools`` -> ``bounty_artiphishell``
"""

from __future__ import annotations

import json
from typing import Any

from deepcode_security.artiphishell_tools import (
    cpv_matches_poi,
    parse_asan_frames,
    parse_test_output,
    poiguy_pick_top,
    summarize_asan_report,
    tester_for_language,
    validate_root_cause,
)
from core.code_intel_modules import (
    Editor,
    PathSuffixTree,
    crash_bucket_name,
    crash_dedup_token,
    decode_gtags_lines,
    disambiguate_definition,
    fuzzer_args,
    new_covered_lines,
    parse_lcov,
    plan_fuzz_workers,
    trim_tool_output,
)
from deepcode_security.fuzz_agent_loop import (
    SemanticError,
    classify_semantic_error,
    compute_coverage_metrics,
    extract_symptom,
    role_contract,
    score_trials,
    validate_role_output,
)
from deepcode_security.fuzzing_infra import (
    FunctionCoverageMap,
    derive_build_jobs,
    exit_code_status,
    merge_corpus,
    region_lines_from_llvm,
    resolve_settings,
    weighted_harness_choice,
)
from deepcode_security.patch_platform import (
    PatchPool,
    check_patch_ladder,
    choose_best_action,
    evaluate_patch_stages,
    parse_line_range_patch,
    reflect_last_action,
    sarif_match_action,
    sarif_request_key,
    schedule_round_robin,
    submission_terminal,
    verify_line_context,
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
    """Register the R5 tools on an existing FastMCP instance."""

    @mcp.tool()
    def bounty_fuzzing_infra(action: str, payload: str = "") -> str:
        """R5 Buttercup fuzzing-infra helpers. payload is JSON.

        action:
          exit-code        — {"returncode": int} -> ok/no_corpus/timeout/signal/error
          crash-token      — {"output": "..."} -> DEDUP_TOKEN join or sha256
          crash-bucket     — {"dedup": "..."} -> bucket dir name
          plan-workers     — {"core_share": int} -> secondary/primary split
          fuzzer-args      — {"workers": int, "artifact_prefix": "..."}
          merge-corpus     — {"local": [...], "remote": [...]} -> push/delete sets
          region-lines     — {"regions": [[line_start, col_start, line_end, col_end, count, ...]]}
          coverage-update  — {"old": {"covered_lines": n}, "new": {"total_lines", "covered_lines"}}
          weighted-harness — {"weights": [{"name", "weight"}]}
          derive-jobs      — {"task_id": "..."}
          settings         — {"overrides": {...}}
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "exit-code":
            return _ok(status=exit_code_status(int(data.get("returncode") or 0)))
        if action == "crash-token":
            return _ok(token=crash_dedup_token(str(data.get("output") or "")))
        if action == "crash-bucket":
            return _ok(bucket=crash_bucket_name(str(data.get("dedup") or "")))
        if action == "plan-workers":
            return _ok(plan=plan_fuzz_workers(int(data.get("core_share") or 1)))
        if action == "fuzzer-args":
            return _ok(
                args=fuzzer_args(
                    int(data.get("workers") or 1),
                    artifact_prefix=str(data.get("artifact_prefix") or "/tmp"),
                )
            )
        if action == "merge-corpus":
            res = merge_corpus(
                set(data.get("local") or []), set(data.get("remote") or [])
            )
            return _ok(
                local_only=sorted(res["local_only"]),
                push_remotely=sorted(res["push_remotely"]),
                delete_locally=sorted(res["delete_locally"]),
            )
        if action == "region-lines":
            lines = region_lines_from_llvm(data.get("regions") or [])
            return _ok(total=sorted(lines["total"]), covered=sorted(lines["covered"]))
        if action == "coverage-update":
            cov = FunctionCoverageMap()
            old = data.get("old") or {}
            new = data.get("new") or {}
            if old:
                cov.update(
                    harness="h",
                    package="p",
                    task_id="t",
                    function_name="f",
                    function_paths=["a.c"],
                    total_lines=int(old.get("total_lines") or 1),
                    covered_lines=int(old.get("covered_lines") or 0),
                )
            accepted = cov.update(
                harness="h",
                package="p",
                task_id="t",
                function_name="f",
                function_paths=["a.c"],
                total_lines=int(new.get("total_lines") or 1),
                covered_lines=int(new.get("covered_lines") or 0),
            )
            return _ok(accepted=accepted)
        if action == "weighted-harness":
            picked = weighted_harness_choice(data.get("weights") or [])
            return _ok(picked=picked)
        if action == "derive-jobs":
            return _ok(jobs=derive_build_jobs(str(data.get("task_id") or "t")))
        if action == "settings":
            return _ok(settings=resolve_settings(data.get("overrides") or {}))
        return _err(
            "action must be exit-code|crash-token|crash-bucket|plan-workers|fuzzer-args|"
            "merge-corpus|region-lines|coverage-update|weighted-harness|derive-jobs|settings"
        )

    @mcp.tool()
    def bounty_patch_platform(action: str, payload: str = "") -> str:
        """R5 Atlantis crs-patch/crs-sarif helpers. payload is JSON.

        action:
          choose-best      — {"actions": [{"variant", "diff", ...}]} -> highest score
          evaluate-stages  — {"apply": bool, "build": bool, "pov": bool, "tests": bool}
          reflect          — {"actions": [...]} -> reflection text for last failure
          parse-line-patch — {"text": "..."} -> LinePatch or error
          verify-context   — {"patch": {...}, "source_lines": [...]}
          check-ladder     — {"applicable", "buildable", "pov_ok", "tests_ok", "run_tests"}
          schedule         — {"agents": [...], "max_rounds": 1, "last_variant": "sound"}
          submission       — {"status": "accepted|passed|failed|..."} -> terminal bool
          pool             — {"pov_id", "record"} | {"pov_id", "status"} remove
          sarif-key        — {"kind": "pov_match", "parts": [...]}
          sarif-match      — {"action": "MATCHED|RETRIEVE|MATCHING|UNMATCHED"}
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "choose-best":
            best = choose_best_action(data.get("actions") or [])
            return _ok(action=best) if best else _err("no actions")
        if action == "evaluate-stages":
            flags = {
                key: (lambda k=key: bool(data.get(k)))
                for key in ("apply", "build", "pov", "tests")
                if key in data
            }
            return _ok(
                result=evaluate_patch_stages(
                    apply=flags.get("apply"),
                    build=flags.get("build"),
                    run_pov=flags.get("pov"),
                    run_tests=flags.get("tests"),
                )
            )
        if action == "reflect":
            return _ok(reflection=reflect_last_action(data.get("actions") or []))
        if action == "parse-line-patch":
            return json.dumps(
                parse_line_range_patch(str(data.get("text") or "")), ensure_ascii=False
            )
        if action == "verify-context":
            res = verify_line_context(
                data.get("patch") or {}, data.get("source_lines") or []
            )
            return json.dumps(res, ensure_ascii=False)
        if action == "check-ladder":
            res = check_patch_ladder(
                applicable=data.get("applicable"),
                buildable=data.get("buildable"),
                pov_ok=data.get("pov_ok"),
                tests_ok=data.get("tests_ok"),
                run_tests=bool(data.get("run_tests")),
            )
            return json.dumps(res, ensure_ascii=False)
        if action == "schedule":
            return _ok(
                schedule=schedule_round_robin(
                    data.get("agents") or [],
                    max_rounds=int(data.get("max_rounds") or 1),
                    early_exit=bool(data.get("early_exit", True)),
                    last_variant=data.get("last_variant"),
                )
            )
        if action == "submission":
            status = str(data.get("status") or "")
            return _ok(terminal=submission_terminal(status), status=status)
        if action == "pool":
            pool = PatchPool()
            if "record" in data:
                return _ok(
                    patched_again=pool.add_patch(
                        str(data.get("pov_id") or ""), data.get("record") or {}
                    )
                )
            return _ok(
                removed=pool.remove_patch(
                    str(data.get("pov_id") or ""), str(data.get("status") or "")
                )
            )
        if action == "sarif-key":
            try:
                key = sarif_request_key(
                    str(data.get("kind") or ""), *(data.get("parts") or [])
                )
            except ValueError as exc:
                return _err(str(exc))
            return _ok(key=key)
        if action == "sarif-match":
            return _ok(route=sarif_match_action(str(data.get("action") or "")))
        return _err(
            "action must be choose-best|evaluate-stages|reflect|parse-line-patch|"
            "verify-context|check-ladder|schedule|submission|pool|sarif-key|sarif-match"
        )

    @mcp.tool()
    def bounty_code_intel(action: str, payload: str = "") -> str:
        """R5 RoboDuck code-intel helpers. payload is JSON.

        action:
          decode-gtags   — {"loc_desc": "7 @n 42-1,16-1,20"} -> line numbers
          disambiguate   — {"candidates": [{file, start, end}], "line": int}
          trim-output    — {"text": "...", "limit": int}
          path-suffix    — {"paths": [...], "query": "b/c.c"}
          parse-lcov     — {"text": "..."} -> lines + functions
          coverage-new   — {"old": [lines], "new": [lines]} -> newly covered
          editor         — {"files": {"a.py": [...]}, "edits": [[path, start, end, [new_lines]]]}
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "decode-gtags":
            return _ok(lines=decode_gtags_lines(str(data.get("loc_desc") or "")))
        if action == "disambiguate":
            return json.dumps(
                disambiguate_definition(
                    data.get("candidates") or [], line=data.get("line")
                ),
                ensure_ascii=False,
            )
        if action == "trim-output":
            return _ok(
                text=trim_tool_output(
                    str(data.get("text") or ""), limit=int(data.get("limit") or 40960)
                )
            )
        if action == "path-suffix":
            tree = PathSuffixTree(data.get("paths") or [])
            try:
                norm = tree.normalize_path(str(data.get("query") or ""))
            except ValueError as exc:
                return _err(str(exc))
            return _ok(normalized=norm)
        if action == "parse-lcov":
            return _ok(parsed=parse_lcov(str(data.get("text") or "")))
        if action == "coverage-new":
            return _ok(
                new_lines=new_covered_lines(
                    data.get("old") or [], data.get("new") or []
                )
            )
        if action == "editor":
            ed = Editor(
                files={k: list(v) for k, v in (data.get("files") or {}).items()}
            )
            for edit in data.get("edits") or []:
                if len(edit) == 4:
                    ed.apply_edit(edit[0], int(edit[1]), int(edit[2]), edit[3])
            return _ok(files=ed.files, patches=ed.patch_num())
        return _err(
            "action must be decode-gtags|disambiguate|trim-output|path-suffix|parse-lcov|"
            "coverage-new|editor"
        )

    @mcp.tool()
    def bounty_fuzz_agent_loop(action: str, payload: str = "") -> str:
        """R5 oss-fuzz-gen agent/evaluator helpers. payload is JSON.

        action:
          classify        — {"fuzzlog", "compile_ok", "crashed", "cov_increased", "exit_code"}
          symptom         — {"fuzzlog"} -> extracted crash symptom
          semantic-desc   — {"err_type", "crash_symptom"} -> fix prompt description
          coverage-metrics— {"covered_lines", "total_lines", "baseline_covered"}
          score-trials    — {"trials": [{compile_ok, crash_type, coverage}]}
          role            — {"role": "prototyper|enhancer|..."} -> contract
          validate-role   — {"role", "text"} -> missing tags
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "classify":
            res = classify_semantic_error(
                fuzzlog=str(data.get("fuzzlog") or ""),
                compile_ok=bool(data.get("compile_ok", True)),
                crashed=bool(data.get("crashed", False)),
                cov_increased=data.get("cov_increased"),
                exit_code=data.get("exit_code"),
            )
            return _ok(semantic=res.to_dict(), description=res.error_desc())
        if action == "symptom":
            return _ok(symptom=extract_symptom(str(data.get("fuzzlog") or "")))
        if action == "semantic-desc":
            sem = SemanticError(
                str(data.get("err_type") or ""),
                crash_symptom=str(data.get("crash_symptom") or ""),
            )
            return _ok(description=sem.error_desc(), detail=sem.error_detail())
        if action == "coverage-metrics":
            return _ok(
                metrics=compute_coverage_metrics(
                    covered_lines=int(data.get("covered_lines") or 0),
                    total_lines=int(data.get("total_lines") or 0),
                    baseline_covered=int(data.get("baseline_covered") or 0),
                )
            )
        if action == "score-trials":
            return _ok(summary=score_trials(data.get("trials") or []))
        if action == "role":
            return _ok(contract=role_contract(str(data.get("role") or "")))
        if action == "validate-role":
            return _ok(
                missing=validate_role_output(
                    str(data.get("role") or ""), str(data.get("text") or "")
                )
            )
        return _err(
            "action must be classify|symptom|semantic-desc|coverage-metrics|score-trials|role|validate-role"
        )

    @mcp.tool()
    def bounty_artiphishell(action: str, payload: str = "") -> str:
        """R5 remaining Artiphishell helpers. payload is JSON.

        action:
          asan-frames       — {"text"} -> parsed stack frames + summary
          cpv-matches-poi   — {"cpv": {...}, "poi": {...}}
          validate-rca      — {"report": {...}} -> RCA constraint errors
          testguy-dispatch  — {"language": "c|java"}
          testguy-parse     — {"text"} -> tests/failed counts
          poiguy-top        — {"pois": [...], "limit": 10}
        """
        action = (action or "").strip().lower()
        data, err = _payload(payload)
        if err:
            return _err(err)
        assert data is not None
        if action == "asan-frames":
            text = str(data.get("text") or "")
            return _ok(
                frames=parse_asan_frames(text), summary=summarize_asan_report(text)
            )
        if action == "cpv-matches-poi":
            return _ok(
                match=cpv_matches_poi(data.get("cpv") or {}, data.get("poi") or {})
            )
        if action == "validate-rca":
            errors = validate_root_cause(data.get("report") or {})
            return json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False)
        if action == "testguy-dispatch":
            return _ok(tester=tester_for_language(str(data.get("language") or "")))
        if action == "testguy-parse":
            return _ok(parsed=parse_test_output(str(data.get("text") or "")))
        if action == "poiguy-top":
            return _ok(
                pois=poiguy_pick_top(
                    data.get("pois") or [], limit=int(data.get("limit") or 10)
                )
            )
        return _err(
            "action must be asan-frames|cpv-matches-poi|validate-rca|testguy-dispatch|"
            "testguy-parse|poiguy-top"
        )
