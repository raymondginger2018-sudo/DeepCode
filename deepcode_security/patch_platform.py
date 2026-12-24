"""Crete patch-agent framework + crs-sarif matching loop (Atlantis crs-patch).

Borrowed from ``aixcc-atlantis/example-crs-webservice/{crs-patch,crs-sarif}``:

* ``DiffAction`` variants with a scoring table (sound 4 ... head -2), tie
  random choice, and ``choose_best``;
* ``Crete.run`` layout: per-agent action queues + a round-robin scheduler with
  early exit on ``sound`` and time/cost tracking; a DefaultReflector that maps
  only failed variants to prompt text;
* the DefaultEvaluator state machine: apply -> build -> pov -> tests, where
  each failure yields a typed variant (and restores the environment);
* the Line-range XML patch protocol (``<original_code>`` +
  ``<code_lines_to_replace>path:start-end</code_lines_to_replace>`` +
  ``<patched_code>``) with a 3-line context check;
* PatchChecker ordering and exit codes; PatchManager pool that blocks a PoV
  already fixed by another patch; Submitter status/convergence;
* crs-sarif: reachability-confidence result shapes, matched/unmatched
  assessment, coverage-hash polling parameters, and SARIF request keys.
"""

from __future__ import annotations

import hashlib
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# -- actions (crete/atoms/action.py) -----------------------------------------

ACTION_SCORES: dict[str, int] = {
    "sound": 4,
    "vulnerable": 3,
    "compilable": 3,
    "uncompilable": 2,
    "wrong": 1,
    "no_patch": 0,
    "unknown_error": -1,
    "head": -2,
}
SNIPPET_ACTION_VARIANTS = (
    "vulnerable",
    "compilable",
    "uncompilable",
    "wrong",
)
RESULT_VARIANTS = (
    "sound",
    "vulnerable",
    "compilable",
    "uncompilable",
    "wrong",
    "internal_tests_failure",
)


def make_action(variant: str, *, diff: str = "", stdout: str = "", stderr: str = "", error: str = "") -> dict[str, Any]:
    if variant not in ACTION_SCORES:
        raise ValueError(f"unknown action variant {variant!r}")
    return {
        "variant": variant,
        "diff": diff,
        "stdout": stdout,
        "stderr": stderr,
        "error": error,
    }


def choose_best_action(actions: Sequence[Mapping[str, Any]], *, rng: random.Random | None = None) -> dict[str, Any] | None:
    """Highest-scoring action; ties pick randomly."""

    known = [a for a in actions if str(a.get("variant")) in ACTION_SCORES]
    if not known:
        return None
    best_score = max(ACTION_SCORES[str(a.get("variant"))] for a in known)
    top = [dict(a) for a in known if ACTION_SCORES[str(a.get("variant"))] == best_score]
    if len(top) == 1:
        return top[0]
    chooser = rng or random
    return chooser.choice(top)


# -- evaluator state machine (framework/evaluator/services/default) ----------

EVALUATOR_STAGES = ("apply", "build", "pov", "tests")


def evaluate_patch_stages(
    *,
    apply: Any = None,
    build: Any = None,
    run_pov: Any = None,
    run_tests: Any = None,
) -> dict[str, Any]:
    """Apply -> build -> pov -> tests; first failure maps to a typed variant.

    Each callback returns True (passed) / False (failed) or raises
    ``PatchStageError`` carrying a variant name.
    """

    stage_list = (
        ("apply", apply, "wrong"),
        ("build", build, "uncompilable"),
        ("pov", run_pov, "vulnerable"),
        ("tests", run_tests, "compilable"),
    )
    stage_results: dict[str, str] = {}
    for name, fn, failed_variant in stage_list:
        if fn is None:
            stage_results[name] = "skipped"
            continue
        try:
            ok = bool(fn())
        except PatchStageError as exc:
            stage_results[name] = f"error:{exc.variant}"
            return {
                "variant": exc.variant,
                "stage": name,
                "stages": stage_results,
                "message": str(exc),
            }
        except Exception as exc:  # noqa: BLE001 - generic error -> unknown_error
            stage_results[name] = "error:unknown_error"
            return {
                "variant": "unknown_error",
                "stage": name,
                "stages": stage_results,
                "message": str(exc),
            }
        if not ok:
            stage_results[name] = "failed"
            return {
                "variant": failed_variant,
                "stage": name,
                "stages": stage_results,
                "message": f"{name} failed",
            }
        stage_results[name] = "passed"
    return {"variant": "sound", "stage": "", "stages": stage_results, "message": "all stages passed"}


class PatchStageError(Exception):
    def __init__(self, variant: str, message: str = "") -> None:
        super().__init__(message or variant)
        self.variant = variant


# -- reflector (failure -> prompt text) --------------------------------------

REFLECTOR_MESSAGES: dict[str, str] = {
    "vulnerable": "Your previous code is vulnerable.",
    "compilable": "Your previous code is not functional.",
    "uncompilable": "Your previous code is not compilable.",
    "wrong": "Your previous patch is not a valid format.",
}
REFLECTOR_SYSTEM = (
    "You are an experienced programmer... advise how to write a proper patch. "
    "Do not provide the patch itself."
)


def reflect_last_action(actions: Sequence[Mapping[str, Any]]) -> str | None:
    """Only the last failed action becomes reflection text (memory-light)."""

    if not actions:
        return None
    last = actions[-1]
    variant = str(last.get("variant") or "")
    if variant not in REFLECTOR_MESSAGES:
        return None
    return (
        f"- Cause of failure: {REFLECTOR_MESSAGES[variant]}\n"
        f"- Diff: ```diff\n{last.get('diff', '')}```\n"
        f"- Stdout: {last.get('stdout', '')}\n- Stderr: {last.get('stderr', '')}"
    )


# -- schedule + early exit ---------------------------------------------------


def schedule_round_robin(
    agents: Sequence[str],
    *,
    max_rounds: int = 1,
    early_exit: bool = True,
    last_variant: str | None = None,
    deadline_ms: float | None = None,
    now_ms: float | None = None,
    cost: float | None = None,
    cost_limit: float | None = None,
) -> dict[str, Any]:
    """Produce the agent order for ``create``: early exit on sound, resource cap."""

    order = list(agents) * max(1, int(max_rounds))
    exhausted = False
    if deadline_ms is not None and now_ms is not None and now_ms >= deadline_ms:
        exhausted = True
    if cost_limit is not None and cost is not None and cost >= cost_limit:
        exhausted = True
    early_stop = bool(early_exit and last_variant == "sound")
    return {
        "agents": [] if (exhausted or early_stop) else order,
        "early_exit": early_stop,
        "resource_exhausted": exhausted,
    }


# -- line-range XML patch protocol -------------------------------------------

_ORIGINAL_RE = re.compile(r"<original_code>(.*?)</original_code>", re.DOTALL)
_LINES_RE = re.compile(r"<code_lines_to_replace>(.*?)</code_lines_to_replace>", re.DOTALL)
_PATCHED_RE = re.compile(r"<patched_code>(.*?)</patched_code>", re.DOTALL)
N_CHECK_LINES = 3

# Vincent-style bracketed patch segments ([PATCH:`file`:start-end] ... [/PATCH])
_PATCH_SEGMENT_RE = re.compile(
    r"\[PATCH:`(?P<file>[^`]+)`:(?P<start>\d+)-(?P<end>\d+)\]\s*(?P<code>.*?)\s*\[/PATCH\]",
    re.DOTALL,
)


@dataclass
class LinePatch:
    file: str
    start: int
    end: int
    original: str
    patched: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "start": self.start,
            "end": self.end,
            "original": self.original,
            "patched": self.patched,
        }


def parse_line_range_patch(text: str) -> dict[str, Any]:
    """Parse the Multi-Retrieval XML patch block (or Vincent bracketed form)."""

    orig = _ORIGINAL_RE.search(text or "")
    loc = _LINES_RE.search(text or "")
    patched = _PATCHED_RE.search(text or "")
    if orig and loc and patched:
        loc_text = loc.group(1).strip().strip("`")
        m = re.match(r"(.+?):(\d+)-(\d+)$", loc_text)
        if not m:
            return {"ok": False, "error": f"code_lines_to_replace must be path:start-end, got {loc_text!r}"}
        return {
            "ok": True,
            "patch": LinePatch(
                file=m.group(1).strip(),
                start=int(m.group(2)),
                end=int(m.group(3)),
                original=orig.group(1),
                patched=patched.group(1),
            ).to_dict(),
        }
    seg = _PATCH_SEGMENT_RE.search(text or "")
    if seg:
        return {
            "ok": True,
            "patch": LinePatch(
                file=seg.group("file"),
                start=int(seg.group("start")),
                end=int(seg.group("end")),
                original="",
                patched=seg.group("code"),
            ).to_dict(),
        }
    return {"ok": False, "error": "no <patched_code> block found"}


def verify_line_context(patch: Mapping[str, Any], source_lines: Sequence[str], *, check_lines: int = N_CHECK_LINES) -> dict[str, Any]:
    """Check the (start..end) original code matches ``check_lines`` context lines."""

    start, end = int(patch["start"]), int(patch["end"])
    original = str(patch.get("original") or "")
    if not original:
        return {"ok": True, "reason": "no original block provided"}
    orig_lines = [ln for ln in original.splitlines()]
    expected = [ln.rstrip() for ln in source_lines[max(0, start - 1) : end]]
    if len(expected) != len(orig_lines):
        return {"ok": False, "reason": "line count mismatch"}
    mismatches = sum(1 for a, b in zip(orig_lines, expected) if a.strip() != b.strip())
    window = orig_lines[:check_lines]
    ok = mismatches == 0
    return {
        "ok": ok,
        "mismatches": mismatches,
        "checked_lines": len(window),
        "reason": "ok" if ok else "context mismatch",
    }


# -- patch checker + pool + submitter ---------------------------------------

CHECK_EXIT_SUCCESS = 0
CHECK_EXIT_ERROR = 201
CHECK_EXIT_FAILURE = 202
CHECK_STAGES = ("restore", "apply", "build", "pov", "tests")
BUILD_IMAGE_MAX_RETRIES = 100


def check_patch_ladder(
    *,
    restore: bool = True,
    applicable: bool | None = None,
    buildable: bool | None = None,
    pov_ok: bool | None = None,
    tests_ok: bool | None = None,
    run_tests: bool = False,
) -> dict[str, Any]:
    """Ordered checker: restore -> apply -> build -> pov -> (optional) tests."""

    stages: dict[str, bool] = {"restore": bool(restore)}
    if applicable is None or buildable is None or pov_ok is None:
        return {"ok": False, "exit_code": CHECK_EXIT_ERROR, "stages": stages, "reason": "missing inputs"}
    stages["apply"] = bool(applicable)
    if not applicable:
        return {"ok": False, "exit_code": CHECK_EXIT_FAILURE, "stages": stages, "reason": "patch not applicable"}
    stages["build"] = bool(buildable)
    if not buildable:
        return {"ok": False, "exit_code": CHECK_EXIT_FAILURE, "stages": stages, "reason": "build failed"}
    stages["pov"] = bool(pov_ok)
    if not pov_ok:
        return {"ok": False, "exit_code": CHECK_EXIT_FAILURE, "stages": stages, "reason": "pov still reproduces"}
    if run_tests:
        stages["tests"] = bool(tests_ok)
        if not tests_ok:
            return {"ok": False, "exit_code": CHECK_EXIT_FAILURE, "stages": stages, "reason": "tests failed"}
    else:
        stages["tests"] = True  # skipped, mirroring upstream default
    return {"ok": True, "exit_code": CHECK_EXIT_SUCCESS, "stages": stages, "reason": "ok"}


SUBMISSION_ACCEPTED = "accepted"
SUBMISSION_PASSED = "passed"
SUBMISSION_FAILED = "failed"
SUBMISSION_DEADLINE_EXCEEDED = "deadline_exceeded"
SUBMISSION_ERRORED = "errored"
SUBMISSION_DUPLICATED = "duplicated"
SUBMISSION_STATUSES = (
    SUBMISSION_ACCEPTED,
    SUBMISSION_PASSED,
    SUBMISSION_FAILED,
    SUBMISSION_DEADLINE_EXCEEDED,
    SUBMISSION_ERRORED,
    SUBMISSION_DUPLICATED,
)
SUBMIT_POLL_SECONDS = 3


class PatchPool:
    """Global patch pool: a PoV blocked if another patch already fixed it."""

    def __init__(self) -> None:
        self.patches: dict[str, dict[str, Any]] = {}  # pov_id -> patch record

    def is_pov_blocked(self, pov_id: str) -> bool:
        return any(rec.get("pov_id") != pov_id for rec in self.patches.values())

    def add_patch(self, pov_id: str, record: Mapping[str, Any]) -> list[str]:
        """Store a patch and report which previous PoVs this patch also fixes."""

        patched_again = [
            str(rec["pov_id"])
            for rec in self.patches.values()
            if rec.get("fixed_by_new", True) and rec.get("pov_id") != pov_id
        ]
        self.patches[str(pov_id)] = {"pov_id": str(pov_id), **dict(record)}
        return patched_again

    def remove_patch(self, pov_id: str, status: str) -> bool:
        """Only a ``failed`` submission removes its patch from the pool."""

        if status != SUBMISSION_FAILED:
            return False
        return self.patches.pop(str(pov_id), None) is not None


def submission_terminal(status: str) -> bool:
    """``accepted`` is not terminal: the submitter keeps polling."""

    return str(status) in SUBMISSION_STATUSES and status != SUBMISSION_ACCEPTED


# -- crs-sarif ---------------------------------------------------------------

SARIF_ASSESSMENT_CORRECT = "correct"
SARIF_ASSESSMENT_INCORRECT = "incorrect"
SARIF_NEXT_MATCHING = "MATCHING"
SARIF_NEXT_RETRIEVE = "RETRIEVE"
SARIF_NEXT_MATCHED = "MATCHED"
NO_POV_SARIF_MATCH_THRESHOLD = 0.18
NO_PATCH_SARIF_MATCH_THRESHOLD = 0.10
CALLGRAPH_UPDATE_INTERVAL_S = 60 * 3
COVERAGE_POLL_SLEEP_S = 10
COVERAGE_POLL_MAX = 90
SARIF_ENTITY_PREFIXES: dict[str, str] = {
    "pov_match": "pov-match-request-",
    "sarif_match": "sarif-match-request-",
    "patch_match": "patch-match-request-",
    "analysis": "sarif-analysis-result-",
    "pov_sarif_match": "pov-sarif-match-request-",
    "pov_patch_sarif_match": "pov-patch-sarif-match-request-",
}


def sarif_request_key(kind: str, *parts: str) -> str:
    prefix = SARIF_ENTITY_PREFIXES.get(kind)
    if prefix is None:
        raise ValueError(f"unknown sarif entity kind {kind!r}")
    return prefix + "-".join(str(p) for p in parts)


def sarif_match_action(action: str) -> dict[str, Any]:
    """Route ``next_action`` to the matcher state machine's next node."""

    value = str(action or "")
    if value == SARIF_NEXT_MATCHED:
        return {"next": "END", "assessment": SARIF_ASSESSMENT_CORRECT}
    if value == SARIF_NEXT_RETRIEVE:
        return {"next": "retriever"}
    if value == SARIF_NEXT_MATCHING:
        return {"next": "matching"}
    return {"next": "END", "assessment": SARIF_ASSESSMENT_INCORRECT}


def reachability_confidence(harnesses: Sequence[str], strong: bool) -> str:
    if not harnesses:
        return "NONE"
    return "HIGH" if strong else "LOW"


def coverage_poll_plan() -> dict[str, int]:
    return {"sleep_seconds": COVERAGE_POLL_SLEEP_S, "max_attempts": COVERAGE_POLL_MAX}


def content_hash(data: bytes) -> str:
    """Content-addressed corpus naming entry point (replaces external engine)."""

    from deepcode_security.witness_ledger import content_hash as _shared_hash

    return _shared_hash(data)


def coverage_request_path(fuzzer: str, corpus_hash: str, *, root: str = "") -> dict[str, str]:
    base = root.rstrip("/")
    return {
        "request": f"{base}/request/{fuzzer}/{corpus_hash}",
        "result": f"{base}/coverage/{fuzzer}/{corpus_hash}.cov",
    }


@dataclass
class CreteRun:
    """Per-agent action queues + global choose_best (Crete.run layout)."""

    agents: tuple[str, ...] = ("primary",)
    max_rounds: int = 1
    early_exit: bool = True
    actions_by_agent: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def record(self, agent: str, action: Mapping[str, Any]) -> None:
        self.actions_by_agent.setdefault(agent, []).append(dict(action))

    def all_actions(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for queue in self.actions_by_agent.values():
            out.extend(queue)
        return out

    def best(self, *, rng: random.Random | None = None) -> dict[str, Any] | None:
        return choose_best_action(self.all_actions(), rng=rng)


def format_reflection_for_next_round(actions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    text = reflect_last_action(actions)
    return {"reflection": text, "has_reflection": text is not None}


def jsonify_bytes_fields(record: Mapping[str, Any]) -> dict[str, Any]:
    """Base64 for byte fields at the JSON boundary; keep bytes in memory."""

    import base64

    out: dict[str, Any] = {}
    for key, value in record.items():
        if isinstance(value, (bytes, bytearray)):
            out[key] = base64.b64encode(bytes(value)).decode("ascii")
        elif isinstance(value, list):
            out[key] = [jsonify_bytes_fields(v) if isinstance(v, Mapping) else v for v in value]
        elif isinstance(value, Mapping):
            out[key] = jsonify_bytes_fields(value)
        else:
            out[key] = value
    return out
