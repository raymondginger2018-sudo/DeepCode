"""Buttercup ``seed-gen`` + ``program-model`` mechanisms.

Borrowed from ``aixcc-buttercup/seed-gen`` and ``aixcc-buttercup/program-model``:

* coverage-inverse softmax function selector (least-covered first, temperature
  on ``1 - covered/total``);
* task-mix policy with warm-up minimums (seed-init 3, vuln-discovery 1) and
  per-task counters keyed by canonical tuple;
* exact-string context cache for the seed-gen tool protocol (an identical
  call returns a short acknowledgement instead of resending source);
* crash-signature dedup token + bounded PoV loop (3 iterations, 2 MiB cap) and
  the recursion-limit formula for context/PoV steps;
* program-model query flags (1 symbol / 2 function / 3 class / 6 callers /
  7 callees), fuzzy ranking with ``difflib``, import-graph callee
  disambiguation with superset fallback.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import random
import re
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any

# -- seed-gen constants ------------------------------------------------------

TASK_SEED_INIT = "seed-init"
TASK_VULN_DISCOVERY = "vuln-discovery"
TASK_SEED_EXPLORE = "seed-explore"

TASK_MIX_FULL = {
    TASK_SEED_INIT: 0.05,
    TASK_VULN_DISCOVERY: 0.35,
    TASK_SEED_EXPLORE: 0.60,
}
TASK_MIX_DELTA = {
    TASK_SEED_INIT: 0.05,
    TASK_VULN_DISCOVERY: 0.45,
    TASK_SEED_EXPLORE: 0.50,
}
MIN_SEED_INIT_RUNS = 3
MIN_VULN_DISCOVERY_RUNS = 1

SEED_INIT_SEED_COUNT = 8
SEED_EXPLORE_SEED_COUNT = 8
MAX_CONTEXT_ITERATIONS = 4
MAX_CONTEXT_ITERATIONS_FULL = 8
MAX_CONTEXT_ITERATIONS_DELTA = 6
TARGET_FUNCTION_FUZZY_THRESHOLD = 50
FUZZY_DEFAULT = 80
MAX_TYPE_DEFS = 5
MAX_CALLERS_DEFAULT = 20
MAX_CALLS_IN_BATCH = 10

MAX_POV_ITERATIONS = 3
# One POV size cap for every round (R2 seed-gen / R4 fuzzing infra / R5 code-intel).
from deepcode_security.fuzzing_infra import MAX_POV_BYTES

MAX_CORPUS_SEED_BYTES = 64 * 1024
SARIF_PROBABILITY = 0.5
SLEEP_TIME_SECONDS = 5

SEEDGEN_TOOLS = (
    "get_function_definition",
    "get_type_definition",
    "batch_tool",
    "cat",
    "get_callers",
)


def fuzzy_ratio(a: str, b: str) -> float:
    """stdlib equivalent of rapidfuzz fuzz.ratio (0..100)."""

    return difflib.SequenceMatcher(None, a or "", b or "").ratio() * 100.0


# -- coverage-inverse softmax selector --------------------------------------


def function_probabilities(
    coverage: Mapping[str, Mapping[str, Any]],
    *,
    temperature: float = 1.0,
) -> dict[str, float]:
    """``p ∝ exp((1 - covered/total)/temperature)`` over partially covered fns."""

    candidates: dict[str, float] = {}
    partial: dict[str, float] = {}
    for name, info in coverage.items():
        total = int(info.get("total_lines") or 0)
        covered = int(info.get("covered_lines") or 0)
        if total <= 0:
            continue
        inverse = 1.0 - covered / total
        candidates[name] = inverse
        if covered < total:
            partial[name] = inverse
    chosen = partial or candidates
    if not chosen:
        return {}
    temp = max(1e-6, float(temperature))
    weights = {name: math.exp(inv / temp) for name, inv in chosen.items()}
    total_w = sum(weights.values())
    return {name: w / total_w for name, w in weights.items()}


def select_function(
    coverage: Mapping[str, Mapping[str, Any]],
    *,
    temperature: float = 1.0,
    rng: random.Random | None = None,
) -> str | None:
    probs = function_probabilities(coverage, temperature=temperature)
    if not probs:
        return None
    chooser = rng or random
    names = list(probs)
    return chooser.choices(names, weights=[probs[n] for n in names], k=1)[0]


# -- task mix + counters -----------------------------------------------------


class TaskCounterStore:
    """Tuple-keyed counters persisted in sqlite (canonical JSON key scope)."""

    def __init__(self, conn: sqlite3.Connection | None = None) -> None:
        self.conn = conn or sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS counters (scope TEXT NOT NULL, name TEXT NOT NULL, "
            "n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (scope, name))"
        )

    @staticmethod
    def scope_key(names: Sequence[str]) -> str:
        return json.dumps(list(names), ensure_ascii=False, sort_keys=True)

    def incr(self, names: Sequence[str], task_name: str) -> int:
        scope = self.scope_key(names)
        self.conn.execute(
            "INSERT INTO counters (scope, name, n) VALUES (?,?,1) "
            "ON CONFLICT(scope, name) DO UPDATE SET n = n + 1",
            (scope, task_name),
        )
        self.conn.commit()
        return self.get(names, task_name)

    def get(self, names: Sequence[str], task_name: str) -> int:
        row = self.conn.execute(
            "SELECT n FROM counters WHERE scope = ? AND name = ?",
            (self.scope_key(names), task_name),
        ).fetchone()
        return int(row[0]) if row else 0


def next_task_name(
    counts: Mapping[str, int],
    *,
    mode: str = "full",
    rng: random.Random | None = None,
) -> str:
    """Warm-up: seed-init until 3 runs, vuln-discovery until 1, then mix."""

    if counts.get(TASK_SEED_INIT, 0) < MIN_SEED_INIT_RUNS:
        return TASK_SEED_INIT
    if counts.get(TASK_VULN_DISCOVERY, 0) < MIN_VULN_DISCOVERY_RUNS:
        return TASK_VULN_DISCOVERY
    mix = TASK_MIX_DELTA if mode == "delta" else TASK_MIX_FULL
    names = list(mix)
    chooser = rng or random
    return chooser.choices(names, weights=[mix[n] for n in names], k=1)[0]


# -- seed-gen tool protocol + context cache ---------------------------------


def canonical_tool_call(name: str, argument: str) -> str:
    """Literal call key, e.g. ``get_function_definition("foo")``."""

    return f'{name}("{argument}")'


def clean_func_name(raw: str) -> str:
    name = str(raw or "").strip()
    name = name.removeprefix("OSS_FUZZ_")
    if ":" in name:
        name = name.split(":", 1)[1]
    return name


class ContextCache:
    """Exact-string call cache: a hit returns a short ack, not the source again."""

    def __init__(self) -> None:
        self.retrieved: dict[str, str] = {}

    def remember(self, key: str, content: str) -> None:
        self.retrieved[key] = content

    def get(self, key: str) -> tuple[bool, str]:
        if key in self.retrieved:
            return True, f"{key}: already retrieved (content omitted)"
        return False, ""

    def merge(self, other: Mapping[str, str]) -> None:
        self.retrieved.update(other)


def extract_code_block(text: str) -> str:
    """Last fenced block, tolerating an unterminated final block."""

    blocks = re.findall(r"```[a-zA-Z0-9_+-]*\n(.*?)```", text or "", re.DOTALL)
    if blocks:
        return blocks[-1].strip()
    starts = [m.start() for m in re.finditer(r"```[a-zA-Z0-9_+-]*\n", text or "")]
    if starts:
        tail = text[starts[-1] :].split("\n", 1)
        return tail[1].strip() if len(tail) > 1 else ""
    return ""


# -- vuln discovery loop budget + crash dedup --------------------------------


def crash_token(stacktrace: str) -> str:
    """Dedup token: hash of the normalized top frames of a crash stack."""

    lines = [ln.strip() for ln in (stacktrace or "").splitlines() if ln.strip()][:5]
    normalized = "\n".join(" ".join(ln.split()) for ln in lines)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def should_continue_pov_loop(valid_pov_count: int, iteration: int) -> bool:
    return valid_pov_count == 0 and iteration < MAX_POV_ITERATIONS


def validate_pov_submission(
    *,
    size: int,
    crash: bool,
    stacktrace: str,
) -> dict[str, Any]:
    if not crash:
        return {"ok": False, "error": "submission is not a crash"}
    if size > MAX_POV_BYTES:
        return {"ok": False, "error": f"pov exceeds {MAX_POV_BYTES} bytes"}
    if not (stacktrace or "").strip():
        return {"ok": False, "error": "missing stacktrace"}
    return {"ok": True, "token": crash_token(stacktrace)}


def recursion_limit(
    *,
    context_steps: int,
    pov_steps: int,
    max_context: int = MAX_CONTEXT_ITERATIONS,
    max_pov: int = MAX_POV_ITERATIONS,
) -> int:
    return 1 + int(context_steps) * max_context + int(pov_steps) * max_pov


def rank_harness_candidates(harness_name: str, candidates: Sequence[str]) -> list[str]:
    """Rank harness source candidates by similarity to the harness name."""

    def score(path: str) -> tuple[int, float]:
        lower = path.lower()
        preferred = 1 if (".java" in lower or "jazzer" in lower) else 0
        return (preferred, fuzzy_ratio(harness_name, path))

    return sorted(candidates, key=score, reverse=True)


# -- program-model: query flags, fuzzy ranking, import disambiguation ------


QUERY_FLAGS: dict[str, str] = {
    "symbol": "1",
    "function": "2",
    "class": "3",
    "callers": "6",
    "callees": "7",
}


def fuzzy_rank(
    query: str,
    names: Sequence[str],
    *,
    threshold: float = FUZZY_DEFAULT,
    file_path_set: bool = False,
) -> list[tuple[str, float]]:
    """Fuzzy matches above threshold, descending; disabled when a file is set."""

    if file_path_set:
        return [(n, 100.0) for n in names if n == query]
    scored = [(n, fuzzy_ratio(query, n)) for n in names]
    return sorted(
        ((n, round(s, 2)) for n, s in scored if s >= threshold),
        key=lambda item: item[1],
        reverse=True,
    )


def callsite_filter(callee: Mapping[str, Any], caller: Mapping[str, Any]) -> bool:
    """Keep a callee only when its callsite line lies inside the caller range."""

    call_line = int(callee.get("callsite_line") or 0)
    start = int(caller.get("start_line") or 0)
    end = int(caller.get("end_line") or 10**9)
    return call_line == 0 or start <= call_line <= end


def parse_includes(source: str) -> list[str]:
    return [
        m.group(1).strip()
        for m in re.finditer(
            r'^\s*#\s*include\s*[<"]([^>"]+)[>"]', source or "", re.MULTILINE
        )
    ]


def _header_for_c(files: set[str], callee_file: str) -> list[str]:
    import os

    base = os.path.splitext(callee_file)[0]
    out = []
    for ext in (".h", ".h.in", ".hh", ".hpp"):
        candidate = base + ext
        if candidate in files:
            out.append(candidate)
    header = os.path.basename(base) + ".h"
    if header in files:
        out.append(header)
    return out


def disambiguate_callees(
    *,
    caller_file: str,
    caller_source: str,
    callees: Sequence[Mapping[str, Any]],
    all_files: set[str],
    caller_prefix: str = "",
) -> dict[str, Any]:
    """Keep same-name callees whose file is imported by the caller; else superset."""

    if len(callees) <= 1:
        return {"callees": list(callees), "fallback": False}
    includes = set(parse_includes(caller_source))
    kept: list[dict[str, Any]] = []
    for callee in callees:
        cfile = str(callee.get("file") or "")
        if caller_prefix and str(callee.get("qualified_name") or "").startswith(
            caller_prefix
        ):
            kept.append(dict(callee))
            continue
        headers = _header_for_c(all_files, cfile)
        if cfile in includes or any(h in includes for h in headers):
            kept.append(dict(callee))
    if not kept:
        # better give the model material than drop everything
        return {"callees": [dict(c) for c in callees], "fallback": True}
    return {"callees": kept, "fallback": False}


def query_program_model(
    symbols: Sequence[Mapping[str, Any]],
    *,
    flag: str,
    name: str,
    file_path: str = "",
    fuzzy_threshold: float = FUZZY_DEFAULT,
) -> list[dict[str, Any]]:
    """Filter an in-memory symbol table the way cqsearch does (flag 1/2/3/6/7)."""

    if flag not in QUERY_FLAGS.values():
        raise ValueError(f"unknown query flag {flag!r}")
    if flag == "1":
        pool = [s for s in symbols if s.get("kind") in ("symbol", "function", "class")]
    elif flag == "2":
        pool = [s for s in symbols if s.get("kind") == "function"]
    elif flag == "3":
        pool = [s for s in symbols if s.get("kind") == "class"]
    elif flag == "6":
        pool = [
            s for s in symbols if s.get("caller") == name or s.get("callee") == name
        ]
    else:
        pool = [s for s in symbols if s.get("caller") == name]
    if file_path:
        pool = [s for s in pool if s.get("file") == file_path]
    if file_path:
        return sorted(pool, key=lambda s: int(s.get("line") or 0))
    ranked = fuzzy_rank(
        name, [str(s.get("name") or "") for s in pool], threshold=fuzzy_threshold
    )
    order = {n: i for i, (n, _score) in enumerate(ranked)}
    return sorted(pool, key=lambda s: order.get(str(s.get("name") or ""), 10**9))
