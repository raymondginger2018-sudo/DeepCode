#!/usr/bin/env python3
"""CodeMender-inspired operator commands for DEEPCODE (CLI surface).

Subcommands (dual surface alongside the Python API):

    health [--workspace DIR] [--json]
        Layered health check with stable exit codes (0/10/20/30/40/50).
    support-bundle [--workspace DIR] [-o PATH] [--include-content] [--content-dir DIR]
        Redacted diagnostic bundle (gzipped tar).
    arch [--workspace DIR] [--json]
        Static architecture profile (languages/frameworks/routes/auth files).
    prune [FILES...] [--from FILE]
        Tier-0 zero-token pruning decision per file.
    impact CHANGED... [--workspace DIR] [--max-neighbors N] [--fail-on-truncation]
        1-hop caller/importer candidates; non-zero exit when truncated with flag.
    report --input FINDINGS.json --format md|html|csv|sarif|json [--output PATH]
        Injection-safe report export.
    verify-poc WORKSPACE --finding JSON_FILE [--timeout N] [--skip-exploit] [--json]
        Run .exploit/exploit.sh and derive VERIFIED/EXPLOIT_FAILED/DISMISSED.
    rank [--workspace DIR] [--max-slices N] [--json]
        Deterministic 5-signal ranking with coverage self-disclosure + symlink stop.
    sinks [--workspace DIR] [--max N] [--json]
        Deterministic entrypoint/sink checklist (balanced across categories).
    snapshot [--workspace DIR]
        Content-addressed snapshot id (commit / commit:hash / content:hash).
    validate-findings PATH [--repo DIR] [--json]
        Strict findings schema validation (trace order, visible content, line bounds).
    coverage-validate PATH [--json]
        Validate a coverage-ledger JSON document.
    threat-model PATH [--json]
        Parse a THREAT_MODEL.md and print the structured sections.
    threat-veto PATH --finding JSON_FILE [--json]
        Apply the Not wanted veto to one candidate.
    org-context PATH [--write] [--name NAME] [--veto FINDING] [--source-contradicts]
        [--incomplete-path] [--json]
        Parse ORG_CONTEXT.md (per-program org context), write a template, or
        apply the Out-of-scope veto to one candidate.
    bench --cases DIR --predictions FILE [--json]
        Evaluate an audit arm (detection / FP / F1) against bench cases.
    llm-docs [--workspace DIR] [--write] [--check] [--json]
        Generate or verify the .llm-docs navigation document.
    modules-validate PATH [--json]
        Validate a pipeline of composable module specs.
    guardrail [--json]
        Unified observe-only guardrail summary (tools/skills).
    release-verify ARCHIVE --sha256 HEX --installed-version V --manifest-version V
        [--installed-date D] [--manifest-date D] [--signature FILE --public-key PEM]
        [--allow-downgrade] [--extract DIR] [--json]
        Verify a release artifact (semver monotonicity, sha256, Ed25519 signature,
        bounded extraction refusing traversal/links/bombs).

Exit codes: 0 ok, 2 usage/input error, health codes 10/20/30/40/50, 50 for
impact truncation when --fail-on-truncation is set.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from codemender_r2_r6_cmds import (
    _cmd_backdoor_screen,
    _cmd_bench_protocol,
    _cmd_challenge_corpus,
    _cmd_citation_check,
    _cmd_code_model,
    _cmd_context_guidance,
    _cmd_dedupe,
    _cmd_depth,
    _cmd_directed_fuzz,
    _cmd_dspy_signatures,
    _cmd_harness_surface,
    _cmd_history_status,
    _cmd_invariant_mine,
    _cmd_java_crs,
    _cmd_libcrs_check,
    _cmd_memory_gate,
    _cmd_prompt_corpus,
    _cmd_safe_read,
    _cmd_sandbox_class,
    _cmd_structural_index,
)
from paper2code_cmds import (
    _cmd_paper_contract,
    _cmd_replication,
    _cmd_replication_grade,
)

from deepcode_security.audit_bench import evaluate_arm, load_cases
from deepcode_security.audit_ranking import (
    compute_snapshot_id,
    rank_targets,
    sink_inventory,
)
from deepcode_security.audit_scope import (
    build_arch_profile,
    impact_candidates,
    is_prunable,
)
from deepcode_security.coverage_ledger import validate_ledger
from deepcode_security.findings_schema import validate_findings
from core.harness.guardrail_summary import build_summary
from core.harness.health_layers import run_health
from core.llm_docs import check_llm_docs, write_llm_docs
from core.module_specs import load_specs, validate_pipeline
from core.org_context import (
    load_org_context,
    org_veto,
)
from core.org_context import write_template as write_org_template
from deepcode_security.report_safety import export_report
from core.support_bundle import write_bundle
from deepcode_security.threat_model import load_threat_model, not_wanted_veto
from core.update_verify import (
    extract_tar_safely,
    extract_zip_safely,
    verify_release,
)
from deepcode_security.verify_poc import evaluate_verification, validate_report_finding


def _cmd_health(args: argparse.Namespace) -> int:
    report = run_health(args.workspace)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        for layer in report.layers:
            mark = "OK " if layer.ok else "FAIL"
            print(f"[{mark}] L{layer.layer} {layer.name}: {layer.detail}")
        print(f"exit_code={report.exit_code}")
    return report.exit_code


def _cmd_support_bundle(args: argparse.Namespace) -> int:
    output = args.output or "deepcode-support-bundle.tar.gz"
    path = write_bundle(
        output,
        workspace=args.workspace,
        include_content=args.include_content,
        content_dir=args.content_dir,
        session_ids=args.session or None,
    )
    print(str(path))
    return 0


def _cmd_arch(args: argparse.Namespace) -> int:
    profile = build_arch_profile(args.workspace, persist=args.persist)
    if args.json:
        print(json.dumps(profile, ensure_ascii=False, indent=2))
    else:
        print(f"files={profile['scanned_files']} languages={profile['languages']}")
        print(f"frameworks={', '.join(profile['frameworks']) or '-'}")
        print(f"routes={len(profile['route_files'])} auth={len(profile['auth_files'])}")
    return 0


def _cmd_prune(args: argparse.Namespace) -> int:
    paths = list(args.files)
    if args.from_file:
        paths += [
            line.strip()
            for line in Path(args.from_file).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    if not paths:
        print("no files given", file=sys.stderr)
        return 2
    kept: list[str] = []
    for path in paths:
        decision = is_prunable(path)
        if decision.prunable:
            print(f"PRUNE {path}\t{decision.reason}")
        else:
            kept.append(path)
            print(f"KEEP  {path}")
    if args.json:
        print(json.dumps({"kept": kept, "total": len(paths)}, ensure_ascii=False))
    return 0


def _cmd_impact(args: argparse.Namespace) -> int:
    result = impact_candidates(
        args.workspace, args.changed, max_neighbors=args.max_neighbors
    )
    payload = {
        "changed": result.changed,
        "symbols": result.symbols,
        "neighbors": result.neighbors,
        "truncated": result.truncated,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"symbols={', '.join(result.symbols) or '-'}")
        for neighbor in result.neighbors:
            print(f"NEIGHBOR {neighbor}")
        if result.truncated:
            print(f"TRUNCATED (cap {args.max_neighbors})")
    if result.truncated and args.fail_on_truncation:
        return 50
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        findings = data.get("findings") or []
    else:
        findings = data
    content = export_report(findings, fmt=args.format, path=args.output)
    if not args.output:
        sys.stdout.write(content)
    else:
        print(str(Path(args.output)))
    return 0


def _cmd_verify_poc(args: argparse.Namespace) -> int:
    finding = json.loads(Path(args.finding).read_text(encoding="utf-8"))
    try:
        cleaned = validate_report_finding(finding)
    except Exception as exc:  # noqa: BLE001 - reported as usage error
        print(f"invalid finding: {exc}", file=sys.stderr)
        return 2
    verdict = evaluate_verification(
        args.workspace,
        cleaned,
        timeout=args.timeout,
        skip_exploit=args.skip_exploit,
    )
    if args.json:
        print(json.dumps(verdict, ensure_ascii=False, indent=2))
    else:
        print(f"status={verdict['status']} confidence={verdict['confidence']}")
        print(f"reason={verdict['reason']}")
    return 0 if verdict["status"] != "INVALID" else 2


def _cmd_rank(args: argparse.Namespace) -> int:
    result = rank_targets(args.workspace, max_slices=args.max_slices)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for item in result["slices"]:
            print(f"{item['score']:.4f}  {item['key']}  ({item['files']} files)")
        cov = result["coverage"]
        print(
            f"coverage match_rate={cov['match_rate']} weak={cov['weak']} "
            f"dead_signals={cov['dead_signals']}"
        )
        if cov["symlinks"]["stopped"]:
            print(cov["symlinks"]["message"], file=sys.stderr)
            return int(cov["symlinks"]["exit_code"])
    return 0


def _cmd_sinks(args: argparse.Namespace) -> int:
    sinks = sink_inventory(args.workspace, max_sinks=args.max)
    if args.json:
        print(json.dumps(sinks, ensure_ascii=False, indent=2))
    else:
        for item in sinks:
            print(f"{item['severity']} {item['category']:18s} {item['file']}:{item['line']}")
    return 0


def _cmd_snapshot(args: argparse.Namespace) -> int:
    print(compute_snapshot_id(args.workspace))
    return 0


def _cmd_validate_findings(args: argparse.Namespace) -> int:
    raw = Path(args.path).read_text(encoding="utf-8")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        print(f"invalid JSON: {exc}", file=sys.stderr)
        return 2
    report = validate_findings(payload, repo_root=args.repo)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for error in report["errors"][:50]:
            print(f"ERROR {error}")
        print(f"ok={report['ok']} count={report['count']} errors={len(report['errors'])}")
    return 0 if report["ok"] else 1


def _cmd_coverage_validate(args: argparse.Namespace) -> int:
    ledger = json.loads(Path(args.path).read_text(encoding="utf-8"))
    errors = validate_ledger(ledger)
    if args.json:
        print(json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False, indent=2))
    else:
        for error in errors[:50]:
            print(f"ERROR {error}")
        print(f"ok={not errors} errors={len(errors)}")
    return 0 if not errors else 1


def _cmd_threat_model(args: argparse.Namespace) -> int:
    model = load_threat_model(args.path)
    data = model.to_dict()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"name={data['name']}")
        for key in ("principals", "assets", "wanted", "not_wanted", "validation"):
            print(f"{key}={len(data[key])}")
    return 0


def _cmd_threat_veto(args: argparse.Namespace) -> int:
    model = load_threat_model(args.path)
    candidate = json.loads(Path(args.finding).read_text(encoding="utf-8"))
    result = not_wanted_veto(
        candidate,
        model,
        source_contradicts=args.source_contradicts,
        complete_source_path=not args.incomplete_path,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_org_context(args: argparse.Namespace) -> int:
    if args.write:
        path = write_org_template(args.path, args.name or "program")
        print(str(path))
        return 0
    ctx = load_org_context(args.path)
    if args.veto:
        candidate = json.loads(Path(args.veto).read_text(encoding="utf-8"))
        result = org_veto(
            candidate,
            ctx,
            source_contradicts=args.source_contradicts,
            complete_source_path=not args.incomplete_path,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    data = ctx.to_dict()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"name={data['name']}")
        for key in ("in_scope", "out_of_scope", "reporting", "preferences", "constraints"):
            print(f"{key}={len(data[key])}")
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    cases = load_cases(args.cases)
    raw = json.loads(Path(args.predictions).read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "predictions" in raw:
        raw = raw["predictions"]
    metrics = evaluate_arm(cases, raw if isinstance(raw, dict) else {})
    if args.json:
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
    else:
        print(
            f"detection={metrics['detection_rate']} fp={metrics['false_positive_rate']} "
            f"f1={metrics['f1']} ({metrics['total']} cases)"
        )
    return 0


def _cmd_llm_docs(args: argparse.Namespace) -> int:
    if args.write:
        path = write_llm_docs(args.workspace)
        print(str(path))
        return 0
    result = check_llm_docs(args.workspace)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"ok={result['ok']} exists={result['exists']} missing={len(result['missing'])}")
    return 0 if result["ok"] else 1


def _cmd_modules_validate(args: argparse.Namespace) -> int:
    specs = load_specs(args.path)
    errors = validate_pipeline(specs)
    payload = {"ok": not errors, "errors": errors, "modules": [spec.to_dict() for spec in specs]}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for error in errors:
            print(f"ERROR {error}")
        print(f"ok={not errors} modules={len(specs)}")
    return 0 if not errors else 1


def _cmd_guardrail(args: argparse.Namespace) -> int:
    descriptions = []
    if args.descriptions:
        raw = json.loads(Path(args.descriptions).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            descriptions = list(raw.items())
        else:
            descriptions = [(str(item.get("name", "")), str(item.get("description", ""))) for item in raw]
    summary = build_summary(tool_descriptions=descriptions)
    print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _cmd_release_verify(args: argparse.Namespace) -> int:
    archive = Path(args.archive)
    try:
        data = archive.read_bytes()
    except OSError as exc:
        print(f"cannot read archive: {exc}", file=sys.stderr)
        return 2
    signature = None
    public_key = None
    if args.signature:
        signature = Path(args.signature).read_bytes()
    if args.public_key:
        public_key = Path(args.public_key).read_bytes()
    result = verify_release(
        archive_bytes=data,
        expected_sha256=args.sha256,
        signature=signature,
        public_key_pem=public_key,
        installed_version=args.installed_version,
        installed_date=args.installed_date,
        manifest_version=args.manifest_version,
        manifest_date=args.manifest_date,
        allow_downgrade=args.allow_downgrade,
    )
    if result["ok"] and args.extract:
        dest = Path(args.extract)
        try:
            if archive.suffix.lower() == ".zip":
                extracted = extract_zip_safely(data, dest)
            else:
                extracted = extract_tar_safely(data, dest)
            result["extracted"] = extracted
            result["extract_dir"] = str(dest)
        except Exception as exc:  # noqa: BLE001 - ReleaseVerificationError / tar / zip errors
            result["ok"] = False
            result["extract_error"] = f"{type(exc).__name__}: {exc}"
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "OK" if result["ok"] else f"FAIL ({', '.join(result.get('failed', [])) or result.get('extract_error', '')})"
        print(f"{status} checks={result['checks']}")
        if "extracted" in result:
            print(f"extracted {len(result['extracted'])} files to {result['extract_dir']}")
    return 0 if result["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    health = sub.add_parser("health", help="layered health check")
    health.add_argument("--workspace", default=".")
    health.add_argument("--json", action="store_true")
    health.set_defaults(func=_cmd_health)

    bundle = sub.add_parser("support-bundle", help="redacted diagnostic bundle")
    bundle.add_argument("--workspace", default=".")
    bundle.add_argument("-o", "--output", default="")
    bundle.add_argument("--include-content", action="store_true")
    bundle.add_argument("--content-dir", default=None)
    bundle.add_argument("--session", action="append", default=[])
    bundle.set_defaults(func=_cmd_support_bundle)

    arch = sub.add_parser("arch", help="static architecture profile")
    arch.add_argument("--workspace", default=".")
    arch.add_argument("--json", action="store_true")
    arch.add_argument("--no-persist", dest="persist", action="store_false")
    arch.set_defaults(func=_cmd_arch, persist=True)

    prune = sub.add_parser("prune", help="Tier-0 pruner decision")
    prune.add_argument("files", nargs="*")
    prune.add_argument("--from", dest="from_file", default=None)
    prune.add_argument("--json", action="store_true")
    prune.set_defaults(func=_cmd_prune)

    impact = sub.add_parser("impact", help="1-hop impact candidates")
    impact.add_argument("changed", nargs="+")
    impact.add_argument("--workspace", default=".")
    impact.add_argument("--max-neighbors", type=int, default=10)
    impact.add_argument("--fail-on-truncation", action="store_true")
    impact.add_argument("--json", action="store_true")
    impact.set_defaults(func=_cmd_impact)

    report = sub.add_parser("report", help="injection-safe report export")
    report.add_argument("--input", required=True)
    report.add_argument(
        "--format", default="md", choices=["md", "markdown", "html", "csv", "sarif", "json"]
    )
    report.add_argument("--output", default=None)
    report.set_defaults(func=_cmd_report)

    verify = sub.add_parser("verify-poc", help="run .exploit/exploit.sh verdict")
    verify.add_argument("workspace")
    verify.add_argument("--finding", required=True)
    verify.add_argument("--timeout", type=int, default=120)
    verify.add_argument("--skip-exploit", action="store_true")
    verify.add_argument("--json", action="store_true")
    verify.set_defaults(func=_cmd_verify_poc)

    rank = sub.add_parser("rank", help="deterministic 5-signal target ranking")
    rank.add_argument("--workspace", default=".")
    rank.add_argument("--max-slices", type=int, default=20)
    rank.add_argument("--json", action="store_true")
    rank.set_defaults(func=_cmd_rank)

    sinks = sub.add_parser("sinks", help="deterministic entrypoint/sink checklist")
    sinks.add_argument("--workspace", default=".")
    sinks.add_argument("--max", type=int, default=200)
    sinks.add_argument("--json", action="store_true")
    sinks.set_defaults(func=_cmd_sinks)

    snapshot = sub.add_parser("snapshot", help="content-addressed snapshot id")
    snapshot.add_argument("--workspace", default=".")
    snapshot.set_defaults(func=_cmd_snapshot)

    vf = sub.add_parser("validate-findings", help="strict findings schema validation")
    vf.add_argument("path")
    vf.add_argument("--repo", default=None)
    vf.add_argument("--json", action="store_true")
    vf.set_defaults(func=_cmd_validate_findings)

    cv = sub.add_parser("coverage-validate", help="validate coverage ledger JSON")
    cv.add_argument("path")
    cv.add_argument("--json", action="store_true")
    cv.set_defaults(func=_cmd_coverage_validate)

    tm = sub.add_parser("threat-model", help="parse a THREAT_MODEL.md")
    tm.add_argument("path")
    tm.add_argument("--json", action="store_true")
    tm.set_defaults(func=_cmd_threat_model)

    tv = sub.add_parser("threat-veto", help="apply Not wanted veto")
    tv.add_argument("path")
    tv.add_argument("--finding", required=True)
    tv.add_argument("--source-contradicts", action="store_true")
    tv.add_argument("--incomplete-path", action="store_true")
    tv.set_defaults(func=_cmd_threat_veto)

    oc = sub.add_parser("org-context", help="parse/write ORG_CONTEXT.md or apply veto")
    oc.add_argument("path")
    oc.add_argument("--write", action="store_true")
    oc.add_argument("--name", default="")
    oc.add_argument("--veto", default="", metavar="FINDING")
    oc.add_argument("--source-contradicts", action="store_true")
    oc.add_argument("--incomplete-path", action="store_true")
    oc.add_argument("--json", action="store_true")
    oc.set_defaults(func=_cmd_org_context)

    bench = sub.add_parser("bench", help="evaluate an audit arm")
    bench.add_argument("--cases", required=True)
    bench.add_argument("--predictions", required=True)
    bench.add_argument("--json", action="store_true")
    bench.set_defaults(func=_cmd_bench)

    ld = sub.add_parser("llm-docs", help="generate or check .llm-docs navigation")
    ld.add_argument("--workspace", default=".")
    ld.add_argument("--write", action="store_true")
    ld.add_argument("--check", action="store_true")
    ld.add_argument("--json", action="store_true")
    ld.set_defaults(func=_cmd_llm_docs)

    mv = sub.add_parser("modules-validate", help="validate module specs pipeline")
    mv.add_argument("path")
    mv.add_argument("--json", action="store_true")
    mv.set_defaults(func=_cmd_modules_validate)

    gr = sub.add_parser("guardrail", help="observe-only guardrail summary")
    gr.add_argument("--descriptions", default=None)
    gr.add_argument("--json", action="store_true")
    gr.set_defaults(func=_cmd_guardrail)

    rv = sub.add_parser("release-verify", help="verify a release artifact")
    rv.add_argument("archive")
    rv.add_argument("--sha256", required=True)
    rv.add_argument("--installed-version", required=True)
    rv.add_argument("--installed-date", default="")
    rv.add_argument("--manifest-version", required=True)
    rv.add_argument("--manifest-date", default="")
    rv.add_argument("--signature", default="")
    rv.add_argument("--public-key", default="")
    rv.add_argument("--allow-downgrade", action="store_true")
    rv.add_argument("--extract", default="")
    rv.add_argument("--json", action="store_true")
    rv.set_defaults(func=_cmd_release_verify)

    depth = sub.add_parser("depth", help="render a 1-100 depth effort profile")
    depth.add_argument("--depth", type=int, default=None)
    depth.add_argument("--json", action="store_true")
    depth.set_defaults(func=_cmd_depth)

    cc = sub.add_parser("citation-check", help="verify path:line:symbol citations")
    cc.add_argument("locators", nargs="+")
    cc.add_argument("--repo", default=".")
    cc.add_argument("--json", action="store_true")
    cc.set_defaults(func=_cmd_citation_check)

    hs = sub.add_parser("history-status", help="VCS history availability status")
    hs.add_argument("repo", nargs="?", default=".")
    hs.add_argument("--json", action="store_true")
    hs.set_defaults(func=_cmd_history_status)

    sr = sub.add_parser("safe-read", help="bounded symlink-safe file read")
    sr.add_argument("root")
    sr.add_argument("rel")
    sr.add_argument("--start", type=int, default=1)
    sr.add_argument("--end", type=int, default=None)
    sr.add_argument("--json", action="store_true")
    sr.set_defaults(func=_cmd_safe_read)

    dd = sub.add_parser("dedupe", help="deterministic dedupe chain over JSON items")
    dd.add_argument("path")
    dd.add_argument("--json", action="store_true")
    dd.set_defaults(func=_cmd_dedupe)

    sc = sub.add_parser("sandbox-class", help="classify sandbox output evidence")
    sc.add_argument("--file", default=None)
    sc.add_argument("--nonce", default="")
    sc.add_argument("--returncode", type=int, default=None)
    sc.add_argument("--json", action="store_true")
    sc.set_defaults(func=_cmd_sandbox_class)

    bs = sub.add_parser("backdoor-screen", help="entropy-outlier backdoor pre-screen")
    bs.add_argument("directory")
    bs.add_argument("--json", action="store_true")
    bs.set_defaults(func=_cmd_backdoor_screen)

    mg = sub.add_parser("memory-gate", help="parse experience blocks with admission gate")
    mg.add_argument("--file", default=None)
    mg.add_argument("--json", action="store_true")
    mg.set_defaults(func=_cmd_memory_gate)

    hs = sub.add_parser("harness-surface", help="editable harness tree / selection / Tier-1 bench")
    hs.add_argument("action", choices=["cost", "tree", "validate", "adopt", "rank", "select", "diff"])
    hs.add_argument("--base", default="")
    hs.add_argument("--proposed", default="")
    hs.add_argument("--slices", default="")
    hs.add_argument("--ground-truth", dest="ground_truth", default="")
    hs.add_argument("--candidates", default="")
    hs.add_argument("--k", type=int, default=1)
    hs.add_argument("--yes", action="store_true")
    hs.set_defaults(func=_cmd_harness_surface)

    cc = sub.add_parser("challenge-corpus", help="challenge manifests / graph invariants / suite gate")
    cc.add_argument("action", choices=["manifest", "graph", "preflight", "repro", "task", "registry", "suite"])
    cc.add_argument("path")
    cc.set_defaults(func=_cmd_challenge_corpus)

    ds = sub.add_parser("dspy-signatures", help="decomposition signatures / rubric / validate")
    ds.add_argument("action", choices=["list", "rubric", "validate"])
    ds.add_argument("path", nargs="?", default="")
    ds.set_defaults(func=_cmd_dspy_signatures)

    im = sub.add_parser("invariant-mine", help="mine numeric invariants from benign vs crash traces")
    im.add_argument("--benign", action="append", required=True)
    im.add_argument("--crash", action="append", required=True)
    im.add_argument("--meta", default="")
    im.set_defaults(func=_cmd_invariant_mine)

    cm = sub.add_parser("code-model", help="yaml-fence report parser / function filter / scoring helpers")
    cm.add_argument("action", choices=["parse-report", "functions", "standardize", "quantile", "sample"])
    cm.add_argument("path", nargs="?", default="")
    cm.add_argument("--name", default="")
    cm.add_argument("--min-lines", type=int, default=0)
    cm.add_argument("--samples", type=int, default=100)
    cm.add_argument("--seed", type=int, default=None)
    cm.add_argument("--q", type=float, default=0.8)
    cm.add_argument("--values", nargs="*", type=float, default=[])
    cm.set_defaults(func=_cmd_code_model)

    lc = sub.add_parser("libcrs-check", help="libCRS env/resource/supported-target/SARIF contract checks")
    lc.add_argument("action", choices=["resource", "env", "supported", "sarif", "dir"])
    lc.add_argument("path", nargs="?", default="")
    lc.add_argument("--cpuset", default="")
    lc.add_argument("--memory", default="")
    lc.add_argument("--llm-budget", type=int, default=0)
    lc.add_argument("--type", dest="type", default="pov")
    lc.set_defaults(func=_cmd_libcrs_check)

    bp = sub.add_parser("bench-protocol", help="audit-bench protocol: arms, manifest, metrics, sign test")
    bp.add_argument(
        "action",
        choices=[
            "arm-hash",
            "validate-case",
            "inject-case",
            "summarise",
            "sign-test",
            "mechanical",
            "split",
            "model-tag",
        ],
    )
    bp.add_argument("path", nargs="?", default="")
    bp.add_argument("--name", default="")
    bp.add_argument("--spec", default="")
    bp.add_argument("--kind", default="comment")
    bp.add_argument("--group", default="")
    bp.add_argument("--a", type=int, default=0)
    bp.add_argument("--b", type=int, default=0)
    bp.set_defaults(func=_cmd_bench_protocol)

    cg = sub.add_parser("context-guidance", help="FBv3 identity / mutator / budget / quality suite")
    cg.add_argument(
        "action",
        choices=["identity", "mutator-check", "budget", "qualify", "recall", "upstream", "seed-choice"],
    )
    cg.add_argument("path", nargs="?", default="")
    cg.set_defaults(func=_cmd_context_guidance)

    pc = sub.add_parser("prompt-corpus", help="oss-fuzz-gen style prompt templates + validators")
    pc.add_argument("action", choices=["list", "render", "validate", "tool-turn", "language"])
    pc.add_argument("name", nargs="?", default="")
    pc.add_argument("path", nargs="?", default="")
    pc.add_argument("--values", default="")
    pc.add_argument("--language", default="")
    pc.add_argument("--tool", default="bash")
    pc.set_defaults(func=_cmd_prompt_corpus)

    jc = sub.add_parser("java-crs", help="Atlantis crs-java helpers: BB lines, literal bytes, stuck prompt")
    jc.add_argument("action", choices=["bb-lines", "literal-bytes", "stuck-prompt", "blob-script", "callstack-similar"])
    jc.add_argument("path", nargs="?", default="")
    jc.set_defaults(func=_cmd_java_crs)

    df = sub.add_parser("directed-fuzz", help="BugBuster helpers: diff→functions, fuzzer stats, JVM sig")
    df.add_argument("action", choices=["diff-funcs", "stats", "slice-line", "jvm-sig", "priority"])
    df.add_argument("path", nargs="?", default="")
    df.add_argument("--source", action="append", default=[])
    df.add_argument("--sanitizer", default="address")
    df.set_defaults(func=_cmd_directed_fuzz)

    si = sub.add_parser("structural-index", help="Mantis-style structural index (hint-only, ast + regex fallback)")
    si.add_argument("action", choices=["build", "status", "find", "callers", "callees", "boundary", "coverage"])
    si.add_argument("--root", default=".")
    si.add_argument("--state-dir", default="")
    si.add_argument("--name", default="")
    si.add_argument("--kind", default="")
    si.add_argument("--file", default="")
    si.add_argument("--line", type=int, default=0)
    si.add_argument("--limit", type=int, default=50)
    si.add_argument("--json", action="store_true")
    si.set_defaults(func=_cmd_structural_index)

    pc = sub.add_parser(
        "paper-contract",
        help="ReproAgent-style persistent implementation contract (dual channels, gaps, fingerprint)",
    )
    pc.add_argument(
        "action",
        choices=["build", "status", "render", "gaps", "validate", "fingerprint"],
    )
    pc.add_argument("--paper-file", default="")
    pc.add_argument("--paper-text", default="")
    pc.add_argument("--paper-id", default="")
    pc.add_argument("--repo", default="")
    pc.add_argument("--contract", default="")
    pc.add_argument("--out", default="")
    pc.add_argument("--channel", choices=["requirements", "evidence", "both"], default="both")
    pc.add_argument("--max-chars", type=int, default=0)
    pc.add_argument("--max-requirements", type=int, default=30)
    pc.add_argument("--json", action="store_true")
    pc.set_defaults(func=_cmd_paper_contract)

    rp = sub.add_parser(
        "replication",
        help="Veritas-style replication harness (claims, plan, run checks, score)",
    )
    rp.add_argument(
        "action",
        choices=[
            "validate-plan",
            "render-plan",
            "check-run",
            "verify",
            "score",
            "reproduce-script",
            "agent-argv",
        ],
    )
    rp.add_argument("--plan", default="")
    rp.add_argument("--claims", default="")
    rp.add_argument("--run-log", default="")
    rp.add_argument("--cwd", default="")
    rp.add_argument("--replicated", default="")
    rp.add_argument("--judgments", default="")
    rp.add_argument("--rel-tol", type=float, default=0.05)
    rp.add_argument("--sigma", type=float, default=2.0)
    rp.add_argument("--verdicts", default="")
    rp.add_argument("--out", default="")
    rp.add_argument("--entry", default="python run.py")
    rp.add_argument("--output", action="append", default=[])
    rp.add_argument("--agent", default="claude")
    rp.add_argument("--prompt", default="")
    rp.add_argument("--extra", action="append", default=[])
    rp.add_argument("--json", action="store_true")
    rp.set_defaults(func=_cmd_replication)

    rg = sub.add_parser(
        "replication-grade",
        help="PaperBench-style rubric grader + CORE-Bench capsule helpers",
    )
    rg.add_argument(
        "action",
        choices=["validate", "score", "prompts", "parse", "ars", "capsule-prompt", "capsule-manifest"],
    )
    rg.add_argument("--rubric", default="")
    rg.add_argument("--scores", default="")
    rg.add_argument("--code-only", action="store_true")
    rg.add_argument("--resources-provided", action="store_true")
    rg.add_argument("--criterion", default="")
    rg.add_argument("--text", default="")
    rg.add_argument("--file", default="")
    rg.add_argument("--results", default="")
    rg.add_argument("--task", default="")
    rg.add_argument("--tasks", default="")
    rg.add_argument("--task-id", default="")
    rg.add_argument("--capsule-id", default="")
    rg.add_argument("--difficulty", default="hard")
    rg.add_argument("--prompt", default="")
    rg.add_argument("--json", action="store_true")
    rg.set_defaults(func=_cmd_replication_grade)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
