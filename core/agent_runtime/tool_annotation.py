"""Signals attached to a tool event from the tool's output (R4–R6 borrowings).

Extracted from ``AgentRunner._annotate_tool_event`` so the runner loop stays
readable; ``AgentRunner._annotate_tool_event`` remains as a thin delegating
shim for existing callers and tests.

Every annotation is additive and only fires when the output actually carries
the marker: no text is rewritten, and an ordinary result gets no new keys.
"""

from __future__ import annotations

import json
from typing import Any


def annotate_tool_event(result: str, event: dict[str, Any]) -> dict[str, Any]:
    """Attach structured signals found in ``result`` onto ``event`` (in place)."""

    if "[BB]" in result:
        from deepcode_security.java_crs_agents import parse_bb_lines

        hits = parse_bb_lines(result)
        if hits:
            event["bb_hits"] = str(len(hits))
    if "--- " in result and "+++ " in result and "@@" in result:
        from deepcode_security.directed_fuzzing import parse_unified_diff

        changes = parse_unified_diff(result)
        if changes:
            event["diff_files"] = str(len({c.file for c in changes}))
            event["diff_lines"] = str(len(changes))
    if result.startswith("[exit ") and event.get("status") == "ok":
        from deepcode_security.fuzzing_infra import exit_code_status

        head = result[6:].partition("]")[0]
        if head.isdigit():
            status = exit_code_status(int(head))
            if not status["ok"]:
                event["exit_status"] = str(status["status"])
    if "AddressSanitizer" in result or "ERROR: libFuzzer" in result:
        from deepcode_security.artiphishell_tools import parse_asan_frames
        from deepcode_security.fuzz_agent_loop import (
            classify_semantic_error,
            extract_symptom,
        )

        frames = parse_asan_frames(result)
        if frames:
            event["asan_frames"] = str(len(frames))
        symptom = extract_symptom(result)
        if symptom:
            event["symptom"] = symptom[:80]
        outcome = classify_semantic_error(
            fuzzlog=result,
            compile_ok=True,
            crashed=True,
            cov_increased=None,
        )
        if outcome.has_err:
            event["semantic_error"] = outcome.err_type
    # R6 (deepcode_security.fuzzgen_toolkit): compiler/linker diagnostics annotated for
    # the record — error classes and undefined symbols, no text mutated.
    if "error:" in result or "undefined reference to" in result:
        from deepcode_security.artiphishell_extra import parse_linker_errors
        from deepcode_security.fuzzgen_toolkit import classify_compile_error

        classes = classify_compile_error(result)
        if classes:
            event["compile_errors"] = ",".join(sorted(classes))
        if "undefined reference to" in result:
            symbols = parse_linker_errors(result)
            if symbols:
                event["linker_errors"] = str(len(symbols))
    # R6 (deepcode_security.artiphishell_extra): a SARIF document with no results is a
    # pre-LLM false positive; record the precheck verdict on the event.
    if '"runs"' in result and '"results"' in result and result.lstrip().startswith("{"):
        from deepcode_security.artiphishell_extra import sarif_precheck

        try:
            verdict = sarif_precheck(json.loads(result))
            if not verdict["ok"]:
                event["sarif_precheck"] = "FP"
        except (ValueError, TypeError):
            pass
    return event
