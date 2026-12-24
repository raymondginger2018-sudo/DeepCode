"""CLI handlers for the Paper2Code extraction modules.

Backs three subcommands registered in ``scripts/codemender_tools.py``:

- ``paper-contract`` — ReproAgent-style persistent implementation contract
  (build from paper text + optional reference repo, render dual channels,
  report coverage gaps, validate, fingerprint).
- ``replication`` — Veritas-style replication harness (plan validation and
  withheld rendering, deterministic run-log checks, claim verification and
  weighted Replication Score, reproduce.sh and CLI-agent argv builders).
- ``replication-grade`` — PaperBench-style rubric grader + CORE-Bench capsule
  helpers (validate rubric tree, offline scoring by leaf id, judge prompts,
  judge-response parsing, ARS metrics, capsule prompt/manifest).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _emit(payload: Any, as_json: bool, text_lines: list[str] | None = None) -> None:
    if as_json or text_lines is None:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for line in text_lines:
            print(line)


# --- paper-contract --------------------------------------------------------


def _cmd_paper_contract(args: argparse.Namespace) -> int:
    from core.implementation_contract import (
        build_contract_from_text,
        load_contract,
        save_contract,
    )

    action = args.action
    if action == "build":
        if args.paper_file:
            paper_text = Path(args.paper_file).read_text(encoding="utf-8")
        else:
            paper_text = args.paper_text or ""
        if not paper_text.strip():
            print("paper-contract build: need --paper-file or --paper-text")
            return 2
        contract = build_contract_from_text(
            paper_text,
            args.paper_id or Path(args.paper_file or "paper").stem,
            repo_root=args.repo or None,
            max_requirements=args.max_requirements or 30,
        )
        if args.out:
            save_contract(contract, args.out)
        coverage = contract.coverage()
        payload = {
            "contract": contract.to_dict(),
            "coverage": coverage,
            "tickets": [ticket.to_dict() for ticket in contract.repair_tickets()],
            "fingerprint": contract.fingerprint(),
        }
        _emit(
            payload,
            args.json,
            [
                (
                    f"paper={contract.paper_id} requirements={coverage['requirements']} "
                    f"work_packages={coverage['work_packages']} "
                    f"file_contracts={coverage['file_contracts']} "
                    f"evidence={coverage['evidence']} "
                    f"coverage={coverage['coverage_ratio']:.2f}"
                ),
                *([f"saved={args.out}"] if args.out else []),
            ],
        )
        return 0
    contract = load_contract(args.contract)
    if action == "status":
        payload = {
            "coverage": contract.coverage(),
            "validation": contract.validate(),
            "tickets": [ticket.to_dict() for ticket in contract.repair_tickets()],
            "fingerprint": contract.fingerprint(),
        }
        _emit(
            payload,
            args.json,
            [
                (
                    f"paper={contract.paper_id} fingerprint={payload['fingerprint'][:12]} "
                    f"coverage={payload['coverage']['coverage_ratio']:.2f} "
                    f"tickets={len(payload['tickets'])} valid={payload['validation']['ok']}"
                ),
            ],
        )
        return 0
    if action == "render":
        print(contract.render(args.channel or "both", max_chars=args.max_chars or None))
        return 0
    if action == "gaps":
        tickets = [ticket.to_dict() for ticket in contract.repair_tickets()]
        _emit(
            tickets,
            args.json,
            [f"{t['ticket_id']} [{t['severity']}] {t['kind']} {t['target_id']}: {t['detail']}"
             for t in tickets] or ["(no gaps)"],
        )
        return 0
    if action == "validate":
        result = contract.validate()
        _emit(
            result,
            args.json,
            [
                (
                    f"ok={result['ok']} errors={len(result['errors'])} "
                    f"warnings={len(result['warnings'])}"
                ),
                *result["errors"],
                *result["warnings"],
            ],
        )
        return 0 if result["ok"] else 2
    print(contract.fingerprint())
    return 0


# --- replication -----------------------------------------------------------


def _cmd_replication(args: argparse.Namespace) -> int:
    from deepcode_security.replication_harness import (
        ReplicationPlan,
        build_agent_argv,
        claims_from_payload,
        evaluate_execution,
        find_reported_value_leaks,
        render_plan_for_agent,
        render_reproduce_script,
        score_breakdown,
        verdicts_from_payload,
        verify_claims,
    )

    action = args.action
    if action == "validate-plan":
        plan = ReplicationPlan.from_dict(_load_json(args.plan))
        claims = claims_from_payload(_load_json(args.claims))
        result = plan.validate(claims)
        _emit(
            result,
            args.json,
            [
                (
                    f"ok={result['ok']} errors={len(result['errors'])} "
                    f"warnings={len(result['warnings'])}"
                ),
                *result["errors"],
                *result["warnings"],
            ],
        )
        return 0 if result["ok"] else 2
    if action == "render-plan":
        plan = ReplicationPlan.from_dict(_load_json(args.plan))
        claims = claims_from_payload(_load_json(args.claims))
        text = render_plan_for_agent(plan, claims)
        leaks = find_reported_value_leaks(text, claims)
        print(text)
        if leaks:
            print(f"[leak-guard] {len(leaks)} reported value(s) still present", flush=True)
            return 1
        return 0
    if action == "check-run":
        plan = ReplicationPlan.from_dict(_load_json(args.plan))
        run_log = _load_json(args.run_log)
        if isinstance(run_log, dict):
            run_log = run_log.get("run_log", [])
        cwd = Path(args.cwd) if args.cwd else None
        exists = (lambda rel: (cwd / rel).exists()) if cwd else None
        result = evaluate_execution(plan, run_log, exists_fn=exists)
        _emit(
            result,
            args.json,
            [
                (
                    f"passed={result['passed']} issues={len(result['issues'])} "
                    f"fixes={result['checks']['fix_count']} "
                    f"wall_clock_s={result['checks']['wall_clock_s']}"
                ),
                *result["issues"],
            ],
        )
        return 0 if result["passed"] else 1
    if action == "verify":
        claims = claims_from_payload(_load_json(args.claims))
        replicated = _load_json(args.replicated)
        if isinstance(replicated, dict) and "replicated" in replicated:
            replicated = replicated["replicated"]
        judgments: dict[str, tuple[str, str]] = {}
        if args.judgments:
            raw = _load_json(args.judgments)
            for cid, entry in (raw.get("judgments", raw) if isinstance(raw, dict) else {}).items():
                if isinstance(entry, dict):
                    judgments[cid] = (str(entry["status"]), str(entry.get("rationale", "")))
                else:
                    judgments[cid] = (str(entry[0]), str(entry[1]) if len(entry) > 1 else "")
        verdicts = verify_claims(
            claims,
            replicated,
            rel_tol=args.rel_tol,
            sigma=args.sigma,
            judgments=judgments,
        )
        breakdown = score_breakdown(claims, verdicts)
        payload = {
            "verdicts": [verdict.to_dict() for verdict in verdicts],
            "score": breakdown["score"],
            "breakdown": breakdown,
        }
        if args.out:
            Path(args.out).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        _emit(
            payload,
            args.json,
            [
                f"{v['claim_id']}: {v['status']} {v.get('comparison', '')}".rstrip()
                for v in payload["verdicts"]
            ]
            + [f"replication_score={payload['score']} applicable={breakdown['applicable_claims']}"],
        )
        return 0
    if action == "score":
        claims = claims_from_payload(_load_json(args.claims))
        verdicts = verdicts_from_payload(_load_json(args.verdicts))
        breakdown = score_breakdown(claims, verdicts)
        _emit(
            breakdown,
            args.json,
            [
                (
                    f"replication_score={breakdown['score']} "
                    f"applicable={breakdown['applicable_claims']} "
                    f"total_weight={breakdown['total_weight']}"
                )
            ],
        )
        return 0
    if action == "reproduce-script":
        print(render_reproduce_script(args.entry, args.output or []), end="")
        return 0
    argv = build_agent_argv(args.agent, args.prompt or "", extra_args=tuple(args.extra or []))
    print(json.dumps(argv, ensure_ascii=False))
    return 0


# --- replication-grade -----------------------------------------------------


def _cmd_replication_grade(args: argparse.Namespace) -> int:
    from deepcode_security.replication_grader import (
        CapsuleTask,
        RubricNode,
        build_file_ranking_prompt,
        build_judge_task_prompt,
        capsule_manifest,
        capsule_prompt,
        compute_agg_stats,
        compute_ars,
        grade_with_scores,
        parse_judge_response,
        per_paper_results,
        validate_tree,
    )

    action = args.action
    if action == "validate":
        try:
            payload = _load_json(args.rubric)
            node = payload.get("rubric", payload) if isinstance(payload, dict) else payload
            root = RubricNode.from_dict(node)
        except (ValueError, KeyError, TypeError) as exc:
            _emit({"ok": False, "errors": [str(exc)], "nodes": 0}, args.json, [f"ok=False {exc}"])
            return 2
        result = validate_tree(root)
        _emit(
            result,
            args.json,
            [
                (
                    f"ok={result['ok']} nodes={result['nodes']} "
                    f"errors={len(result['errors'])}"
                ),
                *result["errors"],
            ],
        )
        return 0 if result["ok"] else 2
    if action == "score":
        payload = _load_json(args.rubric)
        node = payload.get("rubric", payload) if isinstance(payload, dict) else payload
        root = RubricNode.from_dict(node)
        scores = _load_json(args.scores)
        if isinstance(scores, dict) and "scores" in scores:
            scores = scores["scores"]
        result = grade_with_scores(root, scores)
        _emit(
            result,
            args.json,
            [
                (
                    f"score={result['score']:.4f} leaves={result['num_leaf_nodes']} "
                    f"invalid={result['num_invalid_leaf_nodes']}"
                )
            ],
        )
        return 0
    if action == "prompts":
        if args.criterion:
            print(build_file_ranking_prompt(args.criterion))
        else:
            print(
                build_judge_task_prompt(
                    code_only=args.code_only, resources_provided=args.resources_provided
                )
            )
        return 0
    if action == "parse":
        text = args.text or ""
        if args.file:
            text = Path(args.file).read_text(encoding="utf-8")
        print(json.dumps(parse_judge_response(text), ensure_ascii=False, indent=2))
        return 0
    if action == "ars":
        data = _load_json(args.results)
        if isinstance(data, dict):
            results = per_paper_results(data)
            scores = [row["score"] for row in results]
        else:
            results = data
            scores = data
        payload = {"ars": compute_ars(scores), "stats": compute_agg_stats(scores)}
        if isinstance(data, dict):
            payload["per_paper"] = results
        _emit(
            payload,
            args.json,
            [
                (
                    f"ars={payload['ars']} count={payload['stats']['count']} "
                    f"mean={payload['stats']['mean']}"
                )
            ],
        )
        return 0
    if action == "capsule-prompt":
        if args.task:
            task = CapsuleTask.from_dict(_load_json(args.task))
        else:
            task = CapsuleTask(
                task_id=args.task_id or "task-1",
                capsule_id=args.capsule_id or "",
                difficulty=args.difficulty or "hard",
                prompt=args.prompt or "",
            )
        print(capsule_prompt(task))
        return 0
    if action == "capsule-manifest":
        items = _load_json(args.tasks)
        if isinstance(items, dict):
            items = items.get("tasks", [])
        tasks = [CapsuleTask.from_dict(item) for item in items]
        manifest = capsule_manifest(tasks)
        _emit(
            manifest,
            args.json,
            [
                (
                    f"tasks={manifest['count']} "
                    f"by_difficulty={manifest['by_difficulty']}"
                )
            ],
        )
        return 0
    # "graded" re-print helper is unnecessary; fall through.
    print(f"unknown replication-grade action: {action}")
    return 2


__all__ = [
    "_cmd_paper_contract",
    "_cmd_replication",
    "_cmd_replication_grade",
]
