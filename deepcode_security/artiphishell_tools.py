"""Remaining Artiphishell components: ASAN reports, dyva RCA, QuickSeed
scheduler, grammar/test/coverage/corpus helpers.

Borrowed from ``aixcc-artiphishell/components/``:

* ``crash-tracer/asan2report.py``: parse ASAN stack traces into structured
  frame dicts (depth, signature, src_loc, src_file, line) and split reports on
  the 65-``=`` separator;
* ``dyva``: match CPVs to POIs (same harness, overlapping consistent
  sanitizers, overlapping dedup tokens) and the RCA constraints
  ("root cause locations should never span more than 20 lines");
* ``quickseed``: a small thread-pool scheduler contract (min/max workers,
  bounded queue, termination signal) and the preprocess -> process ->
  postprocess manager stages;
* ``testguy``: language -> tester dispatch and the three pieces of metadata
  (run script, parse script, initial results);
* ``grammar-guy`` / ``grammar-composer`` / ``symcts`` / ``coverage-guy`` /
  ``corpus-guy`` / ``harness-den``: the pipeline contract each exposes.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# -- crash-tracer: ASAN report parsing ---------------------------------------

ASAN_SEPARATOR = "=" * 65 + "\n"
_ASAN_FRAME_RE = re.compile(r"#(\d+)\s+(0x[0-9a-fA-F]+)\s+in\s+")
_SRC_LOC_RE = re.compile(r"([^\s]*):(\d+):\d+$")
_SRC_LOC_NOCOL_RE = re.compile(r"([^\s]*):(\d+)$")
_SRC_FILE_RE = re.compile(r"([^\s]*)(\.[ch])(pp|c)?$")


def parse_asan_frames(stack_trace: str) -> list[dict[str, Any]]:
    """Parse ``#N 0xADDR in sig file:line`` frames into structured dicts."""

    frames: list[dict[str, Any]] = []
    for raw in (stack_trace or "").splitlines():
        line = raw.strip()
        match = _ASAN_FRAME_RE.search(line)
        if not match:
            continue
        depth = int(match.group(1))
        addr = int(match.group(2), 16)
        rest = line[len(match.group(0)) :]
        loc = _SRC_LOC_RE.search(rest) or _SRC_LOC_NOCOL_RE.search(rest)
        if loc:
            frames.append(
                {
                    "depth": depth,
                    "addr": hex(addr),
                    "type": "source",
                    "src_loc": f"{loc.group(1)}:{loc.group(2)}",
                    "src_file": loc.group(1),
                    "line": int(loc.group(2)),
                    "signature": rest[: -len(loc.group(0))].strip(),
                }
            )
            continue
        src = _SRC_FILE_RE.search(rest)
        if src:
            frames.append(
                {
                    "depth": depth,
                    "addr": hex(addr),
                    "type": "source",
                    "src_loc": f"{src.group(0)}:0",
                    "src_file": src.group(0),
                    "line": 0,
                    "signature": rest[: -len(src.group(0))].strip(),
                }
            )
            continue
        frames.append(
            {
                "depth": depth,
                "addr": hex(addr),
                "type": "binary",
                "src_loc": "",
                "src_file": None,
                "line": None,
                "signature": rest.strip(),
            }
        )
    return frames


def split_asan_reports(text: str) -> list[str]:
    return [part for part in (text or "").split(ASAN_SEPARATOR) if part.strip()]


def summarize_asan_report(text: str) -> dict[str, Any]:
    frames = parse_asan_frames(text)
    top_source = next((f["src_loc"] for f in frames if f.get("type") == "source"), "")
    return {
        "frames": len(frames),
        "top_frame": frames[0]["signature"] if frames else "",
        "top_source": top_source,
        "source_frames": sum(1 for f in frames if f.get("type") == "source"),
    }


# -- dyva: CPV/POI matching + RCA constraints --------------------------------

RCA_MAX_LINES = 20


def cpv_matches_poi(cpv: Mapping[str, Any], poi: Mapping[str, Any]) -> bool:
    """Same harness, overlapping consistent sanitizers and dedup tokens."""

    cpv_harness = cpv.get("harness")
    harness = (
        cpv_harness[0]
        if isinstance(cpv_harness, (list, tuple)) and cpv_harness
        else cpv_harness
    )
    if str(harness or "") != str(poi.get("cp_harness_name") or ""):
        return False
    cpv_san = set(cpv.get("consistent_sanitizers") or [])
    poi_san = set(poi.get("consistent_sanitizers") or [])
    if not (cpv_san & poi_san):
        return False
    cpv_tokens = cpv.get("dedup_tokens") or {}
    poi_tokens = (
        (poi.get("additional_information") or {}).get("asan_report_data") or {}
    ).get("dedup_tokens") or {}
    for token_type, values in cpv_tokens.items():
        if not set(values or []) & set(poi_tokens.get(token_type) or []):
            return False
    return True


def validate_root_cause(report: Mapping[str, Any]) -> list[str]:
    """RCA rules: at most 20 lines per location, file present, no renamed vars."""

    errors: list[str] = []
    locations = report.get("locations") or report.get("root_cause_locations") or []
    for idx, loc in enumerate(locations):
        if not isinstance(loc, Mapping):
            errors.append(f"location[{idx}] must be an object")
            continue
        if not loc.get("file"):
            errors.append(f"location[{idx}] missing file")
        start, end = loc.get("start_line"), loc.get("end_line")
        if start is not None and end is not None:
            if int(end) < int(start):
                errors.append(f"location[{idx}] end < start")
            elif int(end) - int(start) + 1 > RCA_MAX_LINES:
                errors.append(
                    f"location[{idx}] spans {int(end) - int(start) + 1} lines"
                    f" (> {RCA_MAX_LINES})"
                )
    if not locations:
        errors.append("root cause report needs at least one location")
    patch = str(report.get("patch") or "")
    if patch:
        for line in patch.splitlines():
            if re.search(r"\b(rename|new variable)\b", line, re.IGNORECASE):
                errors.append("patch must not rename or create new variables")
                break
    return errors


# -- quickseed: scheduler contract + manager stages --------------------------

QS_MIN_WORKERS = 2
QS_MAX_WORKERS = 4
QS_MAX_QUEUE_SIZE = 1000
QS_TERMINATION_SIGNAL = "TERMINATION_SIGNAL"
QS_MANAGER_STAGES = ("preprocess", "processor", "postprocessor")


@dataclass
class QuickSeedScheduler:
    """Bounded worker pool contract (deque + condition; sync equivalent)."""

    min_workers: int = QS_MIN_WORKERS
    max_workers: int = QS_MAX_WORKERS
    max_queue_size: int = QS_MAX_QUEUE_SIZE
    tasks: deque[dict[str, Any]] = field(default_factory=deque)
    results: list[dict[str, Any]] = field(default_factory=list)
    shutdown: bool = False

    def submit(self, task: Mapping[str, Any]) -> bool:
        if self.shutdown or len(self.tasks) >= self.max_queue_size:
            return False
        self.tasks.append(dict(task))
        return True

    def stop(self) -> None:
        self.shutdown = True
        self.tasks.append({"kind": QS_TERMINATION_SIGNAL})

    def drain_one(self) -> dict[str, Any] | None:
        if self.shutdown and not self.tasks:
            return None
        if not self.tasks:
            return None
        task = self.tasks.popleft()
        if task.get("kind") == QS_TERMINATION_SIGNAL:
            self.shutdown = True
            return None
        return task

    def record_result(self, result: Mapping[str, Any]) -> None:
        self.results.append(dict(result))


def manager_stage_for(kind: str) -> str | None:
    """Map a work item kind onto the QuickSeed manager pipeline stage."""

    mapping = {
        "poi": "preprocess",
        "taint": "preprocess",
        "llm": "processor",
        "agent": "processor",
        "seed": "postprocessor",
        "coverage": "postprocessor",
        "dedupe": "postprocessor",
    }
    return mapping.get(str(kind or "").lower())


# -- testguy: dispatch + metadata --------------------------------------------


TESTER_BY_LANGUAGE: dict[str, str] = {
    "c": "Tester4C",
    "c++": "Tester4C",
    "java": "Tester4Java",
    "jvm": "Tester4Java",
}
TESTGUY_CANDIDATE_COMMANDS: tuple[str, ...] = (
    "make test",
    "make all test",
    "ctest --test-dir build",
    "bin/unit",
)
TESTGUY_IGNORE_OUTPUTS: tuple[str, ...] = (
    "No rule to make target",
    "No tests were found",
)
_TEST_RESULT_RE = re.compile(r"Wstat:\s*\d+\s+Tests:\s*(\d+)\s+Failed:\s*(\d+)")


def tester_for_language(language: str) -> str | None:
    return TESTER_BY_LANGUAGE.get(str(language or "").strip().lower())


def parse_test_output(text: str) -> dict[str, int] | None:
    match = _TEST_RESULT_RE.search(text or "")
    if not match:
        return None
    return {"tests": int(match.group(1)), "failed": int(match.group(2))}


def testguy_metadata(
    run_script: str = "",
    parse_script: str = "",
    initial: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The three pieces of information TestGuy returns for regression comparison."""

    return {
        "run_script": run_script,
        "parse_script": parse_script,
        "initial_results": dict(initial or {}),
    }


# -- other components: pipeline contracts ------------------------------------


def grammar_guy_plan(
    target_functions: Sequence[str], covered_functions: Sequence[str]
) -> dict[str, Any]:
    """Coverage-driven grammar refinement targets: uncovered first."""

    covered = set(covered_functions)
    missing = [fn for fn in target_functions if fn not in covered]
    return {
        "refine_for": missing,
        "already_covered": sorted(set(target_functions) & covered),
        "grammar_goal": "cover uncovered functions with targeted seeds",
    }


def symcts_plan(
    *, sanitizer: str = "address", engine: str = "symcc", guided: bool = True
) -> dict[str, Any]:
    """SymCC + AFL++ concert: concolic solving guided by coverage."""

    return {
        "engine": engine,
        "sanitizer": sanitizer,
        "coverage_guided": bool(guided),
        "pipeline": "symcc_aflpp_coverage",
    }


def coverage_guy_summary(
    files: Sequence[str], *, monitor_interval_s: int = 60
) -> dict[str, Any]:
    return {
        "files": len(files),
        "monitor_interval_s": int(monitor_interval_s),
        "role": "continuous coverage monitoring for repair/selection",
    }


def corpus_guy_plan(
    *, dictionaries: bool = True, corpus: bool = True
) -> dict[str, Any]:
    return {
        "build_corpus": bool(corpus),
        "build_dictionaries": bool(dictionaries),
        "targets": ["interesting inputs", "token dictionaries"],
    }


def harness_den_plan(*, language: str = "java") -> dict[str, Any]:
    return {
        "language": str(language),
        "build": "gradle",
        "role": "generate/build harnesses and evaluate coverage",
    }


def poiguy_pick_top(
    pois: Iterable[Mapping[str, Any]], *, limit: int = 10
) -> list[dict[str, Any]]:
    """Rank POIs by reason/symbol quality score if provided (stable order otherwise)."""

    items = [dict(p) for p in pois]
    items.sort(key=lambda p: float(p.get("score") or 0.0), reverse=True)
    return items[: max(0, int(limit))]


def patcherq_priority(
    *, language: str = "c", has_sarif: bool = False
) -> dict[str, Any]:
    return {
        "language": language,
        "source": "sarif" if has_sarif else "poc",
        "queue": "patcher_queue",
    }
