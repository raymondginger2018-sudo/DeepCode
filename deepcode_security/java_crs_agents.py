"""Atlantis ``crs-java`` LLM-agent mechanisms (vuli / jazzer-llm / MLLA).

Borrowed from ``aixcc-atlantis/example-crs-webservice/crs-java/crs/``:

* ``vuli.PathManager``: path status enum + failed-prefix pruning + scheduling
  key (least-scheduled harness first, failed paths deprioritised, SARIF first);
* ``vuli`` generator/extender: score-gated acceptance (strict improvement,
  stop at 1.0), per-key iteration cap, line-interval context table expanded to
  method boundaries;
* blob/PoV production contract: the model emits a Python script, we execute it
  in a sandboxed subprocess with a 10 s timeout and read raw bytes from a
  file (no hex contract; hex is only prompt-side input);
* ``jazzer-llm``: stall detection on a corpus directory, leaf-frame weighting
  (if/if-call counts /3 for constructors), prompt builder with hexdump /
  stack-trace caps, ``ast.literal_eval`` bytes-with-size-cap runner;
* content-addressed model cache keyed by ``sha256(prompt + model)``;
* MLLA recursion limits + PoV/crash dedup by callstack similarity.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Path manager (vuli/path_manager.py)
# ---------------------------------------------------------------------------


class PathStatus(IntEnum):
    UNKNOWN = 0
    ANALYZING = 1
    MAY_UNREACHABLE = 2
    REACHABLE = 3
    EXPLOITABLE = 4


ORIGIN_SARIF = "sarif"
ORIGIN_COVERAGE = "coverage"
ORIGIN_BLOB = "blob"


@dataclass
class PathTracker:
    """Failed-prefix pruning + deterministic scheduling over code-point paths."""

    failures: list[tuple[str, ...]] = field(default_factory=list)
    status: dict[tuple[str, ...], PathStatus] = field(default_factory=dict)
    seen: set[tuple[str, ...]] = field(default_factory=set)
    schedule_counts: dict[str, int] = field(default_factory=dict)

    def add(
        self, path: Sequence[str], *, origin: str = ORIGIN_COVERAGE, harness: str = ""
    ) -> bool:
        key = tuple(path)
        if key in self.seen:
            return False
        self.seen.add(key)
        self.status.setdefault(key, PathStatus.UNKNOWN)
        self.schedule_counts[harness] = self.schedule_counts.get(harness, 0)
        return True

    def record_failure(self, path: Sequence[str], at_index: int) -> tuple[str, ...]:
        """Store the prefix up to the last localized code point (inclusive)."""

        prefix = tuple(path[: at_index + 1])
        if prefix and prefix not in self.failures:
            self.failures.append(prefix)
        return prefix

    def is_failed(self, path: Sequence[str]) -> bool:
        key = tuple(path)
        for prefix in self.failures:
            if len(key) < len(prefix):
                continue
            if key[: len(prefix)] == prefix:
                return True
        return False

    def sort_key(
        self, path: Sequence[str], *, origin: str, harness: str
    ) -> tuple[int, int, bool]:
        origin_rank = {ORIGIN_SARIF: 0, ORIGIN_COVERAGE: 1, ORIGIN_BLOB: 2}.get(
            origin, 3
        )
        harness_rank = -self.schedule_counts.get(harness, 0)
        return (origin_rank, harness_rank, self.is_failed(path))

    def pick(self, candidates: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
        if not candidates:
            return None
        ordered = sorted(
            candidates,
            key=lambda c: self.sort_key(
                c.get("path") or [],
                origin=str(c.get("origin") or ""),
                harness=str(c.get("harness") or ""),
            ),
        )
        best = ordered[0]
        harness = str(best.get("harness") or "")
        self.schedule_counts[harness] = self.schedule_counts.get(harness, 0) + 1
        return best


# ---------------------------------------------------------------------------
# Score-gated generator loop + line-interval context table
# ---------------------------------------------------------------------------


def retain_improvement(best_score: float | None, candidate_score: float | None) -> bool:
    """Generator accepts only strict score improvement; score 1.0 means reached."""

    if candidate_score is None:
        return False
    if best_score is None:
        return True
    return candidate_score > best_score


@dataclass
class GeneratorState:
    best_score: float | None = None
    reached: bool = False
    iterations_by_key: dict[tuple[str, int, int], int] = field(default_factory=dict)
    max_iterations: int = 2

    def offer(self, score: float | None, key: tuple[str, int, int]) -> bool:
        accepted = retain_improvement(self.best_score, score)
        if accepted:
            self.best_score = score
            if score is not None and score >= 1.0:
                self.reached = True
        return accepted

    def need_regenerate(self, key: tuple[str, int, int]) -> bool:
        if self.reached:
            return False
        iterations = self.iterations_by_key.get(key, 0)
        if iterations >= self.max_iterations:
            return False
        self.iterations_by_key[key] = iterations + 1
        return True


def merge_ranges(ranges: Sequence[Sequence[int]]) -> list[tuple[int, int]]:
    cleaned = sorted((int(a), int(b)) for a, b in ranges if int(b) >= int(a))
    merged: list[tuple[int, int]] = []
    for start, end in cleaned:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


@dataclass
class CodeTable:
    """What the LLM has seen: file -> merged 1-based line intervals."""

    intervals: dict[str, list[tuple[int, int]]] = field(default_factory=dict)

    def update(self, path: str, ranges: Sequence[Sequence[int]]) -> None:
        current = list(self.intervals.get(path, [])) + [
            (int(a), int(b)) for a, b in ranges
        ]
        self.intervals[path] = merge_ranges(current)

    def whole_file(self, path: str) -> None:
        self.intervals[path] = merge_ranges(
            list(self.intervals.get(path, [])) + [(1, sys.maxsize)]
        )

    def expand_to_boundaries(
        self, path: str, boundaries: Sequence[Sequence[int]]
    ) -> None:
        """Widen each interval to the enclosing function boundary from a parser."""

        new_ranges: list[tuple[int, int]] = []
        for start, end in self.intervals.get(path, []):
            for b_start, b_end in boundaries:
                if start <= int(b_end) and int(b_start) <= end:
                    new_ranges.append((min(start, int(b_start)), max(end, int(b_end))))
        if new_ranges:
            self.intervals[path] = merge_ranges(
                list(self.intervals.get(path, [])) + new_ranges
            )

    def covers(self, path: str, line: int) -> bool:
        return any(start <= line <= end for start, end in self.intervals.get(path, []))


# ---------------------------------------------------------------------------
# Blob / PoV generation contract: model emits Python, we run it, read bytes
# ---------------------------------------------------------------------------

BLOB_TIMEOUT_S = 10
BLOB_MAX_RETRY = 3
BLOB_MAX_BYTES = 2 * 1024 * 1024
BLOB_HEX_PREVIEW_BYTES = 256


def extract_python_block(text: str) -> str:
    blocks = re.findall(r"```python\s*(.*?)```", text or "", re.DOTALL)
    if blocks:
        return blocks[-1].strip()
    fences = re.findall(r"```\s*(.*?)```", text or "", re.DOTALL)
    return fences[-1].strip() if fences else ""


def validate_python_script(script: str) -> dict[str, Any]:
    """Parse-only check before executing in a child process."""

    try:
        ast.parse(script)
    except SyntaxError as exc:
        return {"ok": False, "error": f"syntax error: {exc}"}
    if not script.strip():
        return {"ok": False, "error": "empty script"}
    return {"ok": True}


def run_blob_script(
    response_text: str,
    *,
    timeout_s: int = BLOB_TIMEOUT_S,
    max_bytes: int = BLOB_MAX_BYTES,
    python: str | None = None,
) -> dict[str, Any]:
    """Extract a Python script from the reply, run it isolated, read the blob."""

    script = extract_python_block(response_text)
    check = validate_python_script(script)
    if not check["ok"]:
        return check
    with tempfile.TemporaryDirectory(prefix="dc-blob-") as tmp:
        script_path = Path(tmp) / "gen.py"
        blob_path = Path(tmp) / "blob.bin"
        script_path.write_text(
            script
            + "\nimport sys\nif len(sys.argv) > 1:\n    open(sys.argv[1], 'wb').write(generate_blob())\n",
            encoding="utf-8",
        )
        try:
            proc = subprocess.run(
                [python or sys.executable, "-I", str(script_path), str(blob_path)],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                cwd=tmp,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"script timed out after {timeout_s}s"}
        except OSError as exc:
            return {"ok": False, "error": f"failed to start script: {exc}"}
        if proc.returncode != 0:
            return {
                "ok": False,
                "error": (proc.stderr or proc.stdout or "script failed")[-500:],
            }
        if not blob_path.is_file():
            return {"ok": False, "error": "script did not write the blob file"}
        data = blob_path.read_bytes()
        if not data:
            return {"ok": False, "error": "empty blob"}
        if len(data) > max_bytes:
            return {"ok": False, "error": f"blob exceeds {max_bytes} bytes"}
        return {"ok": True, "blob": data, "script": script}


def parse_literal_bytes(
    output: str, *, max_bytes: int = BLOB_MAX_BYTES
) -> dict[str, Any]:
    """jazzer-llm runner contract: last stdout line is repr(bytes), size-capped."""

    lines = [ln for ln in (output or "").splitlines() if ln.strip()]
    if not lines:
        return {"ok": False, "error": "no output"}
    try:
        value = ast.literal_eval(lines[-1])
    except (ValueError, SyntaxError) as exc:
        return {"ok": False, "error": f"output is not a literal: {exc}"}
    if not isinstance(value, (bytes, bytearray)):
        return {"ok": False, "error": f"expected bytes, got {type(value).__name__}"}
    data = bytes(value)
    if len(data) > max_bytes:
        return {"ok": False, "error": "output too long"}
    return {"ok": True, "blob": data}


def blob_prompt_input(blob: bytes) -> str:
    """Hexdump is prompt-side only: first 256 bytes, ``...`` when longer."""

    sample = blob[:BLOB_HEX_PREVIEW_BYTES].hex()
    return sample + ("..." if len(blob) > BLOB_HEX_PREVIEW_BYTES else "")


# ---------------------------------------------------------------------------
# jazzer-llm: stall detection + leaf-frame weighting + prompt builder
# ---------------------------------------------------------------------------

DEFAULT_TIME_BETWEEN_ENTRIES = 3.0
JAZZER_SEED_LENGTHS = (16, 40)
STUCK_FRAME_SEPARATOR = "==== Stuck Frame ===="
MAX_EXCEPTION_CHARS = 256
MAX_STACK_CHARS = 512
MAX_CORPUS_RANDOM = 4


def is_jazzer_gen_seed(name: str) -> bool:
    return len(name) in JAZZER_SEED_LENGTHS and all(
        c in "0123456789abcdefABCDEF" for c in name
    )


class CorpusObserver:
    """Detect a coverage stall: no new Jazzer-shaped corpus file for N seconds."""

    def __init__(
        self,
        corpus_dir: str | os.PathLike[str],
        *,
        time_between_entries: float = DEFAULT_TIME_BETWEEN_ENTRIES,
    ) -> None:
        self.corpus_dir = Path(corpus_dir)
        self.time_between_entries = float(time_between_entries)
        self.last_entry_time = 0.0
        self.last_corpus_file: Path | None = None

    def scan(self, now: float | None = None) -> list[Path]:
        now = time.time() if now is None else now
        found: list[Path] = []
        if not self.corpus_dir.is_dir():
            return found
        for entry in self.corpus_dir.iterdir():
            if not entry.is_file() or not is_jazzer_gen_seed(entry.name):
                continue
            found.append(entry)
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime > self.last_entry_time:
                self.last_entry_time = mtime
                self.last_corpus_file = entry
        if self.last_entry_time == 0.0 and now:
            self.last_entry_time = now
        return found

    def is_stuck(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return (now - self.last_entry_time) > self.time_between_entries

    def stuck_corpus(self) -> Path | None:
        if self.last_corpus_file is not None:
            return self.last_corpus_file
        files = [
            p
            for p in self.corpus_dir.glob("*")
            if p.is_file() and is_jazzer_gen_seed(p.name)
        ]
        return max(files, key=lambda p: p.stat().st_mtime) if files else None

    def random_corpora(
        self, n: int = MAX_CORPUS_RANDOM, *, rng: random.Random | None = None
    ) -> list[Path]:
        files = [
            p
            for p in self.corpus_dir.glob("*")
            if p.is_file() and is_jazzer_gen_seed(p.name)
        ]
        if not files:
            return []
        chooser = rng or random
        return chooser.choices(files, k=min(len(files), n))


def frame_weight(body: str) -> float:
    """Leaf weighting: 1 + 2*if-count + 1*call-count; constructors /3."""

    if_count = len(re.findall(r"\bif\s*\(", body))
    call_count = len(re.findall(r"[A-Za-z_]\w*\s*\(", body))
    weight = 1 + 2 * if_count + call_count
    if re.search(r"<init>|<clinit>", body):
        weight /= 3.0
    return weight


def pick_leaf_frame(
    frames: Sequence[Mapping[str, Any]], *, rng: random.Random | None = None
) -> Mapping[str, Any] | None:
    """Choose a leaf frame by weight; fall back to the first when sum <= 0."""

    if not frames:
        return None
    weights = [max(0.0, frame_weight(str(f.get("body") or ""))) for f in frames]
    if sum(weights) <= 0:
        return frames[0]
    chooser = rng or random
    return chooser.choices(list(frames), weights=weights, k=1)[0]


def parse_stuck_trace(stdout: str) -> dict[str, Any] | None:
    """Tracer prints JSON after a separator line; parse the tail as JSON."""

    if STUCK_FRAME_SEPARATOR not in (stdout or ""):
        return None
    tail = stdout.rsplit(STUCK_FRAME_SEPARATOR, 1)[1].strip()
    try:
        data = json.loads(tail)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def build_stuck_prompt(
    *,
    corpus: bytes,
    frame_chunk: str,
    exception_message: str | None = None,
    stack_trace: str = "",
) -> str:
    """Prompt: hexdump + stuck method body + capped stack/exception."""

    parts = [
        "We are trying to explore all the code paths in a Java program.",
        f"The byte array parameter passed in was 0x{blob_prompt_input(corpus)}",
    ]
    if exception_message:
        parts.append("Exception occurred: " + exception_message[:MAX_EXCEPTION_CHARS])
    if stack_trace:
        parts.append("Stack trace: " + stack_trace[:MAX_STACK_CHARS])
    parts.append("Execution is stuck in this method:\n" + (frame_chunk or ""))
    parts.append(
        "Respond with just a python script with a function called generate_example that "
        "ignores a single parameter input. It should return bytes."
    )
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Content-addressed model cache (vuli model_manager)
# ---------------------------------------------------------------------------


def cache_key(prompt: str, model: str, params: Mapping[str, Any] | None = None) -> str:
    canonical = json.dumps(
        {"prompt": prompt, "model": model, "params": dict(params or {})}, sort_keys=True
    )
    return "llm-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ModelCache:
    """In-memory + JSON-file-backed cache; corrupt records are dropped."""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path) if path else None
        self.data: dict[str, Any] = {}
        if self.path and self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = loaded
            except (OSError, ValueError):
                self.data = {}

    def get(self, key: str) -> Any | None:
        return self.data.get(key)

    def put(self, key: str, value: Any) -> None:
        if not isinstance(value, (str, int, float, bool, list, dict, type(None))):
            return
        self.data[key] = value
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(
                    json.dumps(self.data, ensure_ascii=False), encoding="utf-8"
                )
            except OSError:
                pass


# ---------------------------------------------------------------------------
# MLLA recursion limits + crash/PoV dedup by callstack similarity
# ---------------------------------------------------------------------------

MLLA_GRAPH_RECURSION_LIMIT = 100
MLLA_CONTEXT_RECURSION_LIMIT = 1000
BGA_MAX_ITERATION = 3
BGA_MAX_RETRIES = 3
BGA_MAX_BLOB_SIZE = 1_048_576
UNKNOWN_ERROR_MAX_RETRIES = 10
MAX_CALLSTACK_LEN = 50
CALLSTACK_SIM_THRESHOLD = 0.1
CALLSTACK_SIM_THRESHOLD_SIMILAR_SANITIZER = 0.25


def callstack_names(stack: str, *, limit: int = MAX_CALLSTACK_LEN) -> list[str]:
    """Extract function-name tokens from a crash stack (top-N frames)."""

    names: list[str] = []
    for line in (stack or "").splitlines():
        m = re.search(
            r"(?:#\d+\s+(?:0x[0-9a-f]+\s+(?:in\s+)?)?|at\s+)([A-Za-z_][\w.:$<>]*)",
            line,
        )
        if not m:
            m = re.match(r"\s*([A-Za-z_][\w.:$<>]*)\s*\(", line)
        if m:
            names.append(m.group(1))
        if len(names) >= limit:
            break
    return names


def callstack_similar(
    a: str,
    b: str,
    *,
    similar_sanitizer: bool = False,
) -> dict[str, Any]:
    """Similar when symmetric-difference fraction of function-name sets is small."""

    set_a = set(callstack_names(a))
    set_b = set(callstack_names(b))
    if not set_a or not set_b:
        return {"similar": False, "score": 1.0, "threshold": CALLSTACK_SIM_THRESHOLD}
    diff = len(set_a ^ set_b) / max(1, len(set_a | set_b))
    threshold = (
        CALLSTACK_SIM_THRESHOLD_SIMILAR_SANITIZER
        if similar_sanitizer
        else CALLSTACK_SIM_THRESHOLD
    )
    return {
        "similar": diff <= threshold,
        "score": round(diff, 4),
        "threshold": threshold,
    }


def dedup_crashes(crashes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Group crashes by sanitizer group + callstack similarity; keep first per group."""

    kept: list[dict[str, Any]] = []
    for crash in crashes:
        stack = str(crash.get("stack") or "")
        sanitizer = str(crash.get("sanitizer") or "")
        duplicate = False
        for existing in kept:
            same_san = str(existing.get("sanitizer") or "") == sanitizer or bool(
                existing.get("similar_sanitizer") and crash.get("similar_sanitizer")
            )
            if (
                same_san
                and callstack_similar(
                    stack, str(existing.get("stack") or ""), similar_sanitizer=same_san
                )["similar"]
            ):
                duplicate = True
                break
        if not duplicate:
            kept.append(dict(crash))
    return kept


# ---------------------------------------------------------------------------
# Java line-hit side channel (javaagent prints [BB] class:line)
# ---------------------------------------------------------------------------

BB_LINE_RE = re.compile(r"^\[BB\]\s+([\w.$]+):(\d+)\s*$", re.MULTILINE)


def parse_bb_lines(output: str) -> list[tuple[str, int]]:
    """Parse ``[BB] class:line`` hits emitted by the javaagent instrumentation."""

    hits: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for match in BB_LINE_RE.finditer(output or ""):
        hit = (match.group(1), int(match.group(2)))
        if hit not in seen:
            seen.add(hit)
            hits.append(hit)
    return hits


def summarize_bb_coverage(
    output: str, *, total_lines: Mapping[str, int] | None = None
) -> dict[str, Any]:
    hits = parse_bb_lines(output)
    classes = sorted({c for c, _ in hits})
    result: dict[str, Any] = {"hits": len(hits), "classes": classes}
    if total_lines is not None:
        covered = {cls: 0 for cls in classes}
        for cls, _line in hits:
            covered[cls] = covered.get(cls, 0) + 1
        total = sum(int(v) for v in total_lines.values()) or 1
        result["line_coverage"] = round(len(hits) / total, 4)
    return result
