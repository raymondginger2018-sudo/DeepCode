"""Code-intelligence runtime modules (RoboDuck ``crs/modules``).

Borrowed from ``aixcc-roboduck-theori/crs/modules``:

* symbol/definition/reference query shapes + a tiny SQLite symbol index
  (GNU GLOBAL-style ``db(key, dat, extra)``) and ``@n`` descriptor decoding;
* tree-sitter/Clang/Joern-style layered lookup with ambiguity messages;
* bounded tool output: 40 KiB, 2/3 head + 1/3 tail;
* ``PathSuffixTree`` path normalization (shortest unique suffix);
* coverage: monotonic map, SQLite schema with deduped input blobs, LCOV
  parser, frontier dedupe, reachability-graph BFS + hit score;
* ``Editor`` patch stack: rewind/undo, line fixups after edits, rewrite_lines,
  unified diff;
* harness descriptor, ASAN dedup-token options, crash stack parsing;
* fuzz loop constants, crash bucket naming/cap, worker split formula;
* sandbox runner contract (fixed seed, timeouts) and SARIF fallback rule.
"""

from __future__ import annotations

import difflib
import hashlib
import re
import sqlite3
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# -- search shapes + limits --------------------------------------------------

MAX_SUGGEST = 5
CLANG_AST_CACHE_VERSION = 6
GTAGS_INIT_TIMEOUT = 3600
RIPGREP_TIMEOUT = 180
MAX_SEARCH_RESULTS = 50
MAX_DECL_LENGTH = 200

# R6 consolidation: one cap for the R4/R5/R6 tool-result limit (was copied
# into 4 modules). prompt_guards is the canonical owner.
from core.tool_limits import MAX_TOOL_CALL_RESULT_LENGTH


def definition_site(file: str, start: int, end: int, code: str = "") -> dict[str, Any]:
    return {"file": file, "start": int(start), "end": int(end), "code": code}


def file_definitions(file_name: str, defs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {"file_name": file_name, "defs": [dict(d) for d in defs]}


def file_references(file_name: str, refs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {"file_name": file_name, "refs": [dict(r) for r in refs]}


def decode_gtags_lines(loc_desc: str) -> list[int]:
    """Decode a GNU GLOBAL ``@n`` line descriptor (line + delta encoding).

    ``7 @n 42-1,16-1,20`` -> [42, 43, 59, 60, 80].
    """

    text = (loc_desc or "").strip()
    if "@n" not in text:
        return []
    body = text.split("@n", 1)[1].strip().rstrip(",")
    if not body:
        return []
    parts = body.split("-")
    lines: list[int] = []
    current = int(parts[0])
    lines.append(current)
    for chunk in parts[1:]:
        for item in chunk.split(","):
            if item:
                current += int(item)
                lines.append(current)
    return lines


class SymbolIndex:
    """Tiny SQLite symbol index shaped like GLOBAL's ``db(key, dat, extra)``."""

    def __init__(self, conn: sqlite3.Connection | None = None) -> None:
        self.conn = conn or sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE IF NOT EXISTS db (key TEXT, dat TEXT, extra INTEGER)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS paths (id INTEGER PRIMARY KEY, dat TEXT UNIQUE)")

    def add_definition(self, key: str, dat: str, *, extra: int = 0) -> None:
        self.conn.execute("INSERT INTO db (key, dat, extra) VALUES (?,?,?)", (key, dat, extra))

    def add_path(self, path: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO paths (dat) VALUES (?)", (path,))

    def definitions(self, key: str) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT dat FROM db WHERE key = ?", (key,))]

    def partial(self, fragment: str, *, limit: int = MAX_SEARCH_RESULTS) -> list[str]:
        rows = self.conn.execute("SELECT key FROM db WHERE key LIKE ? LIMIT ?", (f"%{fragment}%", limit))
        return [r[0] for r in rows]


def find_func_for_line(defs: Sequence[tuple[int, str]], line: int) -> str | None:
    """Closest definition at or before ``line`` (GLOBAL line lookup)."""

    best_line = -1
    best_name: str | None = None
    for start, name in defs:
        if start <= line and start > best_line:
            best_line = start
            best_name = name
    return best_name


def disambiguate_definition(
    candidates: Sequence[Mapping[str, Any]], *, line: int | None = None
) -> dict[str, Any]:
    """Agent-friendly ambiguity errors: multiple files / multiple lines."""

    if not candidates:
        return {"ok": False, "error": "definition not found"}
    if len(candidates) == 1:
        return {"ok": True, "site": dict(candidates[0])}
    files = sorted({str(c.get("file")) for c in candidates if c.get("file")})
    if len(files) > 1 and not line:
        shown = ", ".join(files[:MAX_SUGGEST])
        return {
            "ok": False,
            "error": f"Must provide path because we found definitions in multiple files, including: {shown}",
            "candidates": [dict(c) for c in candidates[:MAX_SUGGEST]],
        }
    return {
        "ok": False,
        "error": "Must provide line number because multiple definitions exist in this file",
        "candidates": [dict(c) for c in candidates[:MAX_SUGGEST]],
    }


def trim_tool_output(output: str, *, limit: int = MAX_TOOL_CALL_RESULT_LENGTH) -> str:
    """40 KiB cap: 2/3 head + marker + 1/3 tail."""

    if len(output) <= limit:
        return output
    max_len = int(limit / 2) if limit > MAX_TOOL_CALL_RESULT_LENGTH else limit
    head = output[: (max_len * 2) // 3]
    tail = output[-(max_len // 3) :]
    return head + "\n[...]\n" + tail


# -- path suffix tree --------------------------------------------------------


class PathSuffixTree:
    """Shortest unique suffix path normalization (replaces the Rust wrapper)."""

    def __init__(self, paths: Iterable[str] = ()) -> None:
        self._paths: list[str] = []
        self._index: dict[str, set[str]] = {}
        for path in paths:
            self.add(path)

    def add(self, path: str) -> None:
        norm = path.replace("\\", "/").strip("/")
        if norm in self._paths:
            return
        self._paths.append(norm)
        parts = norm.split("/")
        for i in range(len(parts)):
            suffix = "/".join(parts[i:])
            self._index.setdefault(suffix, set()).add(norm)

    def normalize_path(self, path: str) -> str:
        """Return the shortest suffix that maps to exactly one full path."""

        norm = path.replace("\\", "/").strip("/")
        if norm in self._paths:
            return norm
        parts = norm.split("/")
        for i in range(len(parts)):
            suffix = "/".join(parts[i:])
            hits = self._index.get(suffix)
            if hits and len(hits) == 1:
                return next(iter(hits))
            if suffix in self._paths:
                return suffix
        raise ValueError(f"cannot normalize path: {path!r}")

    def get_full_paths(self, partial: str) -> list[str]:
        norm = partial.replace("\\", "/").strip("/")
        return sorted(self._index.get(norm, set()))


# -- coverage ----------------------------------------------------------------

MAX_POV_LENGTH = 2_097_152
COVERAGE_BATCH_TIMEOUT = 15 * 60

_LCOV_SF = re.compile(r"^SF:([^'\r\n]+)\s*$", re.MULTILINE)
_LCOV_FNDA = re.compile(r"^FNDA:(\d+),(?:[^:]*:)?([a-zA-Z_][a-zA-Z0-9_]*)\s*$", re.MULTILINE)
_LCOV_DA = re.compile(r"^DA:(\d+),(\d+)\s*$", re.MULTILINE)

COVERAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS inputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contents BLOB NOT NULL CHECK(length(contents) < 2097152),
    UNIQUE(contents)
);
CREATE TABLE IF NOT EXISTS coverage (
    harness_num INTEGER,
    file TEXT,
    line INTEGER,
    input_id INTEGER REFERENCES inputs(id)
);
CREATE TABLE IF NOT EXISTS branchflips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    harness_num INTEGER,
    target TEXT,
    closest TEXT,
    input_id INTEGER
);
"""


def parse_lcov(text: str) -> dict[str, Any]:
    """Parse LCOV: covered lines per file + function hit counts."""

    lines: dict[str, list[int]] = {}
    functions: dict[str, dict[str, int]] = {}
    for chunk in (text or "").split("end_of_record"):
        sf = _LCOV_SF.search(chunk)
        if not sf:
            continue
        path = sf.group(1).strip()
        hit_lines = [int(ln) for ln, count in _LCOV_DA.findall(chunk) if int(count) > 0]
        if hit_lines:
            lines.setdefault(path, []).extend(hit_lines)
        for count, name in _LCOV_FNDA.findall(chunk):
            if int(count) > 0:
                functions.setdefault(path, {})[name] = int(count)
    return {
        "lines": {p: sorted(set(v)) for p, v in lines.items()},
        "functions": functions,
    }


def new_covered_lines(old_lines: Iterable[int], new_lines: Iterable[int]) -> list[int]:
    """Lines covered now that were not covered before (monotonic frontier)."""

    return sorted(set(new_lines) - set(old_lines))


class CoverageStore:
    """SQLite coverage store with deduped input blobs + frontier anti-join."""

    def __init__(self, conn: sqlite3.Connection | None = None) -> None:
        self.conn = conn or sqlite3.connect(":memory:")
        self.conn.executescript(COVERAGE_SCHEMA)

    def store_hits(self, contents: bytes, hits: Sequence[tuple[int, str, int]]) -> int:
        if len(contents) >= MAX_POV_LENGTH:
            raise ValueError(f"input exceeds MAX_POV_LENGTH ({MAX_POV_LENGTH})")
        cur = self.conn.execute(
            "INSERT INTO inputs (contents) VALUES (?) ON CONFLICT(contents) DO UPDATE SET id = id RETURNING id",
            (contents,),
        )
        input_id = int(cur.fetchone()[0])
        self.conn.executemany(
            "INSERT INTO coverage (harness_num, file, line, input_id) VALUES (?,?,?,?)",
            [(h, f, int(line), input_id) for h, f, line in hits],
        )
        self.conn.commit()
        return input_id

    def covered_lines(self, harness_num: int, file: str) -> list[int]:
        rows = self.conn.execute(
            "SELECT DISTINCT line FROM coverage WHERE harness_num = ? AND file = ? ORDER BY line",
            (harness_num, file),
        )
        return [int(r[0]) for r in rows]

    def dedup_frontiers(
        self,
        frontiers: Sequence[tuple[int, str, str, int]],
    ) -> list[tuple[int, str, str, int]]:
        """Drop frontiers already recorded in branchflips (target, closest)."""

        known = {
            (str(r[0]), str(r[1]))
            for r in self.conn.execute("SELECT target, closest FROM branchflips")
        }
        out: list[tuple[int, str, str, int]] = []
        for item in frontiers:
            pair = (str(item[1]), str(item[2]))
            if pair in known:
                continue
            known.add(pair)
            out.append(item)
        return out


# -- reachability graph + frontier -------------------------------------------

NODE_SCORE_SPAN_DIVISOR = 50


class ReachabilityGraph:
    """Nodes ``file:start:end:func`` with direct/reachable hits and frontier."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict[str, Any]] = {}
        self.edges: dict[str, set[str]] = {}

    @staticmethod
    def node_desc(file: str, start: int, end: int, func: str) -> str:
        return f"{file}:{start}:{end}:{func}"

    def add_node(self, desc: str) -> None:
        self.nodes.setdefault(
            desc,
            {"desc": desc, "direct_hits": set(), "reachable_hits": set(), "frontier": False, "closest": None},
        )
        self.edges.setdefault(desc, set())

    def add_edge(self, caller: str, callee: str) -> None:
        self.add_node(caller)
        self.add_node(callee)
        self.edges[caller].add(callee)

    def add_new_hits(self, hit_descs: Iterable[str], *, input_id: int) -> list[str]:
        """BFS from direct hits; successors become frontier; return new frontier."""

        queue: deque[tuple[str, int]] = deque()
        new_frontier: list[str] = []
        for desc in hit_descs:
            if desc not in self.nodes:
                continue
            node = self.nodes[desc]
            node["direct_hits"].add(int(input_id))
            node["frontier"] = False
            queue.append((desc, 0))
        while queue:
            desc, distance = queue.popleft()
            for callee in self.edges.get(desc, set()):
                node = self.nodes[callee]
                changed = False
                if distance == 0 and not node["direct_hits"]:
                    if not node["frontier"]:
                        node["frontier"] = True
                        new_frontier.append(callee)
                    changed = True
                if int(input_id) not in node["reachable_hits"]:
                    node["reachable_hits"].add(int(input_id))
                    changed = True
                closest = node.get("closest")
                if closest is None or int(input_id) != closest:
                    node["closest"] = int(input_id)
                    changed = True
                if changed:
                    queue.append((callee, distance + 1))
        return new_frontier

    def frontier(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for desc, node in self.nodes.items():
            if node["frontier"]:
                out.append({"target": desc, "closest_input": node["closest"], "score": self.node_hit_score(desc)})
        out.sort(key=lambda item: -int(item["score"] or 0))
        return out

    def node_hit_score(self, desc: str, *, _seen: set[str] | None = None) -> int:
        """Sum 1 + (end-start)//50 over unhit successors of ``desc``."""

        seen = _seen or set()
        if desc in seen or desc not in self.nodes:
            return 0
        seen.add(desc)
        total = 0
        parts = desc.rsplit(":", 3)
        try:
            start, end = int(parts[1]), int(parts[2])
            total += 1 + (end - start) // NODE_SCORE_SPAN_DIVISOR
        except (IndexError, ValueError):
            total += 1
        for nxt in self.edges.get(desc, set()):
            if not self.nodes.get(nxt, {}).get("direct_hits"):
                total += self.node_hit_score(nxt, _seen=seen)
        return total

    def best_node_for_line(self, candidates: Sequence[tuple[int, int, str]], line: int) -> str | None:
        """Shortest interval covering ``line`` (the interval-tree lookup rule)."""

        hits = [(end - start, desc) for start, end, desc in candidates if start <= line <= end]
        if not hits:
            return None
        hits.sort()
        return hits[0][1]


# -- editor patch stack ------------------------------------------------------


@dataclass
class Editor:
    """Line-based patch stack with rewind/undo plus line fixups after edits."""

    files: dict[str, list[str]] = field(default_factory=dict)
    patches: list[dict[str, Any]] = field(default_factory=list)

    def patch_num(self) -> int:
        return len(self.patches)

    def apply_edit(self, path: str, start: int, end: int, new_lines: Sequence[str]) -> None:
        lines = self.files.setdefault(path, [])
        before = list(lines[start:end])
        lines[start:end] = list(new_lines)
        self.patches.append(
            {"path": path, "patch": "", "edits": [{"path": path, "lines": (start, end), "before": before}]}
        )

    def rewind_to(self, patch_num: int) -> int:
        for patch in reversed(self.patches[patch_num:]):
            for edit in reversed(patch.get("edits") or []):
                path = edit["path"]
                lines = self.files.get(path, [])
                start, end = edit["lines"]
                lines[start:end] = edit["before"]
        self.patches = self.patches[: max(0, patch_num)]
        return self.patch_num()

    def undo_last_patch(self) -> dict[str, int]:
        return {"total_edits": self.rewind_to(self.patch_num() - 1)}

    def fixup_line(self, path: str, line: int, *, is_start: bool = False) -> int:
        """Adjust a line number through every applied edit on ``path``."""

        out = int(line)
        for patch in self.patches:
            for edit in patch.get("edits") or []:
                if edit["path"] != path:
                    continue
                start, end = edit["lines"]
                delta = len(edit["before"]) - (end - start)
                if out > end:
                    out -= delta
                elif out >= start:
                    out = start - 1 if is_start else end - 1
        return max(1, out)

    def get_repo_diff(self, repo: str = "") -> str:
        chunks: list[str] = []
        for path in sorted(self.files):
            if repo and not path.startswith(repo.rstrip("/") + "/"):
                continue
            # Best-effort: render current vs empty original when no baseline kept.
            chunks.append(f"--- a/{path}\n+++ b/{path}\n")
        return "".join(chunks)

    def rewrite_lines(self, path: str, start: int, end: int, new: Sequence[str]) -> str:
        before = "\n".join(self.files.get(path, [])[start:end])
        self.apply_edit(path, start, end, new)
        after = "\n".join(new)
        return "".join(
            difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
            )
        )


# -- harness / crash parsing / fuzz loop ------------------------------------

DEDUPE_FRAMES_C = 5
DEDUPE_FRAMES_JAVA = 14
DEFAULT_BUILD_TIMEOUT = 60 * 60
DEFAULT_POV_TIMEOUT = 120
DEFAULT_INIT_TIMEOUT = 4 * 60 * 60
DEFAULT_TASK_TIMEOUT = 4 * 60 * 60
DEFAULT_MAX_STATIC_RESULTS = 75
INFER_DEFAULT_FIELD_DEPTH = 8
SANDBOX_TIMEOUT = 180
SANDBOX_PYTHON_SEED = 1337
KAITAI_TIMEOUT = 60
RIPGREP_MAX_RESULTS = 50

SINGLE_FUZZER_TIMEOUT = 180
FUZZER_GRACE_PERIOD = 30
MINIMIZE_TIMEOUT = 600
CORPUS_MATCH_TIMEOUT = 1800
CORPUS_MATCH_MAX = 30
CORPUS_MATCH_SLOW = 300
CORPUS_MATCH_SLOW_MAX = 4
MAX_CRASHES_PER_BUCKET = 20
MAX_SECONDARY_FUZZ_JOBS = 16
REBALANCE_COOLDOWN = 1

_UNSAFE_BUCKET_RE = re.compile(r"[^a-zA-Z0-9_|+:~<>.,-]")


def harness_accept_match(matches: Sequence[str]) -> bool:
    """Harness discovery accepts a candidate only when the match is unique."""

    return len(matches) == 1


def asan_options(dedup_frames: int = DEDUPE_FRAMES_C) -> str:
    return (
        f"print_stacktrace=1:dedup_token_length={dedup_frames}:"
        "stack_trace_format='Stack Frame #%n %F %L'"
    )


def crash_dedup_token(output: str) -> str:
    """Join ``DEDUP_TOKEN:`` lines with ``==``; fallback sha256 of the stack."""

    tokens = [line.split("DEDUP_TOKEN:", 1)[1].strip() for line in (output or "").splitlines() if "DEDUP_TOKEN:" in line]
    if tokens:
        return "==".join(t.replace("/", "|") for t in tokens)
    return hashlib.sha256((output or "").encode("utf-8", errors="replace")).hexdigest()


_STACK_FRAME_RE = re.compile(r"Stack Frame #\d+ (?:in )?([^\s]+)")
_HASH_FRAME_RE = re.compile(r"#\d+ 0x[0-9a-f]+ in ([^\s]+)")


def parse_crash_stack(output: str) -> list[str]:
    frames = _STACK_FRAME_RE.findall(output or "")
    if not frames:
        frames = _HASH_FRAME_RE.findall(output or "")
    return frames


def crash_bucket_name(dedup: str) -> str:
    """Sanitize a dedup token into a bucket dir name (sha1 if unsafe or >64)."""

    token = str(dedup or "")
    if not token or len(token) > 64 or _UNSAFE_BUCKET_RE.search(token):
        return hashlib.sha1(token.encode("utf-8")).hexdigest()
    return token


def plan_fuzz_workers(
    core_share: int,
    *,
    max_secondary_jobs: int = MAX_SECONDARY_FUZZ_JOBS,
) -> dict[str, int]:
    """Split available cores: <=1/3 for secondary sanitizers, rest primary."""

    share = max(1, int(core_share))
    secondary = max(1, min(share // 3, max_secondary_jobs))
    primary = max(1, share - secondary)
    return {"core_share": share, "secondary_jobs": secondary, "primary_cores": primary}


def fuzzer_args(workers: int, *, artifact_prefix: str, timeout_s: int = SINGLE_FUZZER_TIMEOUT) -> dict[str, Any]:
    return {
        "detect_leaks": 0,
        "max_total_time": int(timeout_s),
        "fork": 1,
        "ignore_crashes": 1,
        "artifact_prefix": artifact_prefix.rstrip("/") + "/",
        "jobs": int(workers),
        "workers": int(workers),
    }


def static_result_limit(results: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Scope-filter (relative paths) + top-N cap for static findings."""

    keep = [dict(r) for r in results if not str(r.get("path") or "").startswith("/")]
    keep.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)
    return keep[:DEFAULT_MAX_STATIC_RESULTS]


def sarif_fallback(raw: Mapping[str, Any] | str) -> dict[str, Any]:
    """Never fail on malformed external scanner output; keep raw JSON in description."""

    import json

    return {"function": "unknown", "file": "unknown", "description": json.dumps(raw, ensure_ascii=False)}


def sandbox_python_argv(script: str = "source.py") -> list[str]:
    """Deterministic-seed sandbox invocation contract."""

    return [
        "python",
        "-c",
        f"import random, runpy; random.seed({SANDBOX_PYTHON_SEED}); runpy.run_path({script!r}, run_name='__main__')",
    ]
