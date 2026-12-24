"""BugBuster directed-fuzzing, JVM slicing, and scheduling mechanisms.

Borrowed from ``aixcc-bugbuster/components/{directed,javaslicer,scheduler,triage,sarif}``:

* unified-diff → changed-line → function range mapping with preprocessor
  comment stripping and path containment guards;
* content-addressed (MD5) path identity so slice targets are path-independent;
* JVM/WALA signature format (``pkg/With/Slash/Class.method(desc)ret``) and
  backward-slice result lines ``<target>,<sig1>,<sig2>...``;
* scheduler states and failure cap (3 -> errored), 1-minute tick, sanitizer
  priority weights (address 4, memory 2, undefined 1, default 3) and the
  monotonic bug watermark;
* AFL++ ``fuzzer_stats`` parsing and queue archive sha256 change detection;
* ClusterFuzz-style instrumentation-key extraction and 0.8 duplicate threshold.
"""

from __future__ import annotations

import hashlib
import math
import re
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# -- diff → functions --------------------------------------------------------

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
FILE_OLD_RE = re.compile(r"^--- (?:a/)?(.+)$")
FILE_NEW_RE = re.compile(r"^\+\+\+ (?:b/)?(.+)$")


@dataclass
class ChangedLine:
    file: str
    line: int
    added: bool


def parse_unified_diff(diff_text: str) -> list[ChangedLine]:
    """Return changed lines, preferring the new side (added) over removed."""

    out: list[ChangedLine] = []
    old_file = new_file = ""
    new_line = old_line = 0
    for raw in (diff_text or "").splitlines():
        if raw.startswith("--- "):
            m = FILE_OLD_RE.match(raw)
            old_file = m.group(1).strip() if m else old_file
            continue
        if raw.startswith("+++ "):
            m = FILE_NEW_RE.match(raw)
            new_file = m.group(1).strip() if m else new_file
            continue
        m = HUNK_RE.match(raw)
        if m:
            old_line = int(m.group(1))
            new_line = int(m.group(3))
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            out.append(ChangedLine(new_file or old_file, new_line, True))
            new_line += 1
        elif raw.startswith("-") and not raw.startswith("---"):
            out.append(ChangedLine(new_file or old_file, old_line, False))
            old_line += 1
        elif raw.startswith(" "):
            old_line += 1
            new_line += 1
    return out


def strip_macros(source: str) -> str:
    """Comment preprocessor lines so a brace parser is not confused by #if/#endif."""

    return "\n".join(
        ("// " + line) if line.lstrip().startswith("#") else line
        for line in (source or "").splitlines()
    )


def changed_functions(
    diff_text: str,
    source_by_file: Mapping[str, str],
    *,
    base_dir: str = "",
) -> list[dict[str, Any]]:
    """Map each changed line to the enclosing function (name, start, end)."""

    from core.code_model_eval import extract_functions

    by_file: dict[str, set[int]] = {}
    for change in parse_unified_diff(diff_text):
        by_file.setdefault(change.file, set()).add(change.line)
    out: list[dict[str, Any]] = []
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for rel, lines in by_file.items():
        if base_dir and ".." in Path(rel).parts:
            continue
        source = source_by_file.get(rel)
        if source is None:
            continue
        functions = extract_functions(strip_macros(source))
        for changed in sorted(lines):
            for fn in functions:
                if fn.start_line <= changed <= fn.end_line:
                    key = (rel, fn.name)
                    if key not in seen:
                        entry = {
                            "file": rel,
                            "func": fn.name,
                            "start": fn.start_line,
                            "end": fn.end_line,
                        }
                        seen[key] = entry
                        out.append(entry)
                    break
    return out


def content_id(data: bytes, *, chunk: int = 4096) -> str:
    """MD5 stream identifier used to make slice targets path-independent."""

    h = hashlib.md5()  # mirrors BugBuster content-id semantics
    for i in range(0, len(data), chunk):
        h.update(data[i : i + chunk])
    return h.hexdigest()


# -- JVM signatures + slice lines --------------------------------------------

JVM_PRIMITIVES = {
    "boolean": "Z",
    "byte": "B",
    "char": "C",
    "short": "S",
    "int": "I",
    "long": "J",
    "float": "F",
    "double": "D",
    "void": "V",
}


def jvm_type_desc(type_name: str) -> str:
    """``int[][]`` -> ``[[I``; ``java.lang.String`` -> ``Ljava/lang/String;``."""

    text = (type_name or "").strip()
    dims = 0
    while text.endswith("[]"):
        dims += 1
        text = text[:-2].strip()
    if text in JVM_PRIMITIVES:
        base = JVM_PRIMITIVES[text]
    elif text:
        base = "L" + text.replace(".", "/") + ";"
    else:
        base = "Ljava/lang/Object;"
    return "[" * dims + base


def jvm_method_signature(
    class_name: str,
    method: str,
    arg_types: Sequence[str],
    return_type: str = "void",
    *,
    constructor: bool = False,
) -> str:
    """WALA ``getSignature()`` shape: ``pkg/Class.method(desc)ret``."""

    internal = class_name.replace(".", "/")
    params = "".join(jvm_type_desc(t) for t in arg_types)
    ret = "V" if constructor else jvm_type_desc(return_type)
    name = "<init>" if constructor else method
    return f"{internal}.{name}({params}){ret}"


def parse_slice_result_line(line: str) -> dict[str, Any] | None:
    """``<targetMethod>,<sig1>,<sig2>...`` -> target + method signatures."""

    text = (line or "").strip()
    if not text:
        return None
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if not parts:
        return None
    return {"target": parts[0], "methods": parts[1:]}


def slice_output_files_ok(present: Sequence[str]) -> bool:
    """Results are accepted only when all three outputs coexist."""

    needed = {".results.txt", ".filtered_classes.txt", ".instrumentation_includes.txt"}
    return all(any(p.endswith(suffix) for p in present) for suffix in needed)


def instrumentation_includes(classes: Sequence[str]) -> str:
    return ":".join(f"{cls}.**" for cls in classes)


SLICE_QUEUE_KEYS = {
    "task": "javaslice:task:{task_id}",
    "status": "javaslice:task:task_status",
    "done": "javaslice:task:task_done",
    "result": "javaslice:task:{task_id}:result",
    "prime_status": "primefuzz:task:task_status",
    "build": "public:build:{build_id}",
}


# -- scheduler ---------------------------------------------------------------

TASK_PENDING = "pending"
TASK_PROCESSING = "processing"
TASK_WAITING = "waiting"
TASK_SUCCEEDED = "succeeded"
TASK_ERRORED = "errored"
TASK_CANCELED = "canceled"
TASK_STATES = (
    TASK_PENDING,
    TASK_PROCESSING,
    TASK_WAITING,
    TASK_SUCCEEDED,
    TASK_ERRORED,
    TASK_CANCELED,
)
MAX_FAILURE_COUNT = 3
SCHEDULER_TICK_SECONDS = 60

SANITIZER_PRIORITY = {"address": 4, "memory": 2, "undefined": 1}
DEFAULT_SANITIZER_PRIORITY = 3

QUEUE_NAMES = (
    "prime_fuzzing_queue",
    "general_fuzzing_queue",
    "directed_fuzzing_queue",
    "seedgen_queue",
    "corpus_queue",
    "func_test_queue",
    "sarif_queue",
    "triage_queue",
    "patch_queue",
    "artifact_queue",
)


def sanitizer_priority(sanitizer: str) -> int:
    return SANITIZER_PRIORITY.get(
        str(sanitizer or "").lower(), DEFAULT_SANITIZER_PRIORITY
    )


@dataclass
class TaskLease:
    task_id: str
    state: str = TASK_PENDING
    failures: int = 0
    deadline: float | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "state": self.state,
            "failures": self.failures,
            "deadline": self.deadline,
            "notes": self.notes,
        }


class Scheduler:
    """Minimal lease-based task scheduler mirroring the Go scheduler's rules."""

    def __init__(self) -> None:
        self.tasks: dict[str, TaskLease] = {}
        self.max_bug_id = 0
        self.forwarded_sarifs: set[str] = set()

    def submit(self, task_id: str, *, deadline: float | None = None) -> TaskLease:
        lease = TaskLease(task_id=task_id, deadline=deadline)
        self.tasks[task_id] = lease
        return lease

    def claim(self, task_id: str, *, now: float) -> dict[str, Any]:
        lease = self.tasks.get(task_id)
        if lease is None:
            return {"ok": False, "error": "unknown task"}
        if lease.state == TASK_CANCELED:
            return {"ok": False, "error": "task canceled"}
        if lease.deadline is not None and now > lease.deadline:
            lease.state = TASK_CANCELED
            return {"ok": False, "error": "deadline exceeded"}
        if lease.state == TASK_ERRORED:
            return {"ok": False, "error": "task errored"}
        lease.state = TASK_PROCESSING
        return {"ok": True, "state": lease.state}

    def finish(self, task_id: str, *, ok: bool, error: str = "") -> dict[str, Any]:
        lease = self.tasks[task_id]
        if ok:
            lease.state = TASK_SUCCEEDED
            lease.failures = 0
        else:
            lease.failures += 1
            if lease.failures >= MAX_FAILURE_COUNT:
                lease.state = TASK_ERRORED
            else:
                lease.state = TASK_PENDING
            lease.notes = error[:200]
        return lease.to_dict()

    def next_bug_id(self) -> int:
        self.max_bug_id += 1
        return self.max_bug_id

    def forward_sarif(self, sarif_id: str) -> bool:
        if sarif_id in self.forwarded_sarifs:
            return False
        self.forwarded_sarifs.add(sarif_id)
        return True


# -- AFL++ stats + queue archive + crash dedup -------------------------------

AFL_STATS_KEYS = (
    "run_time",
    "execs_done",
    "corpus_count",
    "bitmap_cvg",
    "saved_crashes",
    "edges_found",
    "total_edges",
    "execs_per_sec",
    "last_update",
)


def parse_fuzzer_stats(text: str) -> dict[str, Any]:
    """Parse AFL++ ``key : value`` stats; percentages stripped to floats."""

    out: dict[str, Any] = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key not in AFL_STATS_KEYS:
            continue
        raw = value.strip()
        if raw.endswith("%"):
            try:
                out[key] = float(raw[:-1])
            except ValueError:
                continue
        else:
            try:
                out[key] = int(raw)
            except ValueError:
                out[key] = raw
    edges = out.get("edges_found")
    total = out.get("total_edges")
    if isinstance(edges, int) and isinstance(total, int) and total > 0:
        out["edge_coverage"] = round(edges / total * 100, 4)
    return out


def archive_digest(archive_path: str | Path) -> str:
    return hashlib.sha256(Path(archive_path).read_bytes()).hexdigest()


def safe_extract_tar(archive_path: str | Path, dest: str | Path) -> list[str]:
    """Extract regular files only; reject absolute/.. paths and links."""

    dest_root = Path(dest).resolve()
    members: list[Path] = []
    with tarfile.open(archive_path, "r:*") as tar:
        for member in tar.getmembers():
            name = member.name.replace("\\", "/")
            target = (dest_root / name).resolve()
            if member.issym() or member.islnk():
                raise ValueError(f"refusing link member: {member.name}")
            if not member.isfile():
                continue
            if Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError(f"refusing unsafe member: {member.name}")
            try:
                target.relative_to(dest_root)
            except ValueError as exc:
                raise ValueError(f"refusing escaping member: {member.name}") from exc
            dest_root.mkdir(parents=True, exist_ok=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is not None:
                target.write_bytes(source.read())
                members.append(target)
    return [p.relative_to(dest_root).as_posix() for p in members]


INSTRUMENTED_RE = re.compile(r"Instrumented\s+(?P<fragment>[A-Za-z0-9_.]+)\s")
DUP_THRESHOLD = 0.8


def instrumentation_keys(text: str) -> list[str]:
    return [m.group("fragment") for m in INSTRUMENTED_RE.finditer(text or "")]


def crash_is_duplicate(
    candidate: Mapping[str, Any],
    existing: Sequence[Mapping[str, Any]],
    *,
    threshold: float = DUP_THRESHOLD,
) -> dict[str, Any]:
    """Duplicate when instrumentation-key overlap or crash state ratio >= 0.8."""

    cand_keys = set(candidate.get("instrumentation") or [])
    cand_state = str(candidate.get("crash_state") or "")
    bases = list(existing)
    if not bases:
        return {"duplicate": False, "matches": 0, "total": 0}
    matches = 0
    for item in bases:
        keys = set(item.get("instrumentation") or [])
        key_match = bool(cand_keys & keys)
        state_match = bool(cand_state) and cand_state == str(
            item.get("crash_state") or ""
        )
        if key_match or state_match:
            matches += 1
    ratio = matches / len(bases) if bases else 0.0
    return {
        "duplicate": ratio >= threshold,
        "matches": matches,
        "total": len(bases),
        "ratio": round(ratio, 4),
    }


def dedup_count_ratio(dupes: int, total: int) -> float:
    return round(dupes / total, 4) if total else 0.0


# -- SeedGen2 alignment helper ----------------------------------------------


def alignment_regression(generated: str, spec_doc: str) -> float:
    """Score how much a generated script drifted from the documented spec.

    Cheap lexical proxy: token overlap between the spec's required tokens and
    the generated script; 0 means identical coverage, values are text-free.
    """

    spec_tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", spec_doc or ""))
    gen_tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", generated or ""))
    if not spec_tokens:
        return 0.0
    drift = len(spec_tokens - gen_tokens) / len(spec_tokens)
    return round(min(1.0, drift), 4)


def max_depth_reached(paths: Sequence[Sequence[str]], *, depth_limit: int = 1) -> bool:
    return any(len(p) > depth_limit for p in paths)


def log_scale(value: float) -> float:
    return round(math.log1p(max(0.0, value)), 6)
