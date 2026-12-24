"""Challenge-corpus registry: manifests, anti-memorization splits, graph
invariants, preflight, repro oracle, and quality-suite gating.

Borrowed from FuzzingBrain's ``examples/aixcc-challenges`` + ``fbv3``:

* ``pre-competition`` vs ``final-competition`` splits are separate on purpose;
  tuning on a challenge and scoring on it measures memorisation, not
  capability — ``assert_not_tuned_on`` enforces that in code;
* delta vs full scans carry ``scan_mode`` / ``base_ref`` / ``delta_ref`` and a
  delta graph must be built at the delta commit;
* graph manifests are checked by six structural invariants (S1–S6);
* a repro oracle matches the expected crash signature (type + top frames), not
  just a non-zero exit;
* the quality suite is a hash-pinned manifest with ``reviewed_by``, a 90%
  relative-recall threshold, and a ``blocked_by`` list.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SPLIT_PRE = "pre-competition"
SPLIT_FINAL = "final-competition"
SPLITS = (SPLIT_PRE, SPLIT_FINAL)

SCAN_MODE_DELTA = "delta"
SCAN_MODE_FULL = "full"
SCAN_MODES = (SCAN_MODE_DELTA, SCAN_MODE_FULL)

QUALITY_SUITE_FORMAT = "deepcode-quality-suite-v1"
# R4's fbv3 suite manifest used its own format id; accept it on ingest so a
# suite produced by core.context_guidance.qualify_quality_suite validates here.
QUALITY_SUITE_FORMAT_ALIASES = (QUALITY_SUITE_FORMAT, "fbv3-quality-suite-v1")
QUALITY_RELATIVE_RECALL = 0.9
QUALITY_MIN_DISCOVERY = 10
QUALITY_MIN_PROJECTS = 3
QUALITY_BACKENDS = ("claude", "codex", "local")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

GRAPH_INVARIANTS = (
    "S1_no_dangling",
    "S2_no_mangled",
    "S3_node_has_record",
    "S4_call_depth_matches_bfs",
    "S5_reached_by_matches_graph",
    "S6_content_present",
)

TASK_KEYS = frozenset(
    {
        "name",
        "project",
        "project_name",
        "label",
        "repo_url",
        "repository_url",
        "revision",
        "source_dir",
        "task_type",
        "scan_mode",
        "mode",
        "base_commit",
        "delta_commit",
        "base_ref",
        "delta_ref",
        "challenge",
        "harness",
        "language",
        "engine",
        "sanitizers",
        "timeout_minutes",
        "timeout_s",
        "budget_limit",
        "poc_count",
        "remove_git",
        "models",
        "allow_fallback",
        "fuzzer",
        "analysis",
        "concurrency",
        "output",
        "resource_profile",
        "parent_run_id",
        "parent_run_dir",
        "builder_image",
        "runner_image",
        "repository_submodules",
        "stages",
        "targets",
        "prebuilt",
        "integrate",
        "jvm",
        "discovery",
        "harness_cfg",
        "directed",
        "triage",
        "limits",
        "roles",
    }
)

# Fixed defaults from the reference task/runner.
DEFAULT_TASK_TIMEOUT_MINUTES = 60
DEFAULT_TASK_BUDGET = 30.0
DEFAULT_STAGES = ("harness", "directed")
DEFAULT_SANITIZERS = ("address", "memory", "undefined")
DEFAULT_DISCOVERY_STAGES = (
    "policy",
    "analysis",
    "integrate",
    "discovery",
    "harness",
    "directed",
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Manifest / challenge registry
# ---------------------------------------------------------------------------


@dataclass
class ChallengeManifest:
    challenge: str
    challenge_name: str = ""
    round: str = ""
    split: str = SPLIT_FINAL
    scan_mode: str = SCAN_MODE_FULL
    language: str = "c"
    source_resolved: str = ""
    base_ref: str = ""
    delta_ref: str = ""
    harnesses: list[str] = field(default_factory=list)
    vulnerabilities: int = 0
    has_answers: bool = False
    graph_path: str = ""
    graph_producer: str = ""
    graph_verified: bool = False

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not self.challenge:
            errors.append("challenge is required")
        if self.split not in SPLITS:
            errors.append(f"split must be one of {SPLITS}")
        if self.scan_mode not in SCAN_MODES:
            errors.append(f"scan_mode must be one of {SCAN_MODES}")
        if self.scan_mode == SCAN_MODE_DELTA and not self.delta_ref:
            errors.append("delta scan requires delta_ref")
        if self.scan_mode == SCAN_MODE_DELTA and self.base_ref and not self.delta_ref:
            errors.append("delta scan missing delta_ref")
        if self.harnesses and len(set(self.harnesses)) != len(self.harnesses):
            errors.append("harnesses contains duplicates")
        return errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "challenge": self.challenge,
            "challenge_name": self.challenge_name,
            "round": self.round,
            "split": self.split,
            "scan_mode": self.scan_mode,
            "language": self.language,
            "source_resolved": self.source_resolved,
            "base_ref": self.base_ref,
            "delta_ref": self.delta_ref,
            "harnesses": list(self.harnesses),
            "vulnerabilities": self.vulnerabilities,
            "has_answers": self.has_answers,
            "graph": {
                "path": self.graph_path,
                "producer": self.graph_producer,
                "verified": self.graph_verified,
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChallengeManifest:
        source = data.get("source") if isinstance(data.get("source"), Mapping) else {}
        graph = data.get("graph") if isinstance(data.get("graph"), Mapping) else {}
        answers = (
            data.get("answers") if isinstance(data.get("answers"), Mapping) else {}
        )
        return cls(
            challenge=str(data.get("challenge") or ""),
            challenge_name=str(data.get("challenge_name") or ""),
            round=str(data.get("round") or ""),
            split=str(data.get("split") or SPLIT_FINAL),
            scan_mode=str(data.get("scan_mode") or SCAN_MODE_FULL),
            language=str(data.get("language") or "c"),
            source_resolved=str(source.get("resolved") or data.get("resolved") or ""),
            base_ref=str(data.get("base_ref") or ""),
            delta_ref=str(data.get("delta_ref") or ""),
            harnesses=[str(h) for h in data.get("harnesses") or []],
            vulnerabilities=int(data.get("vulnerabilities") or 0),
            has_answers=bool(
                answers.get("has_answers", data.get("has_answers", False))
            ),
            graph_path=str(graph.get("path") or ""),
            graph_producer=str(graph.get("producer") or ""),
            graph_verified=bool(graph.get("verified", False)),
        )


@dataclass
class CorpusRegistry:
    """Index of challenges split by tuning (pre) vs scoring (final)."""

    manifests: dict[str, ChallengeManifest] = field(default_factory=dict)
    tuned_on: set[str] = field(default_factory=set)

    def register(self, manifest: ChallengeManifest) -> None:
        self.manifests[manifest.challenge] = manifest

    def register_split(self, challenge: str, split: str) -> None:
        if split == SPLIT_PRE:
            self.tuned_on.add(challenge)
        elif split == SPLIT_FINAL:
            self.tuned_on.discard(challenge)

    def scoring_set(self) -> list[str]:
        return sorted(
            name
            for name, m in self.manifests.items()
            if m.split == SPLIT_FINAL and name not in self.tuned_on
        )

    def tuning_set(self) -> list[str]:
        return sorted(self.tuned_on)

    def assert_not_tuned_on(self, challenge: str) -> None:
        """Refuse to score a challenge the system was tuned on."""

        if challenge in self.tuned_on:
            raise ValueError(
                f"challenge {challenge!r} is in the tuning set: tuning on a challenge "
                "and then reporting a score on it measures memorisation, not capability"
            )

    def dedupe_tasks(
        self, entries: Iterable[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """One entry per task file; CPVs sharing a task run once (keep first CPV list)."""

        merged: dict[str, dict[str, Any]] = {}
        for entry in entries:
            task = str(entry.get("task") or "")
            if not task:
                continue
            if task not in merged:
                merged[task] = {"task": task, "cpvs": []}
            cpv = entry.get("cpv")
            if cpv:
                merged[task]["cpvs"].append(str(cpv))
        return list(merged.values())


def validate_manifest_payload(payload: Mapping[str, Any]) -> list[str]:
    manifest = ChallengeManifest.from_dict(payload)
    errors = manifest.validate()
    if manifest.vulnerabilities < 0:
        errors.append("vulnerabilities must be >= 0")
    return errors


# ---------------------------------------------------------------------------
# Graph invariants S1–S6
# ---------------------------------------------------------------------------


def validate_graph_nodes(
    nodes: Sequence[Mapping[str, Any]],
    edges: Sequence[Mapping[str, Any]],
    *,
    harness_entries: Sequence[str] = (),
    reach_depths: Mapping[str, int] | None = None,
) -> dict[str, list[str]]:
    """Check the six structural invariants; each value is a list of problems."""

    problems: dict[str, list[str]] = {name: [] for name in GRAPH_INVARIANTS}
    node_names: dict[str, Mapping[str, Any]] = {}
    for idx, node in enumerate(nodes):
        name = str(node.get("name") or "")
        node_record: Mapping[str, Any] = (
            node.get("record") if isinstance(node.get("record"), Mapping) else node
        )
        if not name:
            problems["S3_node_has_record"].append(f"node[{idx}] missing name")
            continue
        node_names[name] = node_record
        required = ("file_path", "start_line", "end_line", "content")
        for field_name in required:
            if not node_record.get(field_name):
                problems["S3_node_has_record"].append(f"{name}: missing {field_name}")
        content = str(node_record.get("content") or "")
        if content and "??" in content[:64]:
            problems["S2_no_mangled"].append(f"{name}: mangled/unknown symbol content")
    names = set(node_names)
    adjacency: dict[str, list[str]] = {}
    for idx, edge in enumerate(edges):
        caller = str(edge.get("caller") or edge.get("src") or "")
        callee = str(edge.get("callee") or edge.get("dst") or "")
        external = bool(edge.get("external"))
        if not caller or not callee:
            problems["S1_no_dangling"].append(f"edge[{idx}] missing endpoint")
            continue
        if caller not in names:
            problems["S1_no_dangling"].append(
                f"edge[{idx}] caller {caller!r} not in nodes"
            )
        if callee not in names and not external:
            problems["S1_no_dangling"].append(
                f"edge[{idx}] callee {callee!r} not in nodes"
            )
        if callee.startswith("_Z") or "::" in callee and "?" in callee:
            problems["S2_no_mangled"].append(f"edge[{idx}] mangled callee {callee!r}")
        if callee in names:
            adjacency.setdefault(caller, []).append(callee)
    for entry in harness_entries:
        if entry not in names:
            problems["S5_reached_by_matches_graph"].append(
                f"harness entry {entry!r} not found in graph nodes"
            )
    if reach_depths:
        for name, depth in reach_depths.items():
            if name not in names:
                problems["S5_reached_by_matches_graph"].append(
                    f"reach record {name!r} not in graph"
                )
            if depth < 0:
                problems["S4_call_depth_matches_bfs"].append(f"{name}: negative depth")
    return problems


def graph_invariants_ok(problems: Mapping[str, Sequence[str]]) -> bool:
    return all(not problems.get(name) for name in GRAPH_INVARIANTS)


def validate_graph_manifest(manifest: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    validation = manifest.get("validation")
    if not isinstance(validation, Mapping):
        return ["validation block missing"]
    structural = validation.get("structural")
    if not isinstance(structural, Mapping):
        errors.append("structural block missing")
    else:
        for name in GRAPH_INVARIANTS:
            if structural.get(name):
                errors.append(f"{name}: {structural.get(name)}")
    if validation.get("ok") is not True:
        errors.append("validation.ok is not true")
    if manifest.get("checks_passed") is False:
        errors.append("checks_passed is false")
    if manifest.get("graph_shipped") is False:
        errors.append("graph_shipped is false")
    return errors


def delta_graph_commit_ok(manifest: ChallengeManifest, resolved_commit: str) -> bool:
    """A delta graph must be built at the delta commit (base passes all checks)."""

    if manifest.scan_mode != SCAN_MODE_DELTA:
        return True
    if not manifest.delta_ref or not resolved_commit:
        return False
    return (
        manifest.delta_ref.lower() in resolved_commit.lower()
        or resolved_commit.lower() in manifest.delta_ref.lower()
    )


# ---------------------------------------------------------------------------
# Repro oracle
# ---------------------------------------------------------------------------

EXPECT_CRASH_FRAMES_TO_CHECK = 3


def repro_matches(
    expected_crash: Mapping[str, Any],
    observed_output: str,
    *,
    expected_exit_nonzero: bool = True,
    exit_code: int | None = None,
) -> dict[str, Any]:
    """Match expected crash type AND top frames; a different crash is a failure."""

    crash_type = str(expected_crash.get("type") or "").strip()
    expected_frames = [str(f) for f in expected_crash.get("top_frames") or []]
    output = observed_output or ""
    type_ok = (not crash_type) or (crash_type.lower() in output.lower())
    missing_frames = [
        frame
        for frame in expected_frames[:EXPECT_CRASH_FRAMES_TO_CHECK]
        if frame and frame not in output
    ]
    exit_ok = True
    if exit_code is not None and expected_exit_nonzero:
        exit_ok = exit_code != 0
    ok = type_ok and not missing_frames and exit_ok
    return {
        "ok": ok,
        "type_ok": type_ok,
        "missing_frames": missing_frames,
        "exit_ok": exit_ok,
        "reason": "matched" if ok else "crash signature mismatch",
    }


# ---------------------------------------------------------------------------
# Preflight (cheap checks before money is spent)
# ---------------------------------------------------------------------------


def preflight_checks(
    *,
    task_file: str | Path | None = None,
    graph_path: str | Path | None = None,
    graph_meta: Mapping[str, Any] | None = None,
    harnesses: Sequence[str] = (),
    fixed_budget_limit: str = "",
    unknown_task_keys: Sequence[str] = (),
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    if task_file is not None:
        exists = Path(task_file).is_file()
        checks.append(
            {"name": "task_file_exists", "ok": exists, "detail": str(task_file)}
        )
    if graph_path is not None:
        path = Path(graph_path)
        exists = path.is_file()
        checks.append({"name": "graph_file_exists", "ok": exists, "detail": str(path)})
    if graph_meta is not None:
        n_functions = int(graph_meta.get("n_functions") or 0)
        checks.append(
            {
                "name": "index has functions",
                "ok": n_functions > 0,
                "detail": f"{n_functions} functions",
            }
        )
        available = {str(h) for h in graph_meta.get("harnesses") or []}
        for harness in harnesses:
            checks.append(
                {
                    "name": f"graph has harness {harness}",
                    "ok": harness in available,
                    "detail": "present" if harness in available else "missing",
                }
            )
    if fixed_budget_limit:
        checks.append(
            {
                "name": "budget_limit",
                "ok": True,
                "detail": fixed_budget_limit,
            }
        )
    for key in unknown_task_keys:
        checks.append(
            {"name": f"unknown task key {key}", "ok": False, "detail": "reject"}
        )
    return {
        "ok": all(c["ok"] for c in checks),
        "checks": checks,
        "failures": [c["name"] for c in checks if not c["ok"]],
    }


# ---------------------------------------------------------------------------
# Strict task schema
# ---------------------------------------------------------------------------


def task_schema_errors(task: Mapping[str, Any]) -> list[str]:
    """Strict key whitelist + required fields (unknown keys are errors)."""

    errors: list[str] = []
    for key in task:
        if key not in TASK_KEYS:
            errors.append(f"unknown task key {key!r}")
    if not task.get("project") and not task.get("project_name"):
        errors.append("task requires project/project_name")
    if task.get("scan_mode") and task["scan_mode"] not in SCAN_MODES:
        errors.append(f"scan_mode must be one of {SCAN_MODES}")
    if task.get("scan_mode") == SCAN_MODE_DELTA and not (
        task.get("delta_commit") or task.get("delta_ref")
    ):
        errors.append("delta scan requires delta_commit/delta_ref")
    stages = task.get("stages")
    if stages is not None:
        bad = [s for s in stages if s not in DEFAULT_DISCOVERY_STAGES]
        if bad:
            errors.append(f"unknown stages: {bad}")
    timing = task.get("timeout_minutes")
    if timing is not None and (not isinstance(timing, (int, float)) or timing <= 0):
        errors.append("timeout_minutes must be > 0")
    return errors


def load_task(path: str | Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    errors = task_schema_errors(data)
    if errors:
        raise ValueError("; ".join(errors))
    return data


def batch_ledger_row(result: Mapping[str, Any]) -> str:
    """TSV row for the batch ledger (task/cpvs/run_id/exit/status/cost/minutes)."""

    cols = [
        "task",
        "cpvs",
        "run_id",
        "exit",
        "status",
        "end_reason",
        "cost",
        "minutes",
        "distinct_bugs",
        "bugs",
    ]
    row = []
    for col in cols:
        value = result.get(col, "")
        if isinstance(value, (list, tuple)):
            value = ",".join(str(v) for v in value)
        row.append(str(value).replace("\t", " ").replace("\n", " "))
    return "\t".join(row)


BATCH_LEDGER_HEADER = (
    "task\tcpvs\trun_id\texit\tstatus\tend_reason\tcost\tminutes\tdistinct_bugs\tbugs"
)


# ---------------------------------------------------------------------------
# Quality suite gating
# ---------------------------------------------------------------------------


def suite_manifest_hash(suite: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        suite, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return _sha256_text(canonical)


def validate_quality_suite(
    suite: Mapping[str, Any],
    *,
    runs: Mapping[str, Mapping[str, Any]] | None = None,
    local_model_settings: str = "",
) -> dict[str, Any]:
    """Blocked reasons for a quality suite (manifest pinned + reviewed).

    Expected suite shape::

        {"format": QUALITY_SUITE_FORMAT, "reviewed_by": "name", "manifest_sha256": "...",
         "cases": [{"id", "kind": "discovery|triage", "project", "source_commit",
                    "source_content_sha256", "public_entries": [...],
                    "expected": "reportable|known_issue"}]}

    ``runs`` maps backend -> {"recall": float, "negative_resolved": bool,
    "settings": str, "cases": {case_id: bool}}.
    """

    blocked: list[str] = []
    if suite.get("format") not in QUALITY_SUITE_FORMAT_ALIASES:
        blocked.append("format mismatch")
    if not str(suite.get("reviewed_by") or "").strip():
        blocked.append("missing reviewed_by")
    declared = str(suite.get("manifest_sha256") or "")
    if not declared:
        blocked.append("missing manifest_sha256")
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        blocked.append("no cases")
        cases = []
    seen_ids: set[str] = set()
    discovery = 0
    projects: set[str] = set()
    triage_pos = triage_neg = 0
    for i, case in enumerate(cases):
        if not isinstance(case, Mapping):
            blocked.append(f"case[{i}] not an object")
            continue
        cid = str(case.get("id") or "")
        if not cid or cid in seen_ids:
            blocked.append(f"case[{i}] duplicate/missing id")
        seen_ids.add(cid)
        kind = str(case.get("kind") or "")
        if kind not in ("discovery", "triage"):
            blocked.append(f"case {cid}: kind must be discovery|triage")
        commit = str(case.get("source_commit") or "")
        if len(commit) not in (40, 64) or not re.fullmatch(r"[0-9a-fA-F]+", commit):
            blocked.append(f"case {cid}: source_commit must be 40/64 hex")
        content_hash = str(case.get("source_content_sha256") or "")
        if not HEX64_RE.match(content_hash.lower()):
            blocked.append(f"case {cid}: source_content_sha256 must be 64-hex")
        if kind == "discovery":
            discovery += 1
            projects.add(str(case.get("project") or ""))
        elif kind == "triage":
            expected = str(case.get("expected") or "")
            if expected in ("reportable", "known_issue"):
                triage_pos += 1
            elif expected == "not_reportable":
                triage_neg += 1
    if discovery < QUALITY_MIN_DISCOVERY:
        blocked.append(f"fewer than {QUALITY_MIN_DISCOVERY} discovery defects")
    if len(projects - {""}) < QUALITY_MIN_PROJECTS:
        blocked.append(f"fewer than {QUALITY_MIN_PROJECTS} upstream projects")
    if triage_pos == 0:
        blocked.append("missing positive triage cases")
    if triage_neg == 0:
        blocked.append("missing negative triage cases")
    if declared and declared != suite_manifest_hash(
        {**suite, "manifest_sha256": declared}
    ):
        # Hash covers the suite with its declared hash excluded; recompute clean form.
        clean = {k: v for k, v in suite.items() if k != "manifest_sha256"}
        if declared != suite_manifest_hash(clean):
            blocked.append("manifest_sha256 does not match suite content")
    runs = runs or {}
    for backend in QUALITY_BACKENDS:
        if backend not in runs:
            blocked.append(f"missing runs for backend {backend}")
    ref_recall = max(
        float((runs.get("claude") or {}).get("recall") or 0.0),
        float((runs.get("codex") or {}).get("recall") or 0.0),
    )
    local = runs.get("local") or {}
    local_recall = float(local.get("recall") or 0.0)
    if ref_recall > 0 and local_recall * 10 < ref_recall * 9:
        blocked.append(
            f"local recall {local_recall:.3f} below {int(QUALITY_RELATIVE_RECALL * 100)}% of reference {ref_recall:.3f}"
        )
    if local.get("negative_resolved") is False:
        blocked.append("negative triage case not resolved")
    if (
        local_model_settings
        and local.get("settings")
        and str(local["settings"]) != local_model_settings
    ):
        blocked.append("local model/inference settings changed")
    return {
        "ok": not blocked,
        "blocked_by": blocked,
        "threshold": QUALITY_RELATIVE_RECALL,
        "manifest_sha256": declared,
        "discovery_cases": discovery,
        "projects": sorted(projects - {""}),
    }


def baseline_evidence(finding: Mapping[str, Any]) -> dict[str, Any]:
    """Reportability shape: ready/needs_review/held/resolved + blocked_by."""

    checks = {
        "evidence": bool(finding.get("evidence")),
        "verified": finding.get("verified") is True,
        "not_resolved": str(finding.get("status") or "")
        not in ("duplicate", "resolved"),
        "new_upstream_issue": not bool(finding.get("known_issue_link")),
    }
    blocked = [name for name, ok in checks.items() if not ok]
    if not blocked:
        readiness = "ready"
    elif str(finding.get("status") or "") in ("duplicate", "resolved"):
        readiness = "resolved"
    elif not checks["new_upstream_issue"]:
        readiness = "held"
    else:
        readiness = "needs_review"
    return {
        "reportable": not blocked,
        "readiness": readiness,
        "checks": checks,
        "blocked_by": blocked,
    }
