"""Remaining Artiphishell components + shared libs (R6).

Borrowed from ``aixcc-artiphishell``:

* ``code-swipe`` weighted risk scoring (C dangerous-function weights, Semgrep
  severity weights, diff baseline 20, test files forced to 0);
* ``grammaroomba`` coverage-status tags; ``grammar-guy`` XML change format;
* ``diffguy`` tri-state verdict and hunk/function overlap; ``sarifguy``
  pre-LLM FP filters and strict TP/FP enum;
* ``target-identifier`` file-set fingerprints + version regex;
  ``function-index-generator`` signature key; ``clang-indexer`` changed-set diff;
* ``benzene`` multi-sanitizer replay intersection (stable vs inconsistent);
* ``griller`` linker-error regex + terminal tool; ``syzgrammar-gen``
  propose->compile->feedback loop;
* ``patcherg`` Beta(1,1) smoothed score ``(k+1)/(n+2)`` + timing constants;
* ``submitter`` idempotent local ledger; ``patch-validation-testing``
  request/result shapes; ``configuration-splitter`` deduped cartesian product;
* ``analysis-graph`` nodes/edges -> union-find clustering (SQLite-shaped dicts);
* ``lspclient`` JSON-RPC framing; ``crs-telemetry`` attribute normalisation;
  ``permanence`` event taxonomy; ``crs-api`` endpoint list.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

# -- code-swipe weighted scoring ---------------------------------------------

C_DANGEROUS_FUNCTION_WEIGHTS: dict[str, float] = {
    "gets": 8.0,
    "strcpy": 8.0,
    "system": 8.0,
    "strcat": 4.0,
    "exec": 4.0,
    "free": 1.5,
    "fgets": 0.5,
    "memcpy": 0.1,
}
SEMGREP_SEVERITY_WEIGHTS: dict[str, float] = {
    "ERROR": 10.0,
    "WARNING": 5.0,
    "INFO": 2.0,
}
DIFF_BASELINE_WEIGHT = 20.0
SCANGUY_JAVA_VULN_WEIGHT = 4.0
SCANGUY_C_VULN_WEIGHT = 2.0
REACHABILITY_WEIGHT = 1.0


def score_code_block(
    filters: Sequence[Mapping[str, Any]], *, is_test: bool = False
) -> dict[str, Any]:
    """Sum filter weights; a test file is forced to priority 0."""

    total = sum(float(f.get("weight") or 0.0) for f in filters)
    if is_test:
        total = 0.0
    return {
        "priority_score": round(total, 4),
        "weights": {
            str(f.get("name") or i): float(f.get("weight") or 0.0)
            for i, f in enumerate(filters)
        },
    }


def rank_code_blocks(blocks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Sort by priority_score desc, drop <= 0, assign rank_index from 0."""

    scored = [
        {**dict(b), "priority_score": float(b.get("priority_score") or 0.0)}
        for b in blocks
        if float(b.get("priority_score") or 0.0) > 0.0
    ]
    scored.sort(key=lambda b: -b["priority_score"])
    for idx, item in enumerate(scored):
        item["rank_index"] = idx
    return scored


def semgrep_weight(severity: str, *, is_negative: bool = False) -> float:
    weight = SEMGREP_SEVERITY_WEIGHTS.get(str(severity or "").upper(), 0.0)
    return -weight if is_negative else weight


# -- grammaroomba / grammar-guy -----------------------------------------------

GRAMMAROOBA_STATUS_RE = re.compile(
    r"<coverage_status>\s*(.*?)\s*</coverage_status>", re.DOTALL
)
GRAMMAROOBA_TERMINAL = ("fully covered", "coverage maximized", "not improvable")
GRAMMAR_CHANGE_RE = re.compile(
    r"<change>\s*<type>(.*?)</type>\s*<line>\s*<start>(.*?)</start>\s*<end>(.*?)</end>\s*</line>\s*"
    r"<grammar>([\s\S]*?)</grammar>\s*</change>"
)
GRAMMAR_CHANGE_TYPES = ("add", "delete", "modify")
MAX_FORMAT_FIX_ATTEMPTS = 3


def grammar_status(text: str) -> dict[str, Any]:
    match = GRAMMAROOBA_STATUS_RE.search(text or "")
    if not match:
        return {"found": False, "terminal": False, "status": ""}
    status = match.group(1).strip().lower()
    return {"found": True, "terminal": status in GRAMMAROOBA_TERMINAL, "status": status}


def parse_grammar_changes(text: str) -> list[dict[str, Any]]:
    """Parse ``<grammar_report><change>...`` blocks (strict add/delete/modify)."""

    out: list[dict[str, Any]] = []
    for kind, start, end, grammar in GRAMMAR_CHANGE_RE.findall(text or ""):
        kind = kind.strip().lower()
        if kind not in GRAMMAR_CHANGE_TYPES:
            continue
        out.append(
            {
                "type": kind,
                "start": int(start),
                "end": int(end),
                "grammar": grammar.strip(),
            }
        )
    return out


def apply_grammar_changes(
    lines: Sequence[str], changes: Sequence[Mapping[str, Any]]
) -> list[str]:
    """Apply line-range grammar changes (1-based inclusive) from bottom to top."""

    result = list(lines)
    for change in sorted(changes, key=lambda c: int(c["start"]), reverse=True):
        start = max(1, int(change["start"])) - 1
        end = max(start, int(change["end"]))
        kind = str(change.get("type"))
        payload = str(change.get("grammar") or "").split("\n")
        if kind == "delete":
            del result[start:end]
        elif kind == "add":
            result[start:start] = payload
        else:  # modify
            result[start:end] = payload
    return result


# -- diffguy / sarifguy -------------------------------------------------------

DIFFGUY_MODES = ("function", "boundary", "file", "all")
DIFFGUY_TRI_STATE = ("Yes", "Maybe", "No")
DIFFGUY_MAX_FUNCTIONS_IN_FILE_DIFF = 1500
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def hunks_overlapping_range(diff_text: str, start: int, end: int) -> str:
    """Keep only diff hunks overlapping the given function line range."""

    lines = (diff_text or "").splitlines()
    header_lines: list[str] = []
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in lines:
        if _HUNK_RE.match(line):
            if current is not None:
                blocks.append(current)
            current = [line]
        elif current is None:
            header_lines.append(line)
        else:
            current.append(line)
    if current is not None:
        blocks.append(current)
    kept: list[str] = []
    for block in blocks:
        match = _HUNK_RE.match(block[0])
        if not match:
            continue
        new_start = int(match.group(3))
        new_len = int(match.group(4)) if match.group(4) is not None else 1
        new_end = new_start + max(0, new_len - 1)
        if not (new_end < start or end < new_start):
            kept.extend(block)
    if not kept:
        return ""
    return "\n".join(header_lines[-2:] + kept) if header_lines else "\n".join(kept)


def parse_tri_state(text: str) -> dict[str, Any]:
    """``Yes`` / ``Maybe`` / ``No`` (Yes only when very sure)."""

    body = (text or "").strip()
    match = re.search(r"\b(Yes|Maybe|No)\b", body)
    if not match:
        return {"verdict": "No", "found": False}
    return {"verdict": match.group(1), "found": True}


def sarif_precheck(document: Mapping[str, Any] | None) -> dict[str, Any]:
    """Pre-LLM FP filters: invalid shape, empty results, missing files."""

    if not isinstance(document, Mapping) or "runs" not in document:
        return {
            "ok": False,
            "verdict": "FP",
            "reason": "The SARIF report is not in a valid format.",
        }
    runs = document.get("runs")
    if not isinstance(runs, list) or not runs:
        return {
            "ok": False,
            "verdict": "FP",
            "reason": "The SARIF report has no results",
        }
    results = [
        r
        for run in runs
        if isinstance(run, Mapping)
        for r in (run.get("results") or [])
    ]
    if not results:
        return {
            "ok": False,
            "verdict": "FP",
            "reason": "The SARIF report has no results",
        }
    return {"ok": True, "verdict": "", "reason": "", "result_count": len(results)}


SARIF_TRIAGE_RULES: tuple[str, ...] = (
    "THE VERDICT MUST BE ONLY FP or TP",
    "DO NOT RECOMMEND FIXES OR WAY TO EXPLOIT THE VULNERABILITY",
    "If a tool returns an ERROR, DO NOT CALL IT AGAIN WITH THE SAME ARGUMENTS!",
)


def normalize_sarif_verdict(text: str) -> str:
    upper = (text or "").upper()
    if re.search(r"\bTP\b", upper):
        return "TP"
    return "FP"


# -- target-identifier / function-index / clang-indexer ------------------------

TARGET_FINGERPRINTS: dict[str, dict[str, Any]] = {
    "libpng": {
        "files": {"configure.ac", "png.c", "png.h", "libpng-config.in"},
        "version_regex": r"PNGLIB_MAJOR=(\d+)",
    },
    "libxml2": {"files": {"configure.ac", "xml.c", "xmlversion.h.in"}},
    "libwebp": {"files": {"configure.ac", "src", "sharpyuv"}},
    "pcre2": {"files": {"configure.ac", "src", "RunTest"}},
}


def identify_target(files: Iterable[str]) -> dict[str, Any]:
    """Match file-set fingerprints; first match wins."""

    names = set(files)
    for target, spec in TARGET_FINGERPRINTS.items():
        required = set(spec["files"])
        if required <= names:
            return {"matched": True, "target": target}
    return {"matched": False, "target": ""}


def function_signature_key(
    container: str, start_line: int, start_col: int, signature: str
) -> str:
    """``{path}:{start_line}:{start_col}::{signature}`` canonical key."""

    return f"{container}:{int(start_line)}:{int(start_col)}::{signature}"


def changed_index_functions(
    base_files: Mapping[str, Iterable[str]],
    head_files: Mapping[str, Iterable[str]],
    *,
    was_directly_compiled: Iterable[str] = (),
    base_build_failed: bool = False,
) -> list[str]:
    """changed = head - base per directory; skip directly-compiled when base failed."""

    direct = set(was_directly_compiled)
    out: list[str] = []
    for dirname in sorted(set(base_files) & set(head_files)):
        changed = set(head_files[dirname]) - set(base_files[dirname])
        for item in sorted(changed):
            full = f"{dirname}/{item}"
            if base_build_failed and any(
                full == d or full.endswith("/" + d) or d.endswith("/" + item)
                for d in direct
            ):
                continue
            out.append(full)
    return out


# -- benzene / griller / syzgrammar-gen / patcherg ----------------------------


def replay_consistency(trigger_sets: Sequence[Iterable[str]]) -> dict[str, Any]:
    """Intersect triggered sanitizers across replays; stable vs inconsistent."""

    sets = [set(s) for s in trigger_sets]
    if not sets:
        return {"consistent": [], "inconsistent": [], "valid": False}
    consistent = set.intersection(*sets)
    all_san = set.union(*sets)
    return {
        "consistent": sorted(consistent),
        "inconsistent": sorted(all_san - consistent),
        "valid": bool(consistent),
    }


LINKER_ERROR_RE = re.compile(
    r"(?P<file>[^:]+):(?P<line>\d+): undefined reference to [`'](?P<func>[^'`]+)[`']"
)


def parse_linker_errors(build_output: str) -> list[str]:
    seen: list[str] = []
    for match in LINKER_ERROR_RE.finditer(build_output or ""):
        func = match.group("func")
        if func not in seen:
            seen.append(func)
    return seen


def feed_back_compile(
    compile_ok: bool, stderr: str, *, max_chars: int = 500
) -> dict[str, Any]:
    """Propose->compile->feedback loop payload; terminal on success."""

    if compile_ok:
        return {"done": True, "feedback": ""}
    return {"done": False, "feedback": (stderr or "")[:max_chars]}


def beta_prior_score(
    successes: int, trials: int, *, alpha: float = 1.0, beta: float = 1.0
) -> float:
    """Beta(1,1) smoothed rate ``(k + 1) / (n + 2)`` (0 when n <= 0)."""

    if trials <= 0:
        return 0.0
    return round((successes + alpha) / (trials + alpha + beta), 6)


PATCHERG_TIMEOUTS_MIN: dict[str, int] = {
    "good_patch_full": 60,
    "good_patch_delta": 30,
    "non_perfect": 45,
    "new_bucket_cutoff": 15,
}
PATCHERG_SLOWDOWN: dict[str, int] = {"full": 12, "delta": 6}
PATCHERG_MAX_IMPERFECT: dict[str, int] = {"full": 3, "delta": 2}
TOO_MANY_PATCHES_PER_BUCKETS = 3


def patch_score_from_cluster(mitigated: int, total: int) -> float:
    return beta_prior_score(mitigated, total)


# -- submitter / patch-validation-testing / configuration-splitter -----------


class SubmissionLedger:
    """Local per-type submission ledger (idempotent; records timestamp)."""

    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}

    def is_submitted(self, submission_type: str, item_id: str) -> bool:
        return f"{submission_type}:{item_id}" in self.records

    def save_submission(
        self,
        submission_type: str,
        item_id: str,
        *,
        timestamp: float,
        status: str = "submitted",
    ) -> None:
        self.records[f"{submission_type}:{item_id}"] = {
            "type": submission_type,
            "id": item_id,
            "time_submitted": float(timestamp),
            "status": status,
        }

    def update_status(self, submission_type: str, item_id: str, status: str) -> bool:
        key = f"{submission_type}:{item_id}"
        if key not in self.records:
            return False
        self.records[key]["status"] = status
        return True


SUBMISSION_STATUSES = ("accepted", "passed", "failed", "inconclusive", "errored")
SUBMISSION_TYPES = ("vulns", "patches", "bundles", "sarifs")


def patch_verification_result(
    *, patch_id: str, sanitizer_id: str, triggered_sanitizers: Iterable[str]
) -> dict[str, Any]:
    triggered = set(triggered_sanitizers)
    return {
        "patch_id": patch_id,
        "still_crashing": sanitizer_id in triggered,
        "triggered": sorted(triggered),
    }


SUPPORTED_ARCHES = ("x86_64",)
SUPPORTED_SANITIZERS = ("address", "undefined", "memory", "thread")


def split_configurations(
    arches: Iterable[str] = SUPPORTED_ARCHES,
    sanitizers: Iterable[str] = SUPPORTED_SANITIZERS,
    *,
    harnesses: Iterable[str] = (),
) -> dict[str, Any]:
    """Deterministic arch x sanitizer cartesian product with content-hash dedupe."""

    configs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for arch in arches:
        for san in sanitizers:
            entry = {"arch": arch, "sanitizer": san}
            key = json.dumps(entry, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            configs.append(entry)
    harness_list = list(harnesses)
    if harness_list:
        configs = [{**c, "harness": h} for c in configs for h in harness_list]
    return {
        "num_build_configs": len(configs),
        "build_config_keys": [f"{c['arch']}:{c['sanitizer']}" for c in configs],
        "build_configurations": configs,
        "harness_infos": harness_list,
    }


# -- analysis-graph union-find -------------------------------------------------


class UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra

    def clusters(self) -> list[list[str]]:
        groups: dict[str, list[str]] = {}
        for node in self.parent:
            groups.setdefault(self.find(node), []).append(node)
        return sorted((sorted(v) for v in groups.values()), key=lambda g: g[0])


def cluster_crashes(
    *,
    dedup_tokens: Mapping[str, Iterable[str]],
    mitigated_pairs: Iterable[tuple[str, str]] = (),
) -> list[list[str]]:
    """Union PoVs sharing dedup tokens or connected by a patch mitigation edge."""

    uf = UnionFind()
    for pov, tokens in dedup_tokens.items():
        uf.find(pov)
        for token in tokens:
            uf.union(pov, f"token:{token}")
    for patch_id, pov in mitigated_pairs:
        uf.union(f"patch:{patch_id}", pov)
    return [
        sorted(x for x in group if not x.startswith(("token:", "patch:")))
        for group in uf.clusters()
    ]


# -- lspclient framing / crs-telemetry / permanence / crs-api -----------------


def lsp_content_length(body: str) -> bytes:
    raw = body.encode("utf-8")
    return f"Content-Length: {len(raw)}\r\n\r\n{body}".encode()


def parse_lsp_headers(raw: bytes) -> tuple[int, bytes] | None:
    marker = raw.find(b"\r\n\r\n")
    if marker < 0:
        return None
    header = raw[:marker].decode("ascii", errors="replace")
    match = re.search(r"Content-Length:\s*(\d+)", header, re.IGNORECASE)
    if not match:
        return None
    return int(match.group(1)), raw[marker + 4 :]


TELEMETRY_ATTR_KEYS = (
    "crs.action.category",
    "crs.action.name",
    "pdt.id",
    "pdt.replica_id",
    "pdt.task_name",
)


def normalize_telemetry_attrs(attrs: Mapping[str, Any]) -> dict[str, Any]:
    """dict -> JSON string, non-string -> str (keeps exporters from failing)."""

    out: dict[str, Any] = {}
    for key, value in attrs.items():
        if isinstance(value, dict):
            out[key] = json.dumps(value, sort_keys=True)
        elif isinstance(value, str):
            out[key] = value
        else:
            out[key] = str(value)
    return out


PERMANENCE_EVENTS: tuple[str, ...] = (
    "seeds_reached",
    "grammar_reached",
    "deduplicated_pov_report",
    "poi_report",
    "successful_patch",
    "unsuccessful_patch_attempt",
    "upload_indexed_functions",
)

CRS_API_INBOUND: tuple[str, ...] = (
    "GET /status/",
    "DELETE /status/",
    "POST /v1/sarif/",
    "POST /v1/task/",
    "DELETE /v1/task/<task_id>/",
)
CRS_API_OUTBOUND: tuple[str, ...] = (
    "POST /v1/task/{task_id}/pov/",
    "GET /v1/task/{task_id}/pov/{pov_id}/",
    "POST /v1/task/{task_id}/patch/",
    "GET /v1/task/{task_id}/patch/{patch_id}/",
    "POST /v1/broadcast-sarif-assessment/{id}/",
    "POST /v1/submitted-sarif/",
)
CRS_API_STATUSES = ("accepted", "passed", "failed", "inconclusive")


def experiment_ledger_entry(
    event: str,
    *,
    payload: Mapping[str, Any] | None = None,
    timestamp: float | None = None,
) -> dict[str, Any]:
    """Local JSONL ledger entry replacing the remote permanence client."""

    if event not in PERMANENCE_EVENTS:
        raise ValueError(f"unknown permanence event {event!r}")
    import time

    return {
        "event": event,
        "ts": float(timestamp if timestamp is not None else time.time()),
        "payload": dict(payload or {}),
    }


def to_jsonl(entries: Iterable[Mapping[str, Any]]) -> str:
    return (
        "\n".join(
            json.dumps(dict(e), ensure_ascii=False, sort_keys=True) for e in entries
        )
        + "\n"
    )
