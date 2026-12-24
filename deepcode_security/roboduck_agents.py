"""RoboDuck ``crs/agents`` + ``crs/app`` runtime mechanisms.

Borrowed from ``aixcc-roboduck-theori/crs``:

* agent loop defaults (`DEFAULT_TEMP=0.7`, priority LOWEST, compressible) and
  model fallback via ``model_idx``; context compression that keeps the first
  two messages and the last 2/3 aligned to an assistant turn;
* tool-result protocol: JSON-decode error text, ``NOT DEFINED`` with the
  available tool list, cancellation message, and an oversized-result
  replacement payload;
* XMLAgent: clean-tag-first extraction plus the closing tag guidance;
* triage/critique budgets (30 -> 10 -> 1 iterations with escalating prompts);
* BranchFlipper constants (20-minute delay, 0.6 score gate, 100 flips/task)
  and the static-reachability pre-check;
* decoder/encoder "verify before terminate" gates (parsed+debugged, >=10
  qualifying queries); PoV producer "unconfirmed success = failure";
* patch hooks: refuse harness edits; every 4th failure injects a rethink;
* WorkDesc table (limit/timeout/attempts) + work-type list + key constants;
  spend limiter (reserve/deposit + true-up) and the quantile gate;
* products DB schema + bundle/submission rules; download sha256 check with
  exponential backoff; constant-time secret comparison.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets as _secrets
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# -- agent loop defaults (agents/agent.py) -----------------------------------

DEFAULT_TEMP = 0.7
DEFAULT_MAX_ITERS = 30
DEFAULT_RUN_MAX_ITERS = 40
MAX_TOOL_CALL_RESULT_LENGTH = (
    40 * 1024
)  # same value as deepcode_security.prompt_guards; kept local for the agent protocol
CONTEXT_COMPRESSION_NOTE = (
    "[some messages were removed due to context size constraints]"
)
TOO_LARGE_MESSAGE = {
    "error": "Tool call output was too large to return. Please try another approach."
}
NO_ASSISTANT_MESSAGE = "Not enough messages to preserve an assistant message"
JSON_DECODE_ERROR = "ERROR: failed to decode tool arguments as proper JSON"
CANCELLED_MESSAGE = "Tool call was canceled by admin request"
XML_TAG_GUIDANCE = (
    "ALWAYS put your explanations and thoughts BEFORE the XML tags. "
    "The XML tags should be the last thing that you output. "
    "Do not stop calling tools until you are finished with your task."
)


def tool_error_message(
    kind: str, detail: str = "", *, available: Sequence[str] = ()
) -> str:
    if kind == "json":
        return JSON_DECODE_ERROR
    if kind == "undefined":
        names = ",".join(available)
        return f"ERROR: {detail} NOT DEFINED. Available tools: {names}"
    if kind == "cancelled":
        return CANCELLED_MESSAGE
    return f"ERROR: {detail}"


def cap_tool_result(result: Any) -> Any:
    """Replace an oversized tool result with the fixed error payload."""

    text = result if isinstance(result, str) else str(result)
    if len(text) > MAX_TOOL_CALL_RESULT_LENGTH:
        return dict(TOO_LARGE_MESSAGE)
    return result


def compress_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Keep first 2 messages + last 2/3, aligned so the slice starts at assistant."""

    msgs = [dict(m) for m in messages]
    if len(msgs) <= 4:
        return msgs
    tail = msgs[(2 * len(msgs)) // 3 :]
    while tail and tail[0].get("role") != "assistant":
        tail.pop(0)
    if not tail:
        raise ValueError(NO_ASSISTANT_MESSAGE)
    return msgs[:2] + [{"role": "user", "content": CONTEXT_COMPRESSION_NOTE}] + tail


def next_model_index(current_idx: int, model_count: int) -> int | None:
    """Fallback: advance model_idx; None means exhausted."""

    nxt = int(current_idx) + 1
    return nxt if nxt < max(1, int(model_count)) else None


# -- XMLAgent ----------------------------------------------------------------


def parse_xml_fields(text: str, fields: Mapping[str, Any]) -> dict[str, str]:
    """Extract ``<field>…</field>`` blocks; clean-tag form preferred."""

    out: dict[str, str] = {}
    body = text or ""
    for name in fields:
        clean = re.findall(
            rf"^\s*<{re.escape(name)}>\s*\n(.*?)\n\s*</{re.escape(name)}>\s*$",
            body,
            re.DOTALL | re.MULTILINE,
        )
        if clean:
            out[name] = clean[-1].strip()
            continue
        loose = re.findall(
            rf"<{re.escape(name)}>(.*?)</{re.escape(name)}>", body, re.DOTALL
        )
        if loose:
            out[name] = loose[-1].strip()
    return out


def xml_agent_result(
    content: str | None, *, has_tool_calls: bool, fields: Mapping[str, Any]
) -> dict[str, Any] | None:
    """None (tool calls present) / guidance string / parsed fields dict."""

    if has_tool_calls:
        return None
    if content is None:
        return {"guidance": XML_TAG_GUIDANCE}
    parsed = parse_xml_fields(content, fields)
    if not parsed:
        return {"guidance": XML_TAG_GUIDANCE}
    return {"fields": parsed}


# -- triage / critique budgets -----------------------------------------------

TRIAGE_RETRY_PROMPT = (
    "Make no more than 5 more tool calls before giving your final answer."
)
TRIAGE_HARD_STOP_PROMPT = (
    "Disregard your current thought process. This session is ending; "
    "give your final answer now."
)
VULN_SCORE_QUANTILE = 0.80  # mirrors core.code_model_eval.VULN_SCORE_QUANTILE
GLOBAL_SCORE_THRESHOLD = 0.1  # mirrors core.code_model_eval.GLOBAL_SCORE_THRESHOLD
MAX_BRANCH_FLIP_PER_TASK = 100
BRANCH_FLIP_DELAY = 20 * 60
BRANCH_FLIP_SCORE = 0.6
MAX_POV_LENGTH = 2_097_152  # mirrors core.code_intel_modules.MAX_POV_LENGTH
MAX_PATCH_LENGTH = 2_097_152

_DEDUPE_NEW = "new vulnerability, different from any others in this list"


def triage_budget_plan() -> list[dict[str, Any]]:
    """Three-stage budgeted termination: 30 iters, nudge + 10, hard-stop + 1."""

    return [
        {"max_iters": 30, "prompt": None},
        {"max_iters": 10, "prompt": TRIAGE_RETRY_PROMPT},
        {"max_iters": 1, "prompt": TRIAGE_HARD_STOP_PROMPT},
    ]


def dedupe_options(vulns: Sequence[str]) -> dict[int, str]:
    """LLM classifier options: numbered vulns + the ``NEW`` sentinel."""

    if len(vulns) + 1 > 1000:
        raise ValueError("dedupe options exceed 1000 (token boundary)")
    options = {idx: desc for idx, desc in enumerate(vulns)}
    options[len(vulns)] = _DEDUPE_NEW
    return options


def normalize_probabilities(weights: Mapping[str, float]) -> dict[str, float]:
    total = sum(float(w) for w in weights.values())
    if total <= 0:
        return {k: 0.0 for k in weights}
    return {k: float(v) / total for k, v in weights.items()}


def dedupe_decision(
    probabilities: Mapping[str, float], *, new_key: str | None = None
) -> dict[str, Any]:
    """``(-1, prob)`` when NEW wins; otherwise the winning existing index."""

    if not probabilities:
        return {"duplicate_of": None, "probability": 0.0, "new": True}
    best_key = max(probabilities, key=lambda k: float(probabilities[k]))
    is_new = (new_key is not None and str(best_key) == str(new_key)) or str(
        best_key
    ).lower() in ("new", "-1")
    idx = -1 if is_new else int(best_key)
    return {
        "duplicate_of": None if is_new else idx,
        "probability": round(float(probabilities[best_key]), 6),
        "new": is_new,
    }


# -- BranchFlipper -----------------------------------------------------------


def branch_flip_decision(
    *,
    classifier_prob: float,
    statically_reachable: bool,
    flips_used: int,
    age_seconds: float = BRANCH_FLIP_DELAY,
) -> dict[str, Any]:
    """Delay, static-reachability pre-check, score gate, per-task cap."""

    if statically_reachable:
        return {"proceed": False, "reason": "already statically reachable"}
    if flips_used >= MAX_BRANCH_FLIP_PER_TASK:
        return {"proceed": False, "reason": "branch flip cap reached"}
    if age_seconds < BRANCH_FLIP_DELAY:
        return {
            "proceed": False,
            "wait": BRANCH_FLIP_DELAY - age_seconds,
            "reason": "delay",
        }
    if classifier_prob <= BRANCH_FLIP_SCORE:
        return {"proceed": False, "reason": "classifier says unlikely"}
    return {"proceed": True, "reason": "ok"}


def branch_flip_priority(frontier_score: float) -> float:
    """``(1 - 1/max(1, score)) * LOW`` -> normalized in [0, 1)."""

    score = max(1.0, float(frontier_score))
    return round(1.0 - 1.0 / score, 6)


# -- decoder/encoder/PoV/patch gates ----------------------------------------


def decoder_may_terminate(*, parsed: bool, debugged: bool) -> bool:
    return bool(parsed and debugged)


DECODER_TERMINATE_REFUSAL = (
    "You may not return a result until you have successfully parsed the corpus "
    "and confirmed its correctness using the debugger."
)
SUFFICIENT_QUALIFYING_QUERIES = 10


def encoder_may_terminate(*, qualifying_queries: int, decoder_tested: bool) -> bool:
    return qualifying_queries >= SUFFICIENT_QUALIFYING_QUERIES and bool(decoder_tested)


def pov_outcome(*, success: bool, confirmed: bool, target: str = "") -> dict[str, Any]:
    """Unconfirmed success becomes a failure (mistakenly thought it succeeded)."""

    if success and not confirmed:
        return {
            "success": False,
            "failure_reason": "the agent mistakenly thought it succeeded",
            "target": target,
        }
    return {
        "success": bool(success and confirmed),
        "failure_reason": "",
        "target": target,
    }


PATCH_FUNC_FAILURE = (
    "The PoVs no longer triggered a sanitizer, but the functionality tests failed"
)
PATCH_SEC_FAILURE = "A PoV still triggered a sanitizer"
HARNESS_EDIT_REFUSAL = "Patching fuzzer harness files is prohibited."
PATCH_RETHINK_PROMPT = (
    "Try to come up with 3 ideas to patch, and then choose the one that seems the best."
)
PATCH_RETHINK_EVERY = 4


def sanity_check_patch_path(
    path: str, *, harness_files: Sequence[str] = ()
) -> dict[str, Any]:
    """Pre-tool hook: refuse harness/fuzzer-source edits."""

    norm = str(path or "").replace("\\", "/")
    if norm in {h.replace("\\", "/") for h in harness_files}:
        return {"ok": False, "reason": HARNESS_EDIT_REFUSAL}
    if re.search(r"(fuzz(er)?[_\-]?(target|harness)|LLVMFuzzer)", norm, re.IGNORECASE):
        return {"ok": False, "reason": HARNESS_EDIT_REFUSAL}
    return {"ok": True, "reason": ""}


def patch_failure_nudge(failure_count: int) -> str | None:
    if failure_count > 0 and failure_count % PATCH_RETHINK_EVERY == 0:
        return PATCH_RETHINK_PROMPT
    return None


def dynamic_debug_terminate_prompt() -> str:
    return "YOU MUST USE THE 'terminate' TOOL to finish this task."


DEBUG_PRINT_PREFIX = "CRS_DEBUG"
MAX_DEBUG_PRINTS = 100
MAX_DEBUG_PRINT_LEN = 256


# -- work queue + budgets (app/app.py) ---------------------------------------

WORK_TYPES: tuple[str, ...] = (
    "LAUNCH_TASK",
    "LAUNCH_TASK_SCOPE",
    "LAUNCH_BUILDS",
    "LAUNCH_BGWORKERS",
    "LAUNCH_FUZZERS",
    "LAUNCH_INFER",
    "LAUNCH_AINALYSIS",
    "LAUNCH_AINALYSIS_M",
    "LAUNCH_SARIF",
    "ANALYZE_HARNESS",
    "GENERATE_ENCODER",
    "GENERATE_DECODER",
    "SCORE_VULN",
    "ANALYZE_DIFF",
    "ANALYZE_VULN",
    "PROCESS_COVERAGE",
    "TRIAGE_FUZZ_CRASH",
    "PRODUCE_POV",
    "PRODUCE_POV_HINT",
    "PATCH_VULN",
    "TRIAGE_POV",
    "PRE_FLIP_BRANCH",
    "FLIP_BRANCH",
    "BUNDLE_POV",
    "BUNDLE_PATCH",
    "BUNDLE_PATCH_NO_POV",
    "BUNDLE_SARIF",
    "SUBMIT_BUNDLE",
)

# WorkDesc(limit, timeout_s, attempts, batchsize)
WORK_DESCS: dict[str, dict[str, Any]] = {
    "LAUNCH_TASK": {"limit": 64},
    "LAUNCH_BUILDS": {"limit": 8},
    "LAUNCH_AINALYSIS": {"limit": 4},
    "ANALYZE_VULN": {"limit": 1000},
    "PRODUCE_POV": {"limit": 50, "timeout_s": 7200},
    "PATCH_VULN": {"limit": 32, "timeout_s": 7200, "attempts": 5},
    "BUNDLE_POV": {"limit": 15, "attempts": 10},
    "BUNDLE_PATCH": {"limit": 15, "attempts": 10},
    "SUBMIT_BUNDLE": {"limit": 200},
    "PRE_FLIP_BRANCH": {"limit": 2000},
    "FLIP_BRANCH": {"limit": 10, "attempts": 1},
    "PROCESS_COVERAGE": {"limit": 3000, "batchsize": 500},
    "TRIAGE_FUZZ_CRASH": {"limit": 500, "batchsize": 100},
}

TASKDB_POLL_PERIOD = 0.1
MAX_DECODER_SEEDS = 32
MAX_HARNESS_PRECOMPUTE = 32
DEFAULT_MAX_DECODERS = 8
DECODER_SEED_DELAY = 60
MAX_SEED_CHECKS = 20
PATCH_DELAY_ALLOWANCE = 120
PING_FAIL_DELAY = 20
EXTRA_POV_COUNT = 10
NO_POV_PATCH_DELAY = 45 * 60
UNVERIFIED_PATCH_RATIO = 2.0
SPEND_LIMITS: dict[str, dict[str, int]] = {
    "analyze_vuln": {"max": 666, "deposit": 1},
    "patch_vuln": {"max": 666, "deposit": 1},
    "produce_pov": {"max": 666, "deposit": 5},
    "triage_pov": {"max": 500, "deposit": 1},
}


class SpendLimiter:
    """Reserve a deposit before a call, true-up actual spend in a finalizer."""

    def __init__(self, limits: Mapping[str, Mapping[str, int]] | None = None) -> None:
        self.limits = dict(limits or SPEND_LIMITS)
        self.spend: Counter[str] = Counter()
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, var: str) -> asyncio.Lock:
        if var not in self._locks:
            self._locks[var] = asyncio.Lock()
        return self._locks[var]

    def can_afford(self, var: str) -> bool:
        rule = self.limits.get(var)
        if rule is None:
            return True
        return self.spend.get(var, 0) < int(rule["max"])

    async def reserve(self, var: str) -> dict[str, Any]:
        async with self._lock(var):
            rule = self.limits.get(var)
            if rule is None:
                return {"ok": True, "var": var, "deposit": 0}
            if self.spend.get(var, 0) >= int(rule["max"]):
                return {
                    "ok": False,
                    "error": f"spend limit exceeded: {var}",
                    "var": var,
                }
            deposit = int(rule["deposit"])
            self.spend[var] += deposit
            return {"ok": True, "var": var, "deposit": deposit}

    def settle(self, var: str, *, deposit: int, actual: float) -> None:
        """Refund deposit-actual (actual may exceed deposit -> extra charge)."""

        self.spend[var] += float(actual) - float(deposit)
        self.spend[var] = max(self.spend[var], 0)


# -- quantile gate ------------------------------------------------------------

SCORE_QUANTILE_D = (0.0, 0.5, 1.0, 0.5, 1.0)


class P2Gate:
    """Streaming P² quantile gate backed by ``core.code_model_eval.P2Quantile``."""

    def __init__(
        self, q: float = VULN_SCORE_QUANTILE, floor: float = GLOBAL_SCORE_THRESHOLD
    ) -> None:
        from core.code_model_eval import P2Quantile

        self.q = q
        self.floor = floor
        self._quantile = P2Quantile(q)
        self.count = 0

    def add(self, score: float) -> bool:
        value = float(score)
        self.count += 1
        threshold = self._quantile.add(value)
        return value >= threshold and value > self.floor

    def current_threshold(self) -> float:
        return self._quantile.current_threshold()


def analyze_priority(score: float) -> float:
    """Priority inversely proportional to score: ``(1 - score) * HIGH``."""

    return round((1.0 - max(0.0, min(1.0, float(score)))) * 1.0, 6)


# -- products DB schema + bundle rules ---------------------------------------

PRODUCTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_uuid TEXT, project_name TEXT, function TEXT, file TEXT,
    description TEXT, source TEXT, sarif_id TEXT, function_range TEXT
);
CREATE TABLE IF NOT EXISTS vulns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_uuid TEXT, project_name TEXT, function TEXT, file TEXT,
    description TEXT, conditions TEXT, report_id INTEGER REFERENCES reports(id),
    source TEXT, sarif_id TEXT, submission_id TEXT
);
CREATE TABLE IF NOT EXISTS povs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_uuid TEXT, project_name TEXT, harness_name TEXT, sanitizer TEXT,
    engine TEXT, output TEXT, dedup TEXT, stack TEXT,
    vuln_id INTEGER REFERENCES vulns(id),
    pov BLOB CHECK(length(pov) < 2097152), pov_python TEXT, submission_id TEXT
);
CREATE TABLE IF NOT EXISTS patches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_uuid TEXT, project_name TEXT, vuln_id INTEGER,
    diff TEXT CHECK(length(diff) < 2097152), artifacts TEXT, submission_id TEXT
);
CREATE TABLE IF NOT EXISTS patch_results (
    task_uuid TEXT, patch_id INTEGER, pov_id INTEGER, patched BOOLEAN,
    UNIQUE(patch_id, pov_id)
);
CREATE TABLE IF NOT EXISTS bundles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_uuid TEXT, vuln_id INTEGER, patch_id INTEGER, pov_id INTEGER,
    sarif_id TEXT, submission_id TEXT, UNIQUE(vuln_id), UNIQUE(patch_id)
);
CREATE TABLE IF NOT EXISTS submissions (
    id TEXT PRIMARY KEY, task_id TEXT, cls TEXT, status TEXT, json BLOB
);
CREATE TABLE IF NOT EXISTS decoders (id INTEGER PRIMARY KEY, cls TEXT, json BLOB);
CREATE TABLE IF NOT EXISTS encoders (
    id INTEGER PRIMARY KEY,
    encoder_python TEXT, harness_notes TEXT, decoder_type TEXT
);
"""

SUBMITTABLE_STATUSES = ("accepted", "passed")
SUBMISSION_FAILED = "failed"  # mirrors deepcode_security.patch_platform.SUBMISSION_FAILED
SUBMISSION_ERRORED = "errored"  # mirrors deepcode_security.patch_platform.SUBMISSION_ERRORED


def maybe_update_bundle(
    bundle: Mapping[str, Any],
    *,
    patch_status: str = "",
    pov_status: str = "",
    patch_patched_all: bool = True,
) -> dict[str, Any]:
    """Reconciler: failed patch/pov cleared; errored submission cleared; bad patch discarded."""

    out = dict(bundle)
    discarded_patch = False
    if not patch_patched_all:
        out["patch_id"] = None
        discarded_patch = True
    if patch_status == SUBMISSION_FAILED:
        out["patch_id"] = None
        out["bundled_failed_patches"] = int(out.get("bundled_failed_patches") or 0) + 1
    if pov_status == SUBMISSION_FAILED:
        out["pov_id"] = None
    if patch_status == SUBMISSION_ERRORED or pov_status == SUBMISSION_ERRORED:
        out["submission_id"] = None
    out["discarded_patch"] = discarded_patch
    return out


def bundle_ready(
    *, patch_submission: Any, pov_submission: Any, sarif_submission: Any
) -> bool:
    """Submit/update bundle once at least two artifacts are present."""

    return [patch_submission, pov_submission, sarif_submission].count(None) < 2


def submittable_clause() -> str:
    return (
        "LEFT JOIN submissions ON submission_id = submissions.id "
        "WHERE submissions.status IS NULL OR submissions.status IN ('accepted','passed')"
    )


def unverified_patch_ready(*, tested: int, failed: int, untested: int) -> bool:
    """Wait while too many untested patches relative to trusted ones."""

    return (int(tested) - int(failed)) * UNVERIFIED_PATCH_RATIO > int(untested)


# -- download integrity + auth ------------------------------------------------


def verify_download(digest_hex: str, expected_hex: str) -> bool:
    return hmac.compare_digest(str(digest_hex).lower(), str(expected_hex).lower())


def download_backoff_seconds(backoff: float, *, max_sleep: float = 60.0) -> float:
    return min(float(backoff) * 2, float(max_sleep))


def auth_token_valid(provided: str, expected: str) -> bool:
    """Constant-time comparison (``secrets.compare_digest``)."""

    return _secrets.compare_digest(str(provided), str(expected))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class WorkDesc:
    limit: int = 1
    timeout_s: float | None = None
    attempts: int = 1
    batchsize: int = 0
    silent: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "limit": self.limit,
            "timeout_s": self.timeout_s,
            "attempts": self.attempts,
            "batchsize": self.batchsize,
            "silent": self.silent,
        }


def work_desc(work_type: str) -> WorkDesc:
    spec = WORK_DESCS.get(work_type, {})
    return WorkDesc(**spec)


def vault_like_entry(entries: Mapping[str, Any], name: str) -> Any:
    return entries.get(name)


EXTERNAL_MODEL_FALLBACK = {
    "o4-mini": "high",
    "o3-mini": "high",
    "o1-mini": "high",
    "o1": "medium",
    "o3": "medium",
}
CLAUDE_THINKING_EFFORT = {"low": "low", "medium": "medium", "high": "high"}


def reasoning_effort_for_model(model_name: str) -> str | None:
    lowered = (model_name or "").lower()
    for key, effort in EXTERNAL_MODEL_FALLBACK.items():
        if key in lowered:
            return effort
    if "claude" in lowered and "thinking" in lowered:
        return "medium"
    return None
