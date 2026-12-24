"""bounty_r3_tools — R3 security-agent capabilities on the bounty MCP surface.

Split out of ``bounty_mcp.py`` (which is already over its size ceiling) and
registered onto the same ``FastMCP`` instance at import time. All tools are
pure stdlib functions from the R3 modules:

* harness surface / evidence-first candidate selection / Tier-1 ranking
  (``core.harness_surface``)
* challenge manifests, graph invariants, preflight, repro oracle, quality
  suite (``deepcode_security.challenge_corpus``)
* decomposition signatures + rubric (``deepcode_security.dspy_signatures``)
* benign-vs-crash invariant mining (``deepcode_security.invariant_mining``)
* YAML-fence report parser / function filter / quantile (``core.code_model_eval``)
* libCRS resource/env/supported-target/SARIF checks (``deepcode_security.libcrs_contract``)

Each tool returns a JSON string (same contract as ``bounty_mcp`` tools).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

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
from core.code_model_eval import (
    P2Quantile,
    extract_functions,
    filter_members,
    parse_report,
)
from deepcode_security.dspy_signatures import RUBRIC_WEIGHTS, signatures
from core.harness_surface import (
    adopt_gate,
    base_tree,
    rollouts_per_iteration,
    score_dedup_partition,
    score_evidence,
    score_ranking,
    select_candidate,
    validate_ground_truth,
    validate_tree,
)
from deepcode_security.invariant_mining import mine_invariants
from deepcode_security.libcrs_contract import (
    ResourcePlan,
    SupportedTarget,
    plan_env,
    validate_bug_candidate_sarif,
)


def _ok(**kw: Any) -> str:
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _err(message: str, **kw: Any) -> str:
    return json.dumps({"ok": False, "error": message, **kw}, ensure_ascii=False)


def register(mcp: Any) -> None:
    """Register the R3 tools on an existing FastMCP instance."""

    @mcp.tool()
    def bounty_harness_surface(action: str, payload: str = "") -> str:
        """R3 harness-surface helpers. ``payload`` is a JSON string.

        action:
          cost    — {"k": 1} -> rollouts / proposer-session cost disclosure
          tree    — {"workflow": {...}} -> editable tree (workflow.json + prompts/*.md + tool_guidance.md)
          validate— {"workflow": {...}, "proposed": {rel: text}} -> validate_tree (single error string)
          adopt   — {"workflow": {...}, "proposed": {rel: text}, "yes": bool} -> diff + gate
          rank    — {"slices": {...}, "ground_truth": {...}} -> recall@k / nDCG@k / MRR / coverage
          select  — {"candidates": {...}, "base_runs": [...]} -> evidence-first winner
          score   — {"findings": [...]} -> weighted evidence vector
          dedupe  — {"predicted": {...}, "truth": {...}} -> tp/fp/fn/tn partition score
        """
        action = (action or "").strip().lower()
        data: dict[str, Any] = {}
        if payload.strip():
            try:
                parsed = json.loads(payload)
            except ValueError as exc:
                return _err(f"invalid payload JSON: {exc}")
            if not isinstance(parsed, dict):
                return _err("payload must be a JSON object")
            data = parsed
        if action == "cost":
            return _ok(**rollouts_per_iteration(int(data.get("k") or 1)))
        if action == "tree":
            return _ok(tree=base_tree(data.get("workflow") or {}))
        if action == "validate":
            base = base_tree(data.get("workflow") or {})
            proposed = {**base, **(data.get("proposed") or {})}
            try:
                return _ok(**validate_tree(proposed, base))
            except ValueError as exc:
                return _err(str(exc))
        if action == "adopt":
            base = base_tree(data.get("workflow") or {})
            proposed = {**base, **(data.get("proposed") or {})}
            return json.dumps(
                adopt_gate(base, proposed, yes=bool(data.get("yes"))),
                ensure_ascii=False,
            )
        if action == "rank":
            try:
                gt = validate_ground_truth(data.get("ground_truth") or {})
            except (TypeError, ValueError) as exc:
                return _err(str(exc))
            return _ok(
                metrics=score_ranking(data.get("slices") or {}, gt),
            )
        if action == "select":
            return json.dumps(
                select_candidate(
                    data.get("candidates") or {}, data.get("base_runs") or []
                ),
                ensure_ascii=False,
            )
        if action == "score":
            return _ok(evidence=score_evidence(data.get("findings") or []))
        if action == "dedupe":
            return _ok(
                partition=score_dedup_partition(
                    {int(k): int(v) for k, v in (data.get("predicted") or {}).items()},
                    {int(k): int(v) for k, v in (data.get("truth") or {}).items()},
                )
            )
        return _err("action must be cost|tree|validate|adopt|rank|select|score|dedupe")

    @mcp.tool()
    def bounty_challenge_corpus(action: str, payload: str = "") -> str:
        """R3 challenge-corpus helpers. payload is JSON (or a file path for ``file``).

        action:
          manifest — validate a challenge manifest (+ optional split/tuned_on registry check)
          registry — {"manifests": [...], "tuned_on": [...], "entries": [...]} -> scoring set + dedupe_tasks
          graph    — {"nodes": [...], "edges": [...], "harness_entries": [...], "reach_depths": {...}}
          preflight— {"task_file", "graph_path", "graph_meta", "harnesses"}
          repro    — {"expected_crash": {...}, "observed_output": "...", "exit_code": N}
          task     — strict task schema check (unknown key = error)
          suite    — {"suite": {...}, "runs": {...}} -> quality-suite gate
        """
        action = (action or "").strip().lower()
        try:
            data = json.loads(payload) if payload.strip() else {}
        except ValueError as exc:
            return _err(f"invalid payload JSON: {exc}")
        if not isinstance(data, dict):
            return _err("payload must be a JSON object")
        if action == "manifest":
            errors = validate_manifest_payload(data)
            manifest = ChallengeManifest.from_dict(data)
            tuned = bool(data.get("tuned_on"))
            if tuned:
                reg = CorpusRegistry()
                reg.register(manifest)
                reg.tuned_on.add(manifest.challenge)
                try:
                    reg.assert_not_tuned_on(manifest.challenge)
                except ValueError as exc:
                    errors.append(str(exc))
            return json.dumps(
                {
                    "ok": not errors,
                    "errors": errors,
                    "split": manifest.split,
                    "scan_mode": manifest.scan_mode,
                },
                ensure_ascii=False,
            )
        if action == "registry":
            reg = CorpusRegistry()
            for item in data.get("manifests") or []:
                reg.register(ChallengeManifest.from_dict(item))
            for ch in data.get("tuned_on") or []:
                reg.tuned_on.add(str(ch))
            return _ok(
                scoring=reg.scoring_set(),
                tuning=reg.tuning_set(),
                tasks=reg.dedupe_tasks(data.get("entries") or []),
            )
        if action == "graph":
            problems = validate_graph_nodes(
                data.get("nodes") or [],
                data.get("edges") or [],
                harness_entries=data.get("harness_entries") or [],
                reach_depths=data.get("reach_depths") or {},
            )
            return _ok(ok=all(not v for v in problems.values()), problems=problems)
        if action == "preflight":
            res = preflight_checks(
                task_file=data.get("task_file"),
                graph_path=data.get("graph_path"),
                graph_meta=data.get("graph_meta"),
                harnesses=data.get("harnesses") or [],
            )
            return json.dumps(res, ensure_ascii=False)
        if action == "repro":
            res = repro_matches(
                data.get("expected_crash") or {},
                data.get("observed_output") or "",
                exit_code=data.get("exit_code"),
            )
            return json.dumps(res, ensure_ascii=False)
        if action == "task":
            errors = task_schema_errors(data)
            return json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False)
        if action == "suite":
            res = validate_quality_suite(
                data.get("suite") or {}, runs=data.get("runs") or {}
            )
            return json.dumps(res, ensure_ascii=False)
        return _err("action must be manifest|registry|graph|preflight|repro|task|suite")

    @mcp.tool()
    def bounty_dspy_signatures(action: str = "list") -> str:
        """R3 decomposition signature library: list of named signatures or rubric weights."""
        action = (action or "list").strip().lower()
        if action == "list":
            return _ok(signatures=signatures())
        if action == "rubric":
            return _ok(weights=RUBRIC_WEIGHTS)
        return _err("action must be list|rubric")

    @mcp.tool()
    def bounty_invariant_mine(
        benign_lines: str = "",
        crash_lines: str = "",
        benign_file: str = "",
        crash_file: str = "",
    ) -> str:
        """R3 invariant mining (Artiphishell invariant-guy): benign trace observations →
        numeric invariants → crash-trace violations (``unique_to_crash`` flagged).

        Give trace text directly (newline-separated) or file paths. Trace line
        format: ``probe_<id> (file:line) var=0x.. var2=..``.
        """
        if benign_file:
            p = Path(benign_file).expanduser()
            if not p.is_file():
                return _err(f"benign_file not found: {p}")
            benign_lines = p.read_text(encoding="utf-8", errors="replace")
        if crash_file:
            p = Path(crash_file).expanduser()
            if not p.is_file():
                return _err(f"crash_file not found: {p}")
            crash_lines = p.read_text(encoding="utf-8", errors="replace")
        if not benign_lines.strip() or not crash_lines.strip():
            return _err("need both benign and crash trace lines")
        try:
            res = mine_invariants(benign_lines.splitlines(), crash_lines.splitlines())
        except ValueError as exc:
            return _err(str(exc))
        return json.dumps(res, ensure_ascii=False)

    @mcp.tool()
    def bounty_code_model(
        action: str = "functions", path: str = "", text: str = ""
    ) -> str:
        """R3 code-model helpers.

        action:
          parse-report — parse a ```yaml fenced report (``text`` or ``path``)
          functions    — extract + cheap-filter functions from a source file (``path``)
          sample       — sample items (``text`` = JSON list, or use ledger? not here)
        """
        action = (action or "functions").strip().lower()
        body = text
        if not body and path:
            p = Path(path).expanduser()
            if not p.is_file():
                return _err(f"file not found: {p}")
            body = p.read_text(encoding="utf-8", errors="replace")
        if action == "parse-report":
            try:
                report = parse_report(body)
            except ValueError as exc:
                return _err(str(exc))
            return _ok(report=report)
        if action == "functions":
            fns = filter_members(extract_functions(body), min_lines=0)
            return _ok(
                functions=[
                    {
                        "name": f.name,
                        "start": f.start_line,
                        "end": f.end_line,
                        "args": f.args,
                    }
                    for f in fns
                ]
            )
        return _err("action must be parse-report|functions")

    @mcp.tool()
    def bounty_libcrs_check(action: str, payload: str = "") -> str:
        """R3 libCRS contract checks. payload is JSON.

        action:
          resource  — {"cpuset": "0-3", "memory": "8G", "llm_budget": 50} -> parsed plan
          env       — {"base": {...}, "user": {...}, "system": {...}} -> effective env + ENV001/002 warnings
          supported — {"supported": {...}, "requested": {...}} -> supported_target match
          sarif     — a SARIF 2.1 bug-candidate document -> {ok, errors, candidates}
        """
        action = (action or "").strip().lower()
        try:
            data = json.loads(payload) if payload.strip() else {}
        except ValueError as exc:
            return _err(f"invalid payload JSON: {exc}")
        if not isinstance(data, dict):
            return _err("payload must be a JSON object")
        if action == "resource":
            try:
                res = ResourcePlan(
                    cpuset=str(data.get("cpuset") or ""),
                    memory=str(data.get("memory") or ""),
                    llm_budget=data.get("llm_budget"),
                ).validate()
            except ValueError as exc:
                return _err(str(exc))
            return _ok(**res)
        if action == "env":
            plan = plan_env(
                data.get("base") or {},
                data.get("user") or {},
                data.get("system") or {},
            )
            return _ok(effective=plan.effective_env, warnings=plan.warnings)
        if action == "supported":
            spec = data.get("supported") or {}
            if not isinstance(spec, Mapping):
                return _err("supported must be an object")
            try:
                target = SupportedTarget(
                    **{k: tuple(v) for k, v in spec.items() if v is not None}
                )
            except TypeError as exc:
                return _err(str(exc))
            return json.dumps(
                target.supports(data.get("requested") or {}), ensure_ascii=False
            )
        if action == "sarif":
            return json.dumps(validate_bug_candidate_sarif(data), ensure_ascii=False)
        return _err("action must be resource|env|supported|sarif")

    @mcp.tool()
    def bounty_quantile_threshold(values: str = "", quantile: float = 0.8) -> str:
        """R3 streaming P² quantile threshold over a JSON list of scores (or comma text)."""
        raw = (values or "").strip()
        if not raw:
            return _err("values is empty")
        try:
            nums = (
                json.loads(raw)
                if raw.startswith("[")
                else [float(v) for v in raw.split(",") if v.strip()]
            )
        except (ValueError, TypeError) as exc:
            return _err(f"invalid values: {exc}")
        if not isinstance(nums, list):
            return _err("values must be a list")
        q = P2Quantile(float(quantile))
        for value in nums:
            q.add(float(value))
        return _ok(threshold=q.current_threshold(), count=q.count, quantile=q.q)
