"""Editable harness surface, evidence-first selection, and Tier-1 ranking bench.

Borrowed from Mantis ``reference/evals/``:

* the runnable pipeline is a small editable file tree (``workflow.json`` +
  ``prompts/<node_id>.md`` + ``tool_guidance.md``); base/compile round-trips,
  ``validate_tree`` accumulates every problem into one error string that can be
  fed back verbatim, and the production loader has the final word;
* self-evolution cost is disclosed before any model call
  (``rollouts_per_iteration(k)``), and adoption is human-gated (diff + validate
  + ``--yes`` + ``.bak``);
* selection is ground-truth-free and evidence-first: drop failed/empty runs,
  non-regression against the intersection of base runs, evidence score weighted
  by tier and severity, fewer tokens as tie-breaker, blind listwise tie-break
  only inside ``TIE_EPSILON``;
* ``score_ranking`` is a pure zero-token Tier-1 benchmark (recall@k, nDCG@k,
  MRR, coverage ceiling) against a pinned, validated ground truth.
"""

from __future__ import annotations

import difflib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

WORKFLOW_FILE = "workflow.json"
PROMPTS_DIR = "prompts"
GUIDANCE_FILE = "tool_guidance.md"
SURFACE_NAME = "deepcode"
MAX_NODE_PROMPT_CHARS = 12_000
TREE_ALWAYS_ON_MAX = 200_000

DEFAULT_KS = (1, 3, 5, 10, 20)
TIE_EPSILON = 0.5
SCORE_FLOOR_TOLERANCE = 1e-6

EVIDENCE_WEIGHTS = {
    "patch_verified": 3.0,
    "dynamic_confirmed": 3.0,
    "reproduced": 2.0,
    "static_confirmed": 1.0,
    "confirmed": 1.0,
    "viable": 0.5,
    "reported": 0.0,
}
SEVERITY_WEIGHTS = {
    "critical": 1.5,
    "high": 1.25,
    "medium": 1.0,
    "low": 0.5,
    "info": 0.25,
}
DISMISSED_STATUSES = ("false_positive", "non_viable", "sample_or_test")
CONFIRMED_STATUSES = (
    "static_confirmed",
    "confirmed",
    "viable",
    "reproduced",
    "dynamic_confirmed",
    "patch_verified",
)
MACHINE_VERIFIED_STATUSES = ("dynamic_confirmed", "patch_verified", "reproduced")
ANSWER_KEY_GLOBS = ("*ground_truth*.json", "*_dataset*.json")


# ---------------------------------------------------------------------------
# Workflow-as-editable-tree
# ---------------------------------------------------------------------------


def _agent_nodes(workflow: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        dict(n)
        for n in workflow.get("nodes") or []
        if isinstance(n, Mapping) and n.get("type", "agent") == "agent"
    ]


def prompt_path(node_id: str) -> str:
    return f"{PROMPTS_DIR}/{node_id}.md"


def on_surface(rel: str, workflow: Mapping[str, Any] | None = None) -> bool:
    """Whether ``rel`` is one of the editable kinds (stricter than a dir scan)."""

    rel = str(rel or "").replace("\\", "/").strip().strip("/")
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return False
    if rel in (WORKFLOW_FILE, GUIDANCE_FILE):
        return True
    if rel.startswith(PROMPTS_DIR + "/") and rel.endswith(".md") and rel.count("/") == 1:
        node_id = rel[len(PROMPTS_DIR) + 1 : -3]
        if not node_id or not node_id[0].isalpha() and node_id[0] != "_":
            return False
        if not all(ch.isalnum() or ch in "_-" for ch in node_id):
            return False
        if workflow is None:
            return True
        return node_id in {str(n.get("id")) for n in _agent_nodes(workflow)}
    return False


def base_tree(workflow: Mapping[str, Any]) -> dict[str, str]:
    """Render a workflow dict into the editable tree (prompts live in files)."""

    out: dict[str, str] = {}
    wf = json.loads(json.dumps(workflow))
    for node in wf.get("nodes") or []:
        if not isinstance(node, dict) or node.get("type", "agent") != "agent":
            continue
        node_id = str(node.get("id") or "")
        text = node.pop("system_prompt", "") or ""
        if node_id:
            out[prompt_path(node_id)] = str(text).rstrip() + "\n" if text else ""
    out[GUIDANCE_FILE] = ""
    out[WORKFLOW_FILE] = json.dumps(wf, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return out


def compile_tree(tree: Mapping[str, str]) -> dict[str, Any]:
    """Fold an edited tree back into a workflow dict (empty prompt = default)."""

    raw = tree.get(WORKFLOW_FILE)
    if raw is None:
        raise ValueError("workflow.json is missing")
    try:
        wf = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"workflow.json is not valid JSON: {exc}") from exc
    if not isinstance(wf, dict):
        raise TypeError("workflow.json must be a JSON object")
    guidance = str(tree.get(GUIDANCE_FILE) or "").strip()
    for node in wf.get("nodes") or []:
        if not isinstance(node, dict) or node.get("type", "agent") != "agent":
            continue
        node_id = str(node.get("id") or "")
        text = str(tree.get(prompt_path(node_id)) or "").strip()
        if not text:
            text = str(node.get("system_prompt") or "").strip()
        else:
            node["system_prompt"] = text + ("\n\n" + guidance if guidance else "")
        if not text:
            node.pop("system_prompt", None)
    return wf


def validate_tree(
    tree: Mapping[str, str],
    base: Mapping[str, str],
    *,
    production_loader: Any = None,
    allowed_tools: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Validate a proposed tree; all problems are joined into one error string."""

    errs: list[str] = []
    try:
        compiled = compile_tree(tree)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    try:
        base_wf = json.loads(base[WORKFLOW_FILE])
    except (KeyError, ValueError):
        base_wf = {}
    base_nodes = {str(n.get("id")): n for n in _agent_nodes(base_wf)}
    base_cfg = base_wf.get("config") or {}
    new_cfg = compiled.get("config") or {}
    if base_wf:
        if new_cfg.get("sandbox") != base_cfg.get("sandbox"):
            errs.append(
                "config.sandbox is locked: what the pipeline may execute is the operator's decision"
            )
        for key in set(base_cfg) | set(new_cfg):
            if key == "sandbox":
                continue
            if base_cfg.get(key) != new_cfg.get(key):
                errs.append(f"config.{key} is locked")
        if compiled.get("budget") != base_wf.get("budget"):
            errs.append("workflow budget is locked")
    guidance_len = len(str(tree.get(GUIDANCE_FILE) or ""))
    nodes = _agent_nodes(compiled)
    for node in nodes:
        node_id = str(node.get("id") or "")
        if not node_id:
            errs.append("agent node is missing an id")
            continue
        system_prompt = str(node.get("system_prompt") or "")
        if not system_prompt and not node.get("skill"):
            errs.append(
                f"node {node_id}: a new stage must carry its instruction inline as "
                '"system_prompt"'
            )
        base_node = base_nodes.get(node_id)
        if base_node is not None and node.get("api_base") != base_node.get("api_base"):
            errs.append(f"node {node_id}: api_base is locked")
        total = len(system_prompt) + guidance_len
        if total > MAX_NODE_PROMPT_CHARS:
            errs.append(
                f"node {node_id}: prompt+guidance is {total} chars > {MAX_NODE_PROMPT_CHARS}; "
                "every token is paid on every call of that node -- cut, do not add"
            )
    if allowed_tools is not None:
        allowed = set(allowed_tools)
        for node in nodes:
            for tool in node.get("tools") or []:
                if tool not in allowed:
                    errs.append(f"node {node.get('id')}: tool {tool!r} is not in the closed set")
    for rel in tree:
        if not on_surface(rel, base_wf or compiled):
            errs.append(f"{rel}: not on the editable surface")
        if rel.startswith(PROMPTS_DIR + "/") and rel not in base and str(tree[rel]).strip():
            errs.append(f"{rel}: a new stage carries its instruction inline in workflow.json")
    if sum(len(str(v)) for v in tree.values()) > TREE_ALWAYS_ON_MAX:
        errs.append(f"tree always-on text exceeds {TREE_ALWAYS_ON_MAX} chars")
    if production_loader is not None:
        try:
            production_loader(compiled)
        except Exception as exc:  # noqa: BLE001 - loader verdict is data
            errs.append(f"production loader rejected the tree: {exc}")
    if errs:
        raise ValueError(" | ".join(errs))
    return {
        "agent_nodes": len(nodes),
        "edges": len(compiled.get("edges") or []),
        "prompt_files": sum(1 for rel in tree if rel.startswith(PROMPTS_DIR + "/")),
        "guidance_chars": guidance_len,
    }


def diff_summary(base: Mapping[str, str], proposed: Mapping[str, str]) -> dict[str, Any]:
    added = sorted(set(proposed) - set(base))
    removed = sorted(set(base) - set(proposed))
    changed = sorted(
        k for k in set(base) & set(proposed) if str(base[k]) != str(proposed[k])
    )
    return {"added": added, "removed": removed, "changed": changed, "changed_count": len(changed)}


def unified_diff(base: Mapping[str, str], proposed: Mapping[str, str]) -> str:
    chunks: list[str] = []
    for rel in sorted(set(base) | set(proposed)):
        old = str(base.get(rel, "")).splitlines(keepends=True)
        new = str(proposed.get(rel, "")).splitlines(keepends=True)
        if old == new:
            continue
        chunks.extend(
            difflib.unified_diff(old, new, fromfile=f"a/{rel}", tofile=f"b/{rel}")
        )
    return "".join(chunks)


def adopt_gate(
    base: Mapping[str, str],
    proposed: Mapping[str, str],
    *,
    yes: bool = False,
    allowed_tools: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Human-gated adoption: diff → validate → require ``--yes``."""

    merged = {**base, **proposed}
    diff = unified_diff(base, merged)
    if not diff.strip():
        return {"ok": False, "reason": "nothing to adopt", "diff": ""}
    try:
        validate_tree(merged, base, allowed_tools=allowed_tools)
    except ValueError as exc:
        return {"ok": False, "reason": f"refusing to adopt: {exc}", "diff": diff}
    if not yes:
        return {
            "ok": False,
            "reason": "dry run: pass --yes to write this harness",
            "diff": diff,
            "compiled": None,
        }
    return {"ok": True, "diff": diff, "compiled": compile_tree(merged)}


# ---------------------------------------------------------------------------
# Evolution cost disclosure + proposer constants
# ---------------------------------------------------------------------------


def rollouts_per_iteration(k: int) -> dict[str, int]:
    """Disclose cost before any model call: k base + 2k candidates + k finals."""

    k = max(1, int(k))
    return {
        "base_rollouts": k,
        "candidate_rollouts": 2 * k,
        "final_rollouts": k,
        "rollouts": 4 * k,
        "proposer_sessions": 3 * k,
    }


PROPOSER_LIMITS = {
    "max_tool_output_chars": 20_000,
    "max_steps_default": 60,
    "session_timeout_seconds": 1800,
    "proposer_max_output_tokens": 65_536,
    "empty_turn_max_attempts": 2,
    "max_session_read_chars": 300_000,
    "unwind_grace_seconds": 60,
    "default_rollout_timeout_seconds": 3 * 3600,
}
SALVAGED_MARKER = "[SALVAGED PARTIAL PROPOSAL]"
KEEP_BASE = "KEEP_BASE"

SURFACE_RULES = (
    "THE TOOL SET IS CLOSED",
    "workflow.json MUST STAY VALID",
    "THE FINDINGS ARE NOT YOURS TO SHAPE",
)


def read_budget_allowed(left: int) -> bool:
    return left > 0


def read_budget_footer(left: int, limit: int, lines: int) -> str:
    return (
        f"\n[read budget: {left:,} of {limit:,} characters left this session; "
        f"file has {lines:,} lines]"
    )


def answer_key_name(name: str) -> bool:
    import fnmatch

    return any(fnmatch.fnmatch(name, pattern) for pattern in ANSWER_KEY_GLOBS)


# ---------------------------------------------------------------------------
# Evidence-first selection (pure)
# ---------------------------------------------------------------------------


def _finding_key(finding: Mapping[str, Any]) -> str:
    path = str(finding.get("file") or finding.get("filepath") or finding.get("path") or "")
    vuln_class = str(
        finding.get("cwe")
        or finding.get("cwe_id")
        or finding.get("vulnerability_class")
        or finding.get("class")
        or ""
    )
    if path:
        return f"{path}#{vuln_class or 'unknown'}"
    title = str(finding.get("title") or "")
    return " ".join(title.lower().split()[:5]) or "unknown"


def score_evidence(findings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Ground-truth-free evidence vector: tier_weight*sev_weight, dismissals -.25."""

    by_status: dict[str, int] = {}
    score = 0.0
    confirmed_keys: list[str] = []
    verified_keys: list[str] = []
    live = dismissed = verified = confirmed = 0
    for finding in findings:
        status = str(finding.get("status") or "").lower()
        severity = str(finding.get("severity") or "medium").lower()
        sev_w = SEVERITY_WEIGHTS.get(severity, 1.0)
        by_status[status] = by_status.get(status, 0) + 1
        key = _finding_key(finding)
        if status in DISMISSED_STATUSES:
            dismissed += 1
            score -= 0.25 * sev_w
            continue
        live += 1
        if status in CONFIRMED_STATUSES:
            score += EVIDENCE_WEIGHTS.get(status, 0.0) * sev_w
            confirmed += 1
            if key not in confirmed_keys:
                confirmed_keys.append(key)
        if status in MACHINE_VERIFIED_STATUSES:
            verified += 1
            if key not in verified_keys:
                verified_keys.append(key)
    return {
        "by_status": by_status,
        "live": live,
        "dismissed": dismissed,
        "verified": verified,
        "confirmed": confirmed,
        "verified_keys": sorted(verified_keys),
        "confirmed_keys": sorted(confirmed_keys),
        "score": round(score, 3),
    }


def base_floor(base_runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """What a candidate must keep: findings all base runs upheld + weakest score."""

    key_sets: list[set[str]] = []
    scores: list[float] = []
    for run in base_runs:
        if not (run.get("ok") and run.get("delivered")):
            continue
        ev = run.get("evidence") or {}
        if not ev:
            continue
        keys = ev.get("confirmed_keys")
        if keys is None:
            keys = ev.get("verified_keys") or []
        key_sets.append(set(keys))
        scores.append(float(ev.get("score") or 0.0))
    return {
        "keys": sorted(set.intersection(*key_sets)) if key_sets else [],
        "score": min(scores) if scores else 0.0,
        "base_runs": len(scores),
    }


def rank_candidates(
    candidates: Mapping[str, Mapping[str, Any]],
    base_runs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Drop failed/empty, apply non-regression floor, sort evidence then cost."""

    floor = base_floor(base_runs)
    rows: list[dict[str, Any]] = []
    dropped: dict[str, str] = {}
    for label, run in candidates.items():
        if not run.get("ok"):
            dropped[label] = f"rollout failed: {run.get('error', 'not ok')}"
            continue
        if not run.get("delivered"):
            dropped[label] = "rollout delivered no findings report"
            continue
        ev = run.get("evidence") or {}
        if not ev:
            dropped[label] = "no evidence file"
            continue
        kept_keys = set(ev.get("confirmed_keys") or ev.get("verified_keys") or [])
        lost = sorted(set(floor["keys"]) - kept_keys)
        score = float(ev.get("score") or 0.0)
        below = score + SCORE_FLOOR_TOLERANCE < floor["score"]
        non_regressing = not lost and not below
        rows.append(
            {
                "label": label,
                "score": score,
                "verified": int(ev.get("verified") or 0),
                "confirmed": int(ev.get("confirmed") or 0),
                "live": int(ev.get("live") or 0),
                "dismissed": int(ev.get("dismissed") or 0),
                "tokens": int(run.get("tokens") or 0),
                "lost_keys": lost,
                "below_base_score": below,
                "non_regressing": non_regressing,
            }
        )
    rows.sort(key=lambda r: (not r["non_regressing"], -r["score"], r["tokens"], r["label"]))
    eligible = [r for r in rows if r["non_regressing"]]
    tie: list[str] = []
    if len(eligible) >= 2 and abs(eligible[0]["score"] - eligible[1]["score"]) < TIE_EPSILON:
        top = eligible[0]["score"]
        tie = [r["label"] for r in eligible if abs(r["score"] - top) < TIE_EPSILON]
    return {
        "base_floor": floor,
        "ranked": rows,
        "eligible": eligible,
        "tie": tie,
        "dropped": dropped,
    }


def select_candidate(
    candidates: Mapping[str, Mapping[str, Any]],
    base_runs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Pick the evidence winner; tie/failure never defaults to a pick."""

    ranking = rank_candidates(candidates, base_runs)
    eligible = ranking["eligible"]
    if not eligible:
        reasons = "; ".join(f"{k}: {v}" for k, v in ranking["dropped"].items())
        return {
            "ok": False,
            "decided_by": "none",
            "error": "no candidate is adoptable: " + (reasons or "no eligible candidates"),
            "ranking": ranking,
        }
    if ranking["tie"] and len(ranking["tie"]) >= 2:
        return {
            "ok": False,
            "decided_by": "needs_blind_tie_break",
            "tie": ranking["tie"],
            "ranking": ranking,
            "error": "evidence tie among " + ", ".join(ranking["tie"]),
        }
    winner = eligible[0]
    floor = ranking["base_floor"]
    why = (
        f"evidence: score {winner['score']:.2f} with {winner['verified']} machine-verified, "
        f"{winner['confirmed']} confirmed and {winner['live']} live findings "
        f"({winner['dismissed']} dismissed) at {winner['tokens']:,} tokens; "
        f"keeps every finding all base runs confirmed {floor['keys']} and scores at or "
        f"above the weakest base run ({floor['score']:.2f})"
    )
    return {
        "ok": True,
        "decided_by": "evidence",
        "chosen": winner["label"],
        "why": why,
        "ranking": ranking,
    }


# ---------------------------------------------------------------------------
# Tier-1 ranking benchmark (zero tokens)
# ---------------------------------------------------------------------------


def validate_ground_truth(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, Mapping):
        raise TypeError("ground truth must be an object")
    entries = raw.get("vulnerable_files")
    if not isinstance(entries, list) or not entries:
        raise ValueError("ground truth needs a non-empty 'vulnerable_files' list")
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise TypeError(f"vulnerable_files[{i}] is not an object")
        file = str(entry.get("file") or "").replace("\\", "/").strip("/")
        if not file:
            raise ValueError(f"vulnerable_files[{i}] is missing 'file'")
        if file in seen:
            raise ValueError(f"vulnerable_files[{i}] duplicates '{file}'")
        seen.add(file)
        out.append(
            {
                "id": str(entry.get("id") or f"gt-{i}"),
                "file": file,
                "class": str(entry.get("class") or ""),
            }
        )
    return out


def extract_upstream_pin(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, Mapping):
        return None
    upstream = raw.get("upstream")
    if not isinstance(upstream, Mapping) or not upstream.get("commit"):
        return None
    return {
        "repo": str(upstream.get("repo") or ""),
        "tag": str(upstream.get("tag") or ""),
        "commit": str(upstream.get("commit") or "").lower(),
    }


def ground_truth_status(
    gt_entries: Sequence[Mapping[str, str]],
    target_root: str,
    *,
    target_commit: str | None = None,
    pinned_commit: str | None = None,
) -> dict[str, Any]:
    """Split into present/missing; commit_match is tri-state (True/False/None)."""

    from pathlib import Path

    root = Path(target_root)
    present = [e for e in gt_entries if (root / e["file"]).is_file()]
    missing = [e for e in gt_entries if not (root / e["file"]).is_file()]
    if not present:
        raise ValueError(
            f"none of the {len(gt_entries)} ground-truth files exist under {root}; wrong --target?"
        )
    commit_match: bool | None = None
    if pinned_commit and target_commit:
        commit_match = target_commit.lower() == pinned_commit.lower()
    return {
        "present": present,
        "missing": missing,
        "commit_match": commit_match,
        "warning": (
            "target HEAD differs from the pinned tag -- scores are not comparable"
            if commit_match is False
            else ("target is not a git checkout; pin not verified" if commit_match is None else "")
        ),
    }


def _slice_root(entry: Mapping[str, Any]) -> str:
    roots = entry.get("root_paths")
    if roots:
        return str(roots[0])
    return str(entry.get("key") or entry.get("root") or ".")


def _slice_contains(root: str, file: str) -> bool:
    root = str(root).replace("\\", "/").strip("/")
    file = str(file).replace("\\", "/").strip("/")
    if root in ("", "."):
        return True
    return file == root or file.startswith(root + "/")


def score_ranking(
    slices_payload: Mapping[str, Any],
    gt_entries: Sequence[Mapping[str, str]],
    ks: Sequence[int] = DEFAULT_KS,
) -> dict[str, Any]:
    """Pure zero-token scoring of a ranked slice map against ground truth."""

    slices = [s for s in (slices_payload.get("slices") or []) if isinstance(s, Mapping)]
    roots = [_slice_root(entry) for entry in slices]
    gains = [0] * len(roots)
    per_file: list[dict[str, Any]] = []
    for gt in gt_entries:
        rank: int | None = None
        for idx, root in enumerate(roots):
            if _slice_contains(root, gt["file"]):
                rank = idx + 1
                gains[idx] += 1
                break
        per_file.append({**dict(gt), "rank": rank})
    found_ranks = sorted(e["rank"] for e in per_file if e["rank"] is not None)
    total = len(per_file)

    def _recall_at(k: int) -> float:
        return sum(1 for r in found_ranks if r <= k) / total if total else 0.0

    def _dcg(values: Sequence[int], k: int) -> float:
        return sum(v / math.log2(i + 2) for i, v in enumerate(values[:k]))

    missed_by_dir: dict[str, int] = {}
    for e in per_file:
        if e["rank"] is None:
            key = e["file"].split("/")[0] if "/" in e["file"] else "."
            missed_by_dir[key] = missed_by_dir.get(key, 0) + 1
    ideal = sorted(gains + list(missed_by_dir.values()), reverse=True)
    ndcg: dict[str, float] = {}
    for k in ks:
        idcg = _dcg(ideal, k)
        ndcg[f"ndcg@{k}"] = round(_dcg(gains, k) / idcg, 4) if idcg > 0 else 0.0
    return {
        "ground_truth_files": total,
        "slices_emitted": len(roots),
        "recall": {f"recall@{k}": round(_recall_at(k), 4) for k in ks},
        "ndcg": ndcg,
        "mrr": round(1.0 / found_ranks[0], 4) if found_ranks else 0.0,
        "coverage_ceiling": round(len(found_ranks) / total, 4) if total else 0.0,
        "per_file": per_file,
    }


# ---------------------------------------------------------------------------
# Stage metric helpers (dedupe partition / precision None on zero merges)
# ---------------------------------------------------------------------------


def score_dedup_partition(
    predicted: Mapping[int, int],
    truth: Mapping[int, int],
) -> dict[str, Any]:
    """Score predicted clusters by tp/fp/fn/tn; precision None when no merges."""

    tp = fp = fn = tn = 0
    ids = sorted(set(predicted) | set(truth))
    for i in ids:
        for j in ids:
            if j <= i:
                continue
            same_pred = predicted.get(i) == predicted.get(j) and i in predicted and j in predicted
            same_true = truth.get(i) == truth.get(j) and i in truth and j in truth
            if same_pred and same_true:
                tp += 1
            elif same_pred and not same_true:
                fp += 1
            elif not same_pred and same_true:
                fn += 1
            else:
                tn += 1
    precision = round(tp / (tp + fp), 4) if (tp + fp) else None
    recall = round(tp / (tp + fn), 4) if (tp + fn) else None
    f1 = (
        round(2 * precision * recall / (precision + recall), 4)
        if precision is not None and recall is not None and (precision + recall)
        else None
    )
    return {
        "tp": tp,
        "fn": fn,
        "fp": fp,
        "tn": tn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "false_merges": fp,
        "missed_merges": fn,
    }


@dataclass
class BenchmarkDataset:
    name: str
    cases: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"dataset_name": self.name, "cases": list(self.cases)}


def dataset_rows(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Tolerant row accessor for dataset formats (cases / findings / eval_cases)."""

    for key in ("cases", "findings", "eval_cases", "vulnerable_files"):
        rows = payload.get(key)
        if isinstance(rows, list):
            return [dict(r) for r in rows if isinstance(r, Mapping)]
    return []
