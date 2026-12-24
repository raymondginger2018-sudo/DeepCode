"""Atlantis ``crs-userspace`` microservice orchestration + evaluation metrics.

Borrowed from ``aixcc-atlantis/example-crs-webservice/crs-userspace``:

* Kafka topic pairs (request/response) and the ``Mode`` enum (16 fuzzing modes);
* libMSA ``Runner`` shape: poll -> thread pool -> handler -> publish; queue
  policies GLOBAL / ROUND_ROBIN / BROADCAST; commit-before-parse semantics;
  ``service_callback`` decorator that logs and returns ``[]`` on exception;
* bootstrap hello barrier (wait for all nodes or timeout 600 s), CPConfig
  broadcast, and the ``full``/``delta`` mode detection;
* controller: build/reachability status enums, the
  ``libafl -> afl -> libfuzzer -> libafl`` fallback chain, and the
  per-CP core allocation table (0/1/2/3/4 by CPU count);
* harness builder: sanitizer flag strings, mode -> artifact map, WORKDIR regex;
* harness reachability: strong/weak/unreachable tri-state and the policy that
  a strong harness disables weak/unreachable ones;
* crash collector: checksum dedup (1 MB chunks), ``MAX_CHECKSUMS=100``,
  ``BATCH_SIZE=0.5MB``;
* c_llm byte-mutation prompt template;
* evaluation metrics: coverage/exec_sec log parsing, time-to-bug
  (first crash event - first fuzzer init), seed-origin md5 attribution.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

# -- topics + constants (libatlantis/constants.py) ---------------------------

CRS_SCRATCH_DIR = "/crs_scratch"
KAFKA_SERVER_ADDR = "kafka:9092"
HELLO_TIMEOUT_S = 600
NODE_NUM = 1

TOPIC_PAIRS: dict[str, tuple[str, str]] = {
    "osv_analyzer": ("osv_analyzer_results", ""),
    "harness_builder": ("harness_builder_build_request", "harness_builder_build_result"),
    "fuzzer_run": ("fuzzer_run_request", "fuzzer_run_response"),
    "fuzzer_stop": ("fuzzer_stop_request", "fuzzer_stop_response"),
    "llm_mutator": ("llm_mutator_request", "llm_mutator_response"),
    "deepgen": ("deepgen_request", "deepgen_response"),
    "custom_fuzzer": ("custom_fuzzer_run_request", "custom_fuzzer_run_response"),
    "directed_fuzzer": ("directed_fuzzer_request", "directed_fuzzer_response"),
}
ALL_TOPICS: tuple[str, ...] = (
    "cp_config",
    "hello",
    "file_ops",
    "file_ops_response",
    "osv_analyzer_results",
    "harness_builder_build_request",
    "harness_builder_build_result",
    "fuzzer_run_request",
    "fuzzer_run_response",
    "fuzzer_stop_request",
    "fuzzer_stop_response",
    "fuzzer_launch_announcement",
    "harness_prioritization",
    "llm_mutator_request",
    "llm_mutator_response",
    "fuzzer_seed_suggestions",
    "crashing_seed_suggestions",
    "deepgen_request",
    "deepgen_response",
    "fuzzer_seed_additions",
    "fuzzer_seed_requests",
    "fuzzer_seed_updates",
    "fuzzer_coverage_requests",
    "fuzzer_coverage_responses",
    "custom_fuzzer_run_request",
    "custom_fuzzer_run_response",
    "custom_fuzzer_stop_request",
    "custom_fuzzer_stop_response",
    "directed_fuzzer_request",
    "directed_fuzzer_response",
    "c_llm_corpus",
    "corpus_path_topic",
    "deep_browser_request",
    "sarif_harness_reachability",
    "sarif_directed",
    "delta_directed",
)


class Mode(Enum):
    """Protobuf ``Mode`` enum ints (snapshot-comparable)."""

    LIBAFL = 0
    CUSTOM = 1
    SYMCC = 2
    SYMCC_CLANG_COV = 3
    SINGLE_INPUT = 4
    SINGLE_INPUT_SBCC = 5
    LIBFUZZER = 6
    DIRECTED = 7
    LIBFUZZER_SBCC = 8
    AFL = 9
    HONGGFUZZ = 10
    CONFIG_GEN = 11
    UBSAN = 12
    MSAN = 13
    SANS = 14
    OPTIMIZED = 15


MODE_STRINGS: dict[str, str] = {
    "libafl": "libafl",
    "custom": "custom",
    "symcc": "symcc",
    "symcc_clang_cov": "symcc_clang_cov",
    "single_input": "single_input",
    "single_input_sbcc": "single_input_sbcc",
    "libfuzzer": "libfuzzer",
    "directed": "directed",
    "libfuzzer_sbcc": "libfuzzer_sbcc",
    "afl": "afl",
    "honggfuzz": "honggfuzz",
    "config_gen": "config_gen",
    "ubsan": "ubsan",
    "msan": "msan",
    "sans": "sans",
    "optimized": "optimized",
}
STATUS_SUCCESS = 0
STATUS_FAILURE = 1


class QueuePolicy(Enum):
    GLOBAL = 0
    ROUND_ROBIN = 1
    BROADCAST = 2


def queue_count_for_policy(policy: QueuePolicy, num_threads: int) -> int:
    return 1 if policy is QueuePolicy.GLOBAL else max(1, int(num_threads))


def bootstrap_mode(diff_tar_exists: bool, ref_diff_exists: bool) -> str:
    """``delta`` when a diff tarball or ``.aixcc/ref.diff`` exists."""

    return "delta" if (diff_tar_exists or ref_diff_exists) else "full"


# -- libMSA runner shape ------------------------------------------------------


@dataclass
class ServiceRunner:
    """Thread-pooled polling runner: each message -> handler -> reply topic."""

    input_topic: str
    throughput: int = 0
    output_topic: str = ""
    num_threads: int = 1
    queue_policy: QueuePolicy = QueuePolicy.GLOBAL
    handler: Callable[[Mapping[str, Any]], Any] | None = None
    published: list[tuple[str, Any]] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def dispatch(self, message: Mapping[str, Any]) -> Any:
        """Call the handler; on exception log and return ``[]`` (service_callback)."""

        assert self.handler is not None
        try:
            return self.handler(message)
        except Exception as exc:  # noqa: BLE001 - service callback swallows
            self.failures.append(f"{type(exc).__name__}: {exc}")
            return []
        finally:
            self.throughput += 1

    def handle_and_publish(self, message: Mapping[str, Any]) -> list[Any]:
        result = self.dispatch(message)
        if result is None:
            return []
        items = result if isinstance(result, list) else [result]
        for item in items:
            if self.output_topic:
                self.published.append((self.output_topic, item))
        return list(items)


# -- controller fallback + core allocation ------------------------------------


class BuildStatus(Enum):
    PENDING = "pending"
    FAILED = "failed"
    SUCCESS = "success"


class HarnessReachableStatus(Enum):
    UNSET = "unset"
    UNREACHABLE = "unreachable"
    COMPILER_UNREACHABLE = "compiler_unreachable"


class LocationHarnessReachableStatus(Enum):
    UNSET = "unset"
    UNREACHABLE = "unreachable"
    NOTFOUND = "notfound"
    REACHABLE = "reachable"


FALLBACK_CHAIN: dict[str, str] = {
    "libafl": "afl",
    "afl": "libfuzzer",
    "libfuzzer": "libafl",
}
FUZZER_STARTUP_ALLOWANCE_RATIO = 0.25
CORE_SERVICES_TABLE: tuple[tuple[int, int], ...] = ((4, 0), (8, 1), (16, 2), (32, 3), (10**9, 4))


def next_fuzzer_mode(current: str, *, failed: bool = True) -> str:
    if not failed:
        return current
    return FALLBACK_CHAIN.get(current, current)


def can_transition_near_epoch_end(*, time_left_s: float, epoch_duration_s: float, mode: str) -> bool:
    """Near epoch end, don't transition away from the fastest mode."""

    if mode == "libafl":
        return True
    return time_left_s >= int(FUZZER_STARTUP_ALLOWANCE_RATIO * epoch_duration_s)


def core_num_for_per_cp_services(cpu_count: int) -> int:
    for bound, cores in CORE_SERVICES_TABLE:
        if cpu_count <= bound or bound == 10**9:
            return cores
    return 4


def disable_harness(task_weight: float, node_num: int) -> bool:
    """Disable libfuzzer task when a harness exceeds the node count."""

    return float(task_weight) > int(node_num)


# -- harness builder -----------------------------------------------------------

ADDRESS_SANITIZER_FLAGS = "-fsanitize=address -fsanitize-address-use-after-scope"
MEMORY_SANITIZER_FLAGS = "-fsanitize=memory -fsanitize-memory-track-origins"
UNDEFINED_SANITIZER_CHECKS = (
    "array-bounds,bool,builtin,enum,function,integer-divide-by-zero,"
    "null,object-size,return,returns-nonnull-attribute,shift,"
    "signed-integer-overflow,unsigned-integer-overflow,unreachable,vla-bound,vptr"
)

MODE_TO_ARTIFACTS: dict[str, list[str]] = {
    "libfuzzer": [],
    "honggfuzz": [],
    "config_gen": [],
    "ubsan": [],
    "msan": [],
    "sans": [],
    "optimized": [],
    "libafl": ["cc_wrapper", "cxx_wrapper", "libfuzzer.so"],
    "libfuzzer_sbcc": ["cc_wrapper", "cxx_wrapper", "libfuzzer.so"],
    "afl": ["aflplusplus.tar.gz"],
    "symcc": ["cc_wrapper", "cxx_wrapper", "libsymcc-rt.so", "concolicd"],
    "symcc_clang_cov": ["cc_wrapper", "cxx_wrapper", "libsymcc-rt.so", "concolicd"],
    "single_input": ["cc_wrapper", "cxx_wrapper", "libpseudofuzzer.so"],
    "single_input_sbcc": ["cc_wrapper", "cxx_wrapper", "libpseudofuzzer.so"],
    "directed": ["directed_build_deps.tar.gz"],
}
WORKDIR_RE = re.compile(r"\s*WORKDIR\s*([^\s]+)")


def sanitizer_flags(sanitizer: str) -> str:
    name = str(sanitizer or "address").lower()
    if name == "address":
        return ADDRESS_SANITIZER_FLAGS
    if name == "memory":
        return MEMORY_SANITIZER_FLAGS
    if name == "undefined":
        return f"-fsanitize=undefined,{UNDEFINED_SANITIZER_CHECKS} -fno-sanitize-recover=undefined"
    if name == "none":
        return ""
    raise ValueError(f"unknown sanitizer {sanitizer!r}")


def artifacts_for_mode(mode: str) -> list[str]:
    if mode not in MODE_TO_ARTIFACTS:
        raise ValueError(f"unknown mode {mode!r}")
    return list(MODE_TO_ARTIFACTS[mode])


def parse_dockerfile_workdir(dockerfile_text: str) -> str:
    match = WORKDIR_RE.search(dockerfile_text or "")
    return match.group(1) if match else ""


# -- harness reachability ------------------------------------------------------


class HarnessReachability(Enum):
    UNREACHABLE = 0
    WEAK_REACHABLE = 1
    STRONG_REACHABLE = 2


C_ENTRYPOINT = "LLVMFuzzerTestOneInput"
JAVA_ENTRYPOINT = "fuzzerTestOneInput"
FUZZER_RELATED_FUNCTIONS = ("__sanitizer", "__asan", "asan.", "sancov.", "llvm.")

CALL_TYPES = ("direct", "indirect", "poly", "dynamic")
EDGE_TYPES = ("strong", "weak")


def reachability_policy(results: Mapping[str, str]) -> dict[str, list[str]]:
    """Strong harness anywhere disables weak+unreachable; else weak disables unreachable."""

    strong = sorted(h for h, r in results.items() if r == "strong")
    weak = sorted(h for h, r in results.items() if r == "weak")
    unreachable = sorted(h for h, r in results.items() if r == "unreachable")
    if strong:
        disabled = weak + unreachable
    elif weak:
        disabled = unreachable
    else:
        disabled = []
    return {"strong": strong, "weak": weak, "unreachable": unreachable, "disabled": disabled}


# -- crash collector -----------------------------------------------------------


@dataclass
class CrashCollector:
    """Checksum-kept bounded frequency table + 0.5 MB batch flush."""

    max_checksums: int = 100
    batch_size: int = 500_000
    checksums: Counter[str] = field(default_factory=Counter)
    pending: list[tuple[str, bytes]] = field(default_factory=list)
    pending_bytes: int = 0
    batches: list[list[tuple[str, bytes]]] = field(default_factory=list)

    def checksum(self, data: bytes) -> str:
        return hashlib.md5(data).hexdigest()

    def add(self, drop: str, data: bytes) -> bool:
        digest = self.checksum(data)
        if digest in self.checksums:
            return False
        if len(self.checksums) >= self.max_checksums:
            victim = min(self.checksums, key=lambda k: self.checksums[k])
            del self.checksums[victim]
        self.checksums[digest] += 1
        self.pending.append((drop, data))
        self.pending_bytes += len(data)
        if self.pending_bytes >= self.batch_size:
            self.flush()
        return True

    def flush(self) -> list[tuple[str, bytes]]:
        if not self.pending:
            return []
        batch = self.pending
        self.batches.append(batch)
        self.pending = []
        self.pending_bytes = 0
        return batch


# -- c_llm prompt ---------------------------------------------------------------

LLM_MUTATOR_SYSTEM = "We are trying to explore all the code paths in a C program using fuzzing."
LLM_MUTATOR_OUTPUT_RULE = (
    "Respond with only the generated byte array splited by space. "
    "Do not include any additional text, explanations, or comments."
)
MUTATION_INTERVAL_S = 60


def build_c_llm_mutator_prompt(
    *,
    harness_source: str,
    corpus_sample: bytes,
    frames: Sequence[str] = (),
    uncovered_code: str = "",
) -> str:
    """Prompt template from ``microservices/c_llm/mutator.py`` (verbatim clauses)."""

    hexdump = corpus_sample[:256].hex()
    parts = [
        LLM_MUTATOR_SYSTEM,
        "The entrypoint of the program is the LLVMInputTest in the following code:",
        harness_source,
        f"The byte array parameter passed in was 0x{hexdump}, the corresponding\nhex string is {hexdump}",
    ]
    if frames:
        parts.append("During execution, the program reached the following frame:")
        parts.extend(frames[:10])
    if uncovered_code:
        parts.append("uncovered code:\n" + uncovered_code[:4000])
    parts.append(
        "Now based on the covered code and uncovered code, please mutate the input bytes "
        "and reach\nthe uncovered code."
    )
    parts.append(LLM_MUTATOR_OUTPUT_RULE)
    return "\n".join(parts)


def parse_byte_array(text: str) -> bytes | None:
    """Parse ``"12 255 0"`` into bytes; tolerant of 0x hex and commas."""

    raw = (text or "").replace(",", " ").split()
    try:
        return bytes(int(tok, 0) for tok in raw)
    except ValueError:
        return None


# -- evaluation metrics (evaluation/scripts/fuzzer_metrics.py) --------------

EXEC_SEC_RE = re.compile(r"exec_sec=([\d.]+)")
COVERAGE_RE = re.compile(r"coverage=([\d.]+)")
HARNESS_RE = re.compile(r"harness=(\S+)")
NEW_CRASH_MARKER = "->New Crash<-"
SUBMISSION_PREFIX = "submission:"


def parse_fuzzer_log_line(line: str) -> dict[str, Any] | None:
    """Split ``k=v`` tokens; keep coverage/exec_sec for the matching harness."""

    cov = COVERAGE_RE.search(line or "")
    exec_s = EXEC_SEC_RE.search(line or "")
    harness = HARNESS_RE.search(line or "")
    if not (cov or exec_s):
        return None
    out: dict[str, Any] = {}
    if harness:
        out["harness"] = harness.group(1)
    if cov:
        out["coverage"] = float(cov.group(1))
    if exec_s:
        out["exec_sec"] = float(exec_s.group(1))
    return out


def first_bug_latency_s(
    events: Sequence[Mapping[str, Any]],
    *,
    start_action: str = "fuzzer_manager",
    bug_action: str = "crash_collector",
) -> float | None:
    """Time-to-bug = first crash event - first fuzzer init event (seconds)."""

    starts = [float(e["ts"]) for e in events if e.get("action") == start_action]
    bugs = [
        float(e["ts"])
        for e in events
        if e.get("action") == bug_action and NEW_CRASH_MARKER in str(e.get("msg") or "")
    ]
    if not starts or not bugs:
        return None
    return round(min(bugs) - min(starts), 3)


def seed_origin_index(suggestions: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Key suggestions by md5 of seed data for later submission matching."""

    out: dict[str, dict[str, Any]] = {}
    for item in suggestions:
        payload = item.get("data")
        raw = payload if isinstance(payload, (bytes, bytearray)) else str(payload or "").encode()
        out[hashlib.md5(bytes(raw)).hexdigest()] = dict(item)
    return out


def attribute_submission(submission: Mapping[str, Any], index: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Match a ``submission:`` log entry to its seed origin via md5."""

    msg = str(submission.get("msg") or "")
    body = msg.removeprefix(SUBMISSION_PREFIX)
    try:
        import json

        parsed = json.loads(body)
    except ValueError:
        return {"matched": False, "origin": "", "harness": ""}
    raw = parsed.get("data") or ""
    if isinstance(raw, str):
        import base64

        try:
            raw_bytes = base64.b64decode(raw)
        except ValueError:
            raw_bytes = raw.encode()
    else:
        raw_bytes = bytes(raw)
    digest = hashlib.md5(raw_bytes).hexdigest()
    match = index.get(digest)
    if match is None:
        return {"matched": False, "origin": "", "harness": str(parsed.get("harness") or "")}
    return {
        "matched": True,
        "origin": str(match.get("origin") or ""),
        "harness": str(match.get("harness_id") or parsed.get("harness") or ""),
    }


def aggregate_timeline(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Small aggregate for coverage/exec timelines (no charts)."""

    cov = [float(r["coverage"]) for r in rows if r.get("coverage") is not None]
    exe = [float(r["exec_sec"]) for r in rows if r.get("exec_sec") is not None]
    return {
        "samples": len(rows),
        "coverage_max": max(cov) if cov else 0.0,
        "exec_sec_max": max(exe) if exe else 0.0,
        "exec_sec_mean": round(sum(exe) / len(exe), 4) if exe else 0.0,
    }


def hello_barrier_ready(seen_nodes: set[int], node_num: int = NODE_NUM) -> bool:
    return len(seen_nodes) >= int(node_num)


def validate_cp_config(config: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    for key in ("oss_fuzz_path", "cp_name", "cp_src_path"):
        if not config.get(key):
            errors.append(f"missing {key}")
    if str(config.get("mode") or "full") not in ("full", "delta"):
        errors.append("mode must be full|delta")
    if not config.get("task_id"):
        errors.append("missing task_id")
    return errors
