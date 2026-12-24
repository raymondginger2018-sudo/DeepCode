"""Runtime context guidance loop (FuzzingBrain FBv3 / CtxFuzz-style).

Borrowed from ``aixcc-fuzzingbrain/v3-agentic-research/docs/context-guidance.md``,
``context-evaluation.md``, ``model-quality.md``, ``architecture.md`` and
``upstream-policy.md``:

* a context-guidance record binds source commit/content, harness text,
  sanitizer, both binary hashes and runtime bundles into one content identity;
* a mutator is a Python ``mutate(seed: bytes) -> bytes`` whose provenance and
  failure history are tracked: 3 code failures pause it, one automatic repair
  pass per directed run, ``replaces_mutator_id`` clears only after a replay;
* a condition queue bounds depth (5), children (8), tasks (256) and attempts
  per task (3); a taken root branch retires undispatched tasks as ``satisfied``;
* weighted seed selection uses sink/condition/path weights 8/4/1 with at most
  one quarter of engine selections going to weighted seeds;
* evaluation distinguishes blind discovery from targeted controls, and the
  model-quality suite requalifies on 90% relative recall of BOTH references;
* the run budget formula reserves a triage window (600 s) and divides time
  across targets by remaining turns.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# -- run/scheduler constants (context-guidance.md, architecture.md) ---------

CONTEXT_WALL_SHARE = 0.1
PENDING_WINDOW = 16_384
SEED_WEIGHTS: dict[str, int] = {"sink": 8, "cond": 4, "path": 1}
WEIGHTED_ENGINE_SHARE = 0.25  # libFuzzer keeps ordinary mutation for 3/4
SEED_CACHE_MAX_COUNT = 128
SEED_CACHE_MAX_BYTES = 8 * 1024 * 1024
CONDITION_QUEUE_LIMITS: dict[str, int] = {
    "depth": 5,
    "children": 8,
    "tasks": 256,
    "attempts": 3,
}
CODE_FAILURE_PAUSE = 3
MAX_REPAIR_PASSES_PER_MUTATOR = 1
TEMPORARY_RETRIES = 3
TRIAGE_RESERVE_SECONDS = 600
DEFAULT_HARNESS_TIME = 0  # filled by plan_budget from wall time

# -- evaluation / qualification constants (model-quality.md) ----------------

QUALITY_SUITE_FORMAT = "fbv3-quality-suite-v1"
QUALITY_BACKENDS = ("claude", "codex", "local")
QUALITY_MIN_DISCOVERY_DEFECTS = 10
QUALITY_MIN_UPSTREAM_PROJECTS = 3
QUALITY_MIN_RELATIVE_RECALL = 0.9
QUALITY_OUTCOMES = ("reportable", "known_issue", "rejected")
QUALITY_EXIT_QUALIFIED = 0
QUALITY_EXIT_FAILED = 1
QUALITY_EXIT_INVALID = 2

EVIDENCE_KIND_BLIND = "blind"
EVIDENCE_KIND_TARGETED = "targeted"
EVIDENCE_KIND_DELIVERY = "delivery"

UPSTREAM_STAGES = (
    "crash_path_audit",
    "stable_harness_execution",
    "production_reproduction",
    "bundle_review",
    "security_impact_review",
    "upstream_security_scope",
)
UPSTREAM_KNOWN_ISSUE = "known_issue"
UPSTREAM_NEEDS_REVIEW = "needs_review"
UPSTREAM_NEW = "new"


# ---------------------------------------------------------------------------
# Identity binding
# ---------------------------------------------------------------------------


def _sha256(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def context_identity(
    *,
    source_commit: str,
    source_content_sha256: str,
    harness_text: str,
    sanitizer: str,
    binary_hashes: Sequence[str],
    runtime_bundles: Sequence[str],
    portable_source_sha256: str = "",
) -> dict[str, str]:
    """Identity binds source, harness, sanitizer, binaries and runtime bundles.

    ``portable_source_sha256`` is the ``fbv3-source-bytes-v1`` variant
    (path + bytes + symlink targets) used only to diagnose copies across
    filesystems; the strict identity still uses ``source_content_sha256``.
    """

    canonical = {
        "source_commit": source_commit,
        "source_content_sha256": source_content_sha256,
        "harness_sha256": _sha256(harness_text),
        "sanitizer": sanitizer,
        "binaries": sorted(binary_hashes),
        "runtimes": sorted(runtime_bundles),
    }
    identity = _sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")))
    return {
        "identity": identity,
        "source_commit": source_commit,
        "source_content_sha256": source_content_sha256,
        "portable_source_sha256": portable_source_sha256,
        "state_dir": f"context/{identity}",
    }


def portable_source_identity(
    files: Mapping[str, bytes],
    symlinks: Mapping[str, str] | None = None,
) -> str:
    """``fbv3-source-bytes-v1``: binds paths, file bytes, and symlink targets."""

    h = hashlib.sha256()
    for path in sorted(files):
        h.update(path.encode("utf-8"))
        h.update(b"\0")
        h.update(files[path])
        h.update(b"\0")
    for path in sorted(symlinks or {}):
        h.update(b"L")
        h.update(path.encode("utf-8"))
        h.update(b"\0")
        h.update(str(symlinks[path]).encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


class EvidenceStore:
    """State keyed by identity; each blob verified on load (atomic write)."""

    def __init__(self, root: str = ".") -> None:
        self.root = root
        self.blobs: dict[str, dict[str, Any]] = {}

    def put(self, identity: str, kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        digest = _sha256(text)
        self.blobs[f"{identity}/{kind}"] = {"digest": digest, "payload": dict(payload), "text": text}
        return {"key": f"{identity}/{kind}", "sha256": digest}

    def get(self, identity: str, kind: str) -> dict[str, Any] | None:
        key = f"{identity}/{kind}"
        blob = self.blobs.get(key)
        if blob is None:
            return None
        if _sha256(blob["text"]) != blob["digest"]:
            raise ValueError(f"evidence blob {key} was modified")
        return dict(blob["payload"])


# ---------------------------------------------------------------------------
# Context / mutator records
# ---------------------------------------------------------------------------

CONTEXT_REQUIRED = ("seed_hash", "file", "line", "context_id")
CONTEXT_OPTIONAL = ("branch_goal", "parent_context_id", "harness_citation")


def validate_context_record(record: Mapping[str, Any]) -> list[str]:
    """``submit_context`` contract: measured seed + real source file:line."""

    errors: list[str] = []
    for key in CONTEXT_REQUIRED:
        if not record.get(key):
            errors.append(f"{key} is required")
    if not isinstance(record.get("line"), int) or int(record.get("line", 0)) < 1:
        errors.append("line must be a positive integer")
    if not str(record.get("file") or "").endswith((".c", ".cc", ".cpp", ".h", ".java", ".py", ".rs", ".go")):
        errors.append("file must name a source file")
    goal = record.get("branch_goal")
    if goal is not None and not isinstance(goal, Mapping):
        errors.append("branch_goal must be an object with expression and side")
    if isinstance(goal, Mapping):
        if not goal.get("expression"):
            errors.append("branch_goal.expression is required")
        if str(goal.get("side") or "").lower() not in ("true", "false"):
            errors.append("branch_goal.side must be true|false")
    return errors


@dataclass
class MutatorRecord:
    mutator_id: str
    context_id: str
    source: str
    code_failures: int = 0
    repair_passes: int = 0
    paused: bool = False
    replaces_mutator_id: str = ""
    trials: int = 0
    gains: int = 0
    infra_failures: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutator_id": self.mutator_id,
            "context_id": self.context_id,
            "code_failures": self.code_failures,
            "repair_passes": self.repair_passes,
            "paused": self.paused,
            "replaces_mutator_id": self.replaces_mutator_id,
            "trials": self.trials,
            "gains": self.gains,
            "infra_failures": self.infra_failures,
        }


def validate_mutator_source(source: str) -> dict[str, Any]:
    """``submit_mutator`` requires ``def mutate(seed: bytes) -> bytes``."""

    import ast

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return {"ok": False, "error": f"syntax error: {exc}"}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "mutate":
            args = [a.arg for a in node.args.args]
            if len(args) != 1:
                return {"ok": False, "error": "mutate must take exactly one argument (seed)"}
            returns_bytes = isinstance(node.returns, ast.Name) and node.returns.id == "bytes"
            if not returns_bytes:
                return {"ok": False, "error": "mutate must be annotated -> bytes"}
            return {"ok": True, "args": args, "lines": node.end_lineno or 0}
    return {"ok": False, "error": "no mutate(seed) function found"}


class MutatorRegistry:
    """Tracks code failures, pause, and the one automatic repair pass."""

    def __init__(self) -> None:
        self.mutators: dict[str, MutatorRecord] = {}

    def submit(self, mutator_id: str, context_id: str, source: str, *, replaces: str = "") -> dict[str, Any]:
        check = validate_mutator_source(source)
        if not check["ok"]:
            return check
        if replaces and replaces not in self.mutators:
            return {"ok": False, "error": f"replaces_mutator_id {replaces!r} unknown"}
        self.mutators[mutator_id] = MutatorRecord(
            mutator_id=mutator_id, context_id=context_id, source=source, replaces_mutator_id=replaces
        )
        return {"ok": True, "mutator_id": mutator_id}

    def record_code_failure(self, mutator_id: str) -> dict[str, Any]:
        rec = self.mutators[mutator_id]
        rec.code_failures += 1
        if rec.code_failures >= CODE_FAILURE_PAUSE:
            rec.paused = True
        return {"paused": rec.paused, "code_failures": rec.code_failures}

    def record_infra_failure(self, mutator_id: str) -> dict[str, Any]:
        rec = self.mutators[mutator_id]
        rec.infra_failures += 1
        return {"infra_failures": rec.infra_failures, "counts_as_code_failure": False}

    def repair_allowed(self, mutator_id: str) -> bool:
        rec = self.mutators.get(mutator_id)
        if rec is None:
            return False
        return rec.repair_passes < MAX_REPAIR_PASSES_PER_MUTATOR

    def record_repair_pass(self, mutator_id: str) -> bool:
        if not self.repair_allowed(mutator_id):
            return False
        self.mutators[mutator_id].repair_passes += 1
        return True

    def confirm_replacement(self, new_id: str, *, changed_input: bool, replay_ok: bool) -> bool:
        """Replacement clears its predecessor only after a changed replay succeeds."""

        new = self.mutators.get(new_id)
        if new is None or not new.replaces_mutator_id:
            return False
        if not (changed_input and replay_ok):
            return False
        old = self.mutators.get(new.replaces_mutator_id)
        if old is not None:
            old.paused = False
            old.repair_passes = MAX_REPAIR_PASSES_PER_MUTATOR
        new.code_failures = 0
        return True

    def record_trial(self, mutator_id: str, *, gained: bool) -> None:
        rec = self.mutators[mutator_id]
        rec.trials += 1
        if gained:
            rec.gains += 1


# ---------------------------------------------------------------------------
# Condition queue
# ---------------------------------------------------------------------------


class ConditionQueue:
    """Bounded condition tasks; taken root branches retire work as satisfied."""

    def __init__(self, limits: Mapping[str, int] | None = None) -> None:
        self.limits = dict(CONDITION_QUEUE_LIMITS)
        if limits:
            self.limits.update({k: int(v) for k, v in limits.items()})
        self.tasks: dict[str, dict[str, Any]] = {}

    def add(
        self,
        task_id: str,
        *,
        parent: str = "",
        expression: str = "",
        line: int = 0,
        side: str = "true",
        depth: int = 0,
    ) -> dict[str, Any]:
        if len(self.tasks) >= self.limits["tasks"]:
            return {"ok": False, "error": "condition queue full"}
        if depth > self.limits["depth"]:
            return {"ok": False, "error": "condition depth limit reached"}
        if parent:
            children = sum(1 for t in self.tasks.values() if t.get("parent") == parent)
            if children >= self.limits["children"]:
                return {"ok": False, "error": "condition children limit reached"}
        self.tasks[task_id] = {
            "task_id": task_id,
            "parent": parent,
            "expression": expression,
            "line": line,
            "side": side,
            "depth": depth,
            "attempts": 0,
            "status": "pending",
        }
        return {"ok": True, "task_id": task_id}

    def attempt(self, task_id: str, *, taken: bool = False) -> dict[str, Any]:
        task = self.tasks[task_id]
        if task["status"] != "pending":
            return {"ok": False, "error": f"task is {task['status']}"}
        task["attempts"] += 1
        if taken:
            task["status"] = "taken"
            # root branch transition -> undispatched work becomes satisfied
            for other in self.tasks.values():
                if other is not task and other["status"] == "pending" and other["parent"] == task_id:
                    other["status"] = "satisfied"
        elif task["attempts"] >= self.limits["attempts"]:
            task["status"] = "exhausted"
        return {"status": task["status"], "attempts": task["attempts"]}

    def pending(self) -> list[str]:
        return [tid for tid, t in self.tasks.items() if t["status"] == "pending"]

    def summary(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for task in self.tasks.values():
            counts[task["status"]] = counts.get(task["status"], 0) + 1
        return counts


# ---------------------------------------------------------------------------
# Weighted seed selection + seed cache
# ---------------------------------------------------------------------------


def weighted_seed_choice(
    seeds: Sequence[Mapping[str, Any]],
    *,
    rng: random.Random | None = None,
) -> str | None:
    """Pick a seed by sink(8)/condition(4)/path(1) weight; unknown role = 1."""

    if not seeds:
        return None
    weights = [SEED_WEIGHTS.get(str(s.get("role") or "path"), 1) for s in seeds]
    chooser = rng or random
    return str(chooser.choices(seeds, weights=weights, k=1)[0]["id"])


def engine_selection_mode(rng: random.Random | None = None) -> str:
    """libFuzzer: 3/4 ordinary mutation, 1/4 weighted measured seed."""

    chooser = rng or random
    return "weighted" if chooser.random() < WEIGHTED_ENGINE_SHARE else "ordinary"


class SeedCache:
    """Bounded immutable-seed cache (count and byte caps)."""

    def __init__(self) -> None:
        self.items: dict[str, bytes] = {}
        self.total_bytes = 0

    def add(self, seed_id: str, data: bytes) -> bool:
        if seed_id in self.items:
            return True
        if len(self.items) >= SEED_CACHE_MAX_COUNT:
            return False
        if self.total_bytes + len(data) > SEED_CACHE_MAX_BYTES:
            return False
        self.items[seed_id] = bytes(data)
        self.total_bytes += len(data)
        return True

    def get(self, seed_id: str) -> bytes | None:
        return self.items.get(seed_id)


# ---------------------------------------------------------------------------
# Budget formula
# ---------------------------------------------------------------------------


def plan_budget(
    *,
    duration_seconds: float,
    now: float,
    targets: Sequence[str],
    turns: int,
    triage_reserve: float = TRIAGE_RESERVE_SECONDS,
) -> dict[str, Any]:
    """Deadline formulas from architecture.md (deadline = now + duration)."""

    deadline = now + float(duration_seconds)
    remaining = max(0.0, deadline - now)
    harness_end = deadline - min(remaining / 2.0, float(duration_seconds) + triage_reserve)
    exploration_end = deadline - min(triage_reserve, remaining / 2.0)
    share = min(float(duration_seconds), (exploration_end - now) / max(1, int(turns)))
    return {
        "deadline": deadline,
        "harness_end": harness_end,
        "exploration_end": exploration_end,
        "share_per_target": share,
        "targets": list(targets),
        "triage_reserve": triage_reserve,
    }


# ---------------------------------------------------------------------------
# Evaluation methodology: blind vs targeted + model quality suite
# ---------------------------------------------------------------------------


def evidence_kind(kind: str) -> str:
    value = str(kind or "").strip().lower()
    if value not in (EVIDENCE_KIND_BLIND, EVIDENCE_KIND_TARGETED, EVIDENCE_KIND_DELIVERY):
        raise ValueError(f"evidence kind must be blind|targeted|delivery, got {kind!r}")
    return value


def aggregate_discovery_recall(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Only blind runs count toward discovery recall; targeted controls do not."""

    blind = [r for r in runs if evidence_kind(r.get("kind") or "blind") == EVIDENCE_KIND_BLIND]
    targeted = [r for r in runs if evidence_kind(r.get("kind") or "blind") == EVIDENCE_KIND_TARGETED]
    hit = sum(1 for r in blind if r.get("discovered"))
    return {
        "blind_runs": len(blind),
        "targeted_runs": len(targeted),
        "discovery_recall": round(hit / len(blind), 4) if blind else 0.0,
        "targeted_excluded": True,
        "note": "targeted controls are not blind discoveries",
    }


def qualify_quality_suite(
    manifest: Mapping[str, Any],
    *,
    runs: Mapping[str, Mapping[str, Any]],
    local_settings: str = "",
) -> dict[str, Any]:
    """``model-quality.md`` qualification: 10 defects/3 projects, 90% vs BOTH refs.

    The structural checks (format, case shape, counts, run completeness) are
    delegated to :func:`deepcode_security.challenge_corpus.validate_quality_suite` — one
    validator for both benchmark manifest dialects. This function keeps the
    fbv3-specific rules: triage cases carry ``operation_id``, discovery AND
    triage recall must each reach 90% of BOTH references, and the exit code is
    tri-state (0 qualified / 1 failed / 2 invalid).
    """

    from deepcode_security.challenge_corpus import suite_manifest_hash, validate_quality_suite

    cases = manifest.get("cases")
    adapted_cases: list[dict[str, Any]] = []
    local_failed: list[str] = []
    for case in cases if isinstance(cases, list) else []:
        if not isinstance(case, Mapping):
            adapted_cases.append({})
            continue
        adapted = dict(case)
        if str(adapted.get("kind") or "") == "triage":
            if not adapted.get("operation_id"):
                local_failed.append(
                    f"triage case {adapted.get('id', '')}: operation_id is required"
                )
            outcomes = [
                str(entry.get("outcome") or "")
                for entry in adapted.get("expectations") or []
            ]
            if "reportable" in outcomes or "known_issue" in outcomes:
                adapted["expected"] = "reportable"
            elif "rejected" in outcomes:
                adapted["expected"] = "not_reportable"
        adapted_cases.append(adapted)

    adapted_runs: dict[str, dict[str, Any]] = {}
    for backend, run in (runs or {}).items():
        row = dict(run)
        if "recall" not in row:
            row["recall"] = row.get("discovery_recall", 0.0)
        adapted_runs[backend] = row

    suite: dict[str, Any] = {
        "format": manifest.get("format"),
        "reviewed_by": manifest.get("reviewed_by") or "fbv3-quality-suite",
        "cases": adapted_cases,
    }
    if manifest.get("manifest_sha256"):
        suite["manifest_sha256"] = manifest["manifest_sha256"]
    else:
        suite["manifest_sha256"] = suite_manifest_hash(suite)

    shared = validate_quality_suite(
        suite, runs=adapted_runs, local_model_settings=local_settings
    )
    # The shared validator's single-recall check and per-local negative check
    # are replaced below by the fbv3 dual-recall and all-backend checks.
    blocked = [
        message
        for message in shared.get("blocked_by", [])
        if not message.startswith("local recall ")
        and message != "negative triage case not resolved"
    ]

    invalid_markers = (
        "format mismatch",
        "no cases",
        "not an object",
        "missing id",
        "40/64 hex",
        "64-hex",
    )
    invalid = any(marker in message for message in blocked for marker in invalid_markers)

    failed = list(blocked) + list(local_failed)
    refs = [adapted_runs.get("claude") or {}, adapted_runs.get("codex") or {}]
    local = adapted_runs.get("local") or {}
    for field_name in ("discovery_recall", "triage_recall"):
        local_val = float(local.get(field_name) or 0.0)
        for ref_name, ref in zip(("claude", "codex"), refs):
            ref_val = float(ref.get(field_name) or 0.0)
            if ref_val <= 0:
                failed.append(f"{field_name}: reference {ref_name} missing")
                continue
            if local_val + 1e-9 < QUALITY_MIN_RELATIVE_RECALL * ref_val:
                failed.append(
                    f"{field_name}: local {local_val:.3f} < 90% of {ref_name} {ref_val:.3f}"
                )
    for backend in ("local", "claude", "codex"):
        run = adapted_runs.get(backend) or {}
        if run.get("negative_resolved") is False:
            failed.append(f"{backend}: negative case not resolved")

    if invalid:
        code = QUALITY_EXIT_INVALID
    elif failed:
        code = QUALITY_EXIT_FAILED
    else:
        code = QUALITY_EXIT_QUALIFIED
    return {
        "exit": code,
        "qualified": code == QUALITY_EXIT_QUALIFIED,
        "failed": failed,
        "discovery_cases": shared.get("discovery_cases", 0),
        "projects": shared.get("projects", []),
        "threshold": QUALITY_MIN_RELATIVE_RECALL,
    }


# ---------------------------------------------------------------------------
# Upstream verification policy + test contracts
# ---------------------------------------------------------------------------


def evaluate_upstream(
    evidence: Mapping[str, Any],
    *,
    upstream_matches: Sequence[Mapping[str, Any]] = (),
    lookup_enabled: bool = True,
) -> dict[str, Any]:
    """Gate chain: a reproducible crash alone is insufficient for a report."""

    missing = [
        stage
        for stage in UPSTREAM_STAGES
        if stage != "upstream_security_scope" and not evidence.get(stage)
    ]
    if not lookup_enabled:
        status = UPSTREAM_NEEDS_REVIEW
        note = "upstream lookup disabled; needs review"
    elif missing:
        status = UPSTREAM_NEEDS_REVIEW
        note = "missing gates: " + ", ".join(missing)
    elif upstream_matches:
        status = UPSTREAM_KNOWN_ISSUE
        note = "matches an existing upstream issue"
    else:
        status = UPSTREAM_NEW
        note = "no upstream match"
    return {
        "status": status,
        "missing_gates": missing,
        "matches": [dict(m) for m in upstream_matches],
        "note": note,
        "report_export_allowed": status == UPSTREAM_NEW and not missing,
    }


@dataclass
class Test_Obligation:
    """A claim is not established by a green test with scripted doubles."""

    claim: str
    fast_tests: list[str] = field(default_factory=list)
    independent_evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim": self.claim,
            "fast_tests": list(self.fast_tests),
            "independent_evidence": self.independent_evidence,
        }


def obligation_has_oracle(obligation: Mapping[str, Any]) -> bool:
    fast = obligation.get("fast_tests") or []
    return bool(fast) and bool(str(obligation.get("independent_evidence") or "").strip())
