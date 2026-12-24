"""Fuzzing infrastructure: reliable queues, task registry, coverage maps, corpus
merging, build/crash bots (Buttercup ``fuzzing_infra`` + ``common``).

Borrowed from ``aixcc-buttercup/fuzzer`` and ``aixcc-buttercup/common``:

* a reliable in-memory queue with in-flight deadlines, redelivery counts, and
  ack (the Redis Stream consumer-group contract without Redis);
* a task registry with lowercased keys, deadlines, cancellation, and a single
  ``should_stop`` gate;
* weighted harness selection gated on build readiness; build index keyed by
  (task, type, sanitizer, patch); FunctionCoverage with strict-improvement
  merge only;
* LLVM region kinds (code/expansion/skipped/gap/branch/mcdc) with line
  accounting, macro-expansion recursion with a visited-set cycle guard;
* corpus merge as pure set algebra, content-addressed sha256 names, a merged
  corpus invariant assert;
* BuilderBot retry cap (max_tries=3, cache shortcut), FuzzerBot crash filter
  and crash-token dedup, RunnerProxy exit-code semantics, TracerBot retry,
  telemetry attribute contract, and the defaults table.
"""

from __future__ import annotations

import hashlib
import random
import re
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from core.build_cache import BuildCache, make_build_id

# -- queue -------------------------------------------------------------------

QUEUE_TASK_TIMEOUT_MS = 180_000
QUEUE_BLOCK_TIME_MS = 200
DEFAULT_TRIES = 3


class ReliableQueue:
    """In-memory reliable queue: push/pop/ack with timeout-based redelivery."""

    def __init__(self, *, task_timeout_ms: int = QUEUE_TASK_TIMEOUT_MS) -> None:
        self.task_timeout_ms = int(task_timeout_ms)
        self._items: deque[dict[str, Any]] = deque()
        self._inflight: dict[str, dict[str, Any]] = {}
        self._acked: set[str] = set()
        self._seq = 0

    def push(self, item: Mapping[str, Any]) -> str:
        self._seq += 1
        item_id = f"{self._seq}-0"
        self._items.append({"id": item_id, "item": dict(item), "delivered": 0})
        return item_id

    def pop(self, *, now_ms: float) -> dict[str, Any] | None:
        """Reclaim expired in-flight work first, else take the next queued item."""

        for item_id, entry in list(self._inflight.items()):
            if now_ms >= entry["deadline_ms"]:
                entry = self._inflight.pop(item_id)
                entry["delivered"] += 1
                entry["deadline_ms"] = now_ms + self.task_timeout_ms
                self._inflight[item_id] = entry
                return {
                    "id": item_id,
                    "item": entry["item"],
                    "delivered": entry["delivered"],
                }
        if not self._items:
            return None
        entry = self._items.popleft()
        entry["delivered"] += 1
        entry["deadline_ms"] = now_ms + self.task_timeout_ms
        self._inflight[entry["id"]] = entry
        return {
            "id": entry["id"],
            "item": entry["item"],
            "delivered": entry["delivered"],
        }

    def ack(self, item_id: str) -> bool:
        if item_id in self._inflight:
            del self._inflight[item_id]
            self._acked.add(item_id)
            return True
        return False

    def times_delivered(self, item_id: str) -> int:
        if item_id in self._inflight:
            return int(self._inflight[item_id]["delivered"])
        if item_id in self._acked:
            return 1
        for entry in self._items:
            if entry["id"] == item_id:
                return int(entry["delivered"])
        return 0

    def pending(self) -> int:
        return len(self._items) + len(self._inflight)


# -- queue contract / task registry -----------------------------------------

QUEUE_NAMES: dict[str, str] = {
    "build": "fuzzer_build_queue",
    "build_output": "fuzzer_build_output_queue",
    "crash": "fuzzer_crash_queue",
    "traced_vulnerabilities": "traced_vulnerabilities_queue",
}
GROUP_NAMES: dict[str, str] = {
    "builder_bot": "build_bot_consumers",
    "orchestrator": "orchestrator_group",
    "tracer_bot": "tracer_bot_group",
}
QUEUE_TIMEOUTS_MS: dict[str, int] = {
    "build": 15 * 60 * 1000,
    "build_output": 3 * 60 * 1000,
    "crash": 4 * 60 * 1000,
    "index": 30 * 60 * 1000,
    "default": 10 * 60 * 1000,
}


class TaskRegistry:
    """Cancellation + deadline registry; keys are lowercased task ids."""

    def __init__(self) -> None:
        self._tasks: dict[str, dict[str, Any]] = {}
        self.cancelled: set[str] = set()
        self.succeeded: set[str] = set()
        self.errored: set[str] = set()

    @staticmethod
    def key(task_id: str) -> str:
        return str(task_id).lower()

    def register(
        self, task_id: str, *, deadline: float, cancelled: bool = False
    ) -> None:
        self._tasks[self.key(task_id)] = {
            "deadline": float(deadline),
            "cancelled": cancelled,
        }

    def cancel(self, task_id: str) -> None:
        self.cancelled.add(self.key(task_id))
        if self.key(task_id) in self._tasks:
            self._tasks[self.key(task_id)]["cancelled"] = True

    def is_cancelled(self, task_id: str) -> bool:
        k = self.key(task_id)
        return k in self.cancelled or bool(self._tasks.get(k, {}).get("cancelled"))

    def is_expired(self, task_id: str, *, now: float) -> bool:
        deadline = self._tasks.get(self.key(task_id), {}).get("deadline")
        return deadline is not None and deadline <= now

    def should_stop(self, task_id: str, *, now: float) -> bool:
        return self.is_cancelled(task_id) or self.is_expired(task_id, now=now)

    def live_tasks(self, *, now: float) -> list[str]:
        return [k for k in self._tasks if not self.should_stop(k, now=now)]


# -- weighted harness selection + build index --------------------------------


def weighted_harness_choice(
    harness_weights: Sequence[Mapping[str, Any]],
    *,
    rng: random.Random | None = None,
) -> dict[str, Any] | None:
    """Pick a harness by positive weight; zero-weight harnesses are skipped."""

    candidates = [dict(h) for h in harness_weights if float(h.get("weight") or 0) > 0]
    if not candidates:
        return None
    chooser = rng or random
    weights = [float(h["weight"]) for h in candidates]
    return chooser.choices(candidates, weights=weights, k=1)[0]


def build_ready(
    runs: Mapping[str, Sequence[Any]], required_builds: Sequence[str]
) -> bool:
    """All required build kinds must have at least one build."""

    return all(bool(runs.get(req)) for req in required_builds)


class BuildIndex:
    """Build map keyed by (task, type, sanitizer, patch) + sanitizer sets."""

    def __init__(self) -> None:
        self.builds: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.sanitizers: dict[tuple[str, str], set[str]] = {}
        self.cache = BuildCache()

    def add_build(
        self,
        task_id: str,
        build_type: str,
        sanitizer: str,
        *,
        patch_id: str = "",
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        if patch_id and build_type != "PATCH":
            raise ValueError("internal_patch_id is only valid for PATCH builds")
        self.builds[(task_id, build_type, sanitizer, patch_id)] = dict(payload or {})
        self.sanitizers.setdefault((task_id, build_type), set()).add(sanitizer)

    def run_cached(
        self, task_id: str, sanitizer: str, patch: str, fn: Any
    ) -> dict[str, Any]:
        """Content-addressed build dedupe (in-flight coalesce, failed not cached)."""
        build_id = make_build_id(project=task_id, sanitizer=sanitizer, patch=patch)
        return self.cache.run(build_id, fn)

    def get_builds(self, task_id: str, build_type: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for san in sorted(self.sanitizers.get((task_id, build_type), set())):
            out.append(self.builds.get((task_id, build_type, san, ""), {}))
        return out


# -- function coverage + region accounting -----------------------------------

REGION_KIND_CODE = 0
REGION_KIND_EXPANSION = 1
REGION_KIND_SKIPPED = 2
REGION_KIND_GAP = 3
REGION_KIND_BRANCH = 4
REGION_KIND_MCDC_DECISION = 5
REGION_KIND_MCDC_BRANCH = 6


def function_coverage_key(
    function_name: str, function_paths: Iterable[str]
) -> tuple[str, tuple[str, ...]]:
    return function_name, tuple(sorted(set(function_paths)))


class FunctionCoverageMap:
    """Strict-improvement merge of FunctionCoverage rows per harness/package/task."""

    def __init__(self) -> None:
        self.rows: dict[
            tuple[str, str, str], dict[tuple[str, tuple[str, ...]], dict[str, int]]
        ] = {}

    def update(
        self,
        *,
        harness: str,
        package: str,
        task_id: str,
        function_name: str,
        function_paths: Iterable[str],
        total_lines: int,
        covered_lines: int,
    ) -> bool:
        if total_lines <= 0 or covered_lines <= 0:
            return False
        namespace = self.rows.setdefault((harness, package, task_id), {})
        key = function_coverage_key(function_name, function_paths)
        old = namespace.get(key)
        if old is not None and covered_lines <= old["covered_lines"]:
            return False
        namespace[key] = {
            "total_lines": int(total_lines),
            "covered_lines": int(covered_lines),
        }
        return True

    def get(
        self,
        *,
        harness: str,
        package: str,
        task_id: str,
        function_name: str,
        function_paths: Iterable[str],
    ) -> dict[str, int] | None:
        namespace = self.rows.get((harness, package, task_id), {})
        return namespace.get(function_coverage_key(function_name, function_paths))


def region_lines_from_llvm(regions: Sequence[Sequence[Any]]) -> dict[str, set[int]]:
    """Account LLVM coverage regions: count code/expansion only, skip the rest."""

    total: set[int] = set()
    covered: set[int] = set()
    for region in regions:
        kind = int(region[7]) if len(region) > 7 else REGION_KIND_CODE
        if kind not in (REGION_KIND_CODE, REGION_KIND_EXPANSION):
            continue
        line_start, line_end = int(region[0]), int(region[2])
        count = int(region[4])
        total.update(range(line_start, line_end + 1))
        if count > 0:
            covered.update(range(line_start, line_end + 1))
    return {"total": total, "covered": covered}


def resolve_expansion(
    key: tuple[str, int, int, int, int],
    expansion_map: Mapping[tuple[str, int, int, int, int], Sequence[Any]],
    *,
    visited: set[tuple[str, int, int, int, int]] | None = None,
) -> dict[str, frozenset[int]]:
    """Recursively resolve an expansion region with cycle guard + memo."""

    seen = set(visited or ())
    if key in seen:
        return {"total": frozenset(), "covered": frozenset()}
    seen.add(key)
    regions = expansion_map.get(key, ())
    lines = region_lines_from_llvm(regions)
    total = set(lines["total"])
    covered = set(lines["covered"])
    for region in regions:
        if len(region) > 7 and int(region[7]) == REGION_KIND_EXPANSION:
            child = (
                str(region[5]),
                int(region[0]),
                int(region[1]),
                int(region[2]),
                int(region[3]),
            )
            sub = resolve_expansion(child, expansion_map, visited=seen)
            total |= set(sub["total"])
            covered |= set(sub["covered"])
    return {"total": frozenset(total), "covered": frozenset(covered)}


def sample_corpus(
    files: Sequence[str], sample_size: int, *, rng: random.Random | None = None
) -> list[str]:
    if sample_size <= 0 or len(files) <= sample_size:
        return list(files)
    chooser = rng or random
    return chooser.sample(list(files), sample_size)


# -- corpus merge + content addressing ---------------------------------------


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def has_hashed_name(name: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{64}", name))


def merge_corpus(local: set[str], remote: set[str]) -> dict[str, set[str]]:
    """Set algebra for corpus merge: assert invariants, compute push/delete."""

    local_only = set(local) - set(remote)
    merged = set(remote) | local_only
    # invariants after fuzzer merge
    if not (remote <= merged):
        raise AssertionError("remote files must be a subset of the merged corpus")
    if not (merged <= remote | local_only):
        raise AssertionError(
            "merged corpus must be a subset of remote union local-only"
        )
    return {
        "local_only": local_only,
        "push_remotely": local_only & merged,
        "delete_locally": local_only - merged,
        "merged": merged,
    }


# -- bots --------------------------------------------------------------------

BUILD_MAX_TRIES = 3
COVERAGE_SAMPLE_SIZE_DEFAULT = 0
MAX_POV_BYTES = 2 * 1024 * 1024
MAX_LOCAL_FILES = 500
MERGER_LOCK_TIMEOUT_SECONDS = 15 * 60


def builder_should_ack(
    times_delivered: int, *, max_tries: int = BUILD_MAX_TRIES
) -> bool:
    """Ack when success or when retry budget is exhausted (drop poison item)."""

    return times_delivered > max_tries


def build_cache_hit(cached: Mapping[str, Any] | None, key: Mapping[str, Any]) -> bool:
    return bool(cached and cached.get("key") == dict(key) and cached.get("ok"))


def fuzzer_accept_crash(size: int, *, max_pov_size: int = MAX_POV_BYTES) -> bool:
    return size <= max_pov_size


class CrashDedupSet:
    """Dedup keyed by (package, harness, task, sanitizer, normalized stack)."""

    def __init__(self) -> None:
        self.seen: set[tuple[str, str, str, str, str]] = set()

    def add(
        self, package: str, harness: str, task_id: str, sanitizer: str, stack: str
    ) -> bool:
        key = (package, harness, task_id, sanitizer, " ".join((stack or "").split()))
        if key in self.seen:
            return False
        self.seen.add(key)
        return True


def exit_code_status(returncode: int) -> dict[str, Any]:
    """RunnerProxy exit-code semantics: 0 ok, 77 no corpus, 124 timeout, >128 signal."""

    if returncode == 0:
        return {"ok": True, "status": "ok"}
    if returncode == 77:
        return {"ok": False, "status": "no_corpus"}
    if returncode == 124:
        return {"ok": False, "status": "timeout"}
    if returncode is not None and returncode > 128:
        return {"ok": False, "status": "signal", "signal": returncode - 128}
    return {"ok": False, "status": "error", "exit_code": returncode}


@dataclass
class TelemetryAttributes:
    action_category: str = ""
    action_name: str = ""
    instance_id: str = ""
    task_metadata: dict[str, str] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "crs.action.category": self.action_category,
            "crs.action.name": self.action_name,
            "crs.instance.id": self.instance_id,
            **self.task_metadata,
            **self.extra,
        }


DEFAULTS: dict[str, Any] = {
    "timer": 1000,
    "timeout": 1000,
    "max_local_files": MAX_LOCAL_FILES,
    "max_pov_size": MAX_POV_BYTES,
    "sample_size": COVERAGE_SAMPLE_SIZE_DEFAULT,
    "allow_caching": False,
    "allow_pull": True,
    "max_tries": DEFAULT_TRIES,
}


def resolve_settings(overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """defaults <- env-like overrides <- explicit; unknown keys are kept."""

    merged = dict(DEFAULTS)
    for key, value in (overrides or {}).items():
        merged[str(key)] = value
    return merged


def derive_build_jobs(
    task_id: str, *, build_type: str = "FUZZER", sanitizer: str = "address"
) -> list[dict[str, Any]]:
    """One user action -> N derived jobs (normal build + coverage build)."""

    return [
        {"task_id": task_id, "build_type": build_type, "sanitizer": sanitizer},
        {"task_id": task_id, "build_type": "COVERAGE", "sanitizer": "coverage"},
    ]
