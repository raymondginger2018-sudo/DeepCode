"""Light code model, YAML-fence report parser, and eval sampling/labeling.

Borrowed from RoboDuck ``crs/analysis/`` + ``crs/eval/``:

* byte-offset ↔ line index with ``bisect`` and a tiny VFS interface;
* lightweight function extraction (brace balance) + cheap member filtering
  (empty body, >50KB, duplicate body, fuzzer entry points, ≤4 trivial lines);
* tolerant ```yaml-fenced report parser (summary / actions / sinks / vulns /
  invariants) that ignores empty objects instead of raising;
* double-pass conservative labeling (two independent analyzers must BOTH
  accept; any rejection marks false);
* deterministic sampling (``--samples/--seed``), probability threshold 0.8,
  balanced true/false sampling, and a streaming P² quantile estimator with a
  0.1 global score gate for downstream triage.
"""

from __future__ import annotations

import bisect
import random
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Byte ↔ line index + VFS
# ---------------------------------------------------------------------------


@dataclass
class SourceFile:
    path: str
    source: bytes
    line_starts: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.line_starts:
            self.line_starts = _line_starts(self.source)

    def offset_to_line(self, offset: int) -> int:
        """0-based line for a byte offset."""

        idx = bisect.bisect_right(self.line_starts, max(0, offset)) - 1
        return max(0, idx)

    def line_to_range(self, line: int) -> tuple[int, int]:
        line = max(0, min(line, len(self.line_starts) - 1))
        start = self.line_starts[line]
        end = self.line_starts[line + 1] if line + 1 < len(self.line_starts) else len(self.source)
        return start, end

    def range_to_lines(self, start: int, end: int) -> tuple[int, int]:
        """1-based inclusive (start_line, end_line) for a byte range."""

        a = self.offset_to_line(start)
        last = max(0, len(self.source) - 1) if self.source else 0
        b = self.offset_to_line(max(start, min(end - 1, last)))
        return a + 1, b + 1

    def text(self) -> str:
        return self.source.decode("utf-8", errors="replace")


def _line_starts(data: bytes) -> list[int]:
    starts = [0]
    for idx, byte in enumerate(data):
        if byte == 0x0A:
            starts.append(idx + 1)
    return starts


class VFS:
    """Minimal virtual file system (dict path -> bytes)."""

    def __init__(self, files: Mapping[str, bytes] | None = None) -> None:
        self._files: dict[str, bytes] = dict(files or {})

    def add(self, path: str, data: bytes | str) -> None:
        self._files[path] = data.encode("utf-8") if isinstance(data, str) else data

    def read(self, path: str) -> bytes:
        return self._files[path]

    def paths(self) -> list[str]:
        return sorted(self._files)

    def filtered_paths(self, language: str = "") -> list[str]:
        if language in ("c", "c++"):
            exts: tuple[str, ...] = (".c",)
        elif language == "jvm":
            exts = (".java",)
        else:
            exts = (".c", ".java")
        return [
            p
            for p in self.paths()
            if p.endswith(exts)
            and "/test" not in p
            and not p.startswith("test/")
        ]


# ---------------------------------------------------------------------------
# Lightweight function extraction (brace balance) + filtering
# ---------------------------------------------------------------------------

TRIVIAL_RE = re.compile(r"^[^\[(*@>]*$")
MAX_BODY_BYTES = 50_000
FUZZER_ENTRIES = (b"LLVMFuzzerTestOneInput", b"fuzzerTestOneInput")

_FUNC_SIG_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:[\w:*&<>]+[ \t]+)+[*&\s]*(?P<name>[A-Za-z_]\w*)\s*\((?P<args>[^;{}()]*)\)\s*(?P<brace>\{|\n\s*\{)",
)


@dataclass
class FunctionInfo:
    name: str
    start_line: int  # 1-based
    end_line: int
    body: str
    args: str = ""
    trivial: bool = False


def extract_functions(source: str, *, max_functions: int = 500) -> list[FunctionInfo]:
    """Brace-balanced extraction of top-level-ish C/Java style functions."""

    text = source or ""
    out: list[FunctionInfo] = []
    for match in _FUNC_SIG_RE.finditer(text):
        name = match.group("name")
        if name in {"if", "for", "while", "switch", "catch", "return", "sizeof"}:
            continue
        brace_pos = text.find("{", match.start())
        if brace_pos < 0:
            continue
        depth = 0
        end = -1
        for idx in range(brace_pos, len(text)):
            ch = text[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = idx
                    break
        if end < 0:
            continue
        body = text[brace_pos : end + 1]
        start_line = text.count("\n", 0, match.start("name")) + 1
        end_line = text.count("\n", 0, end) + 1
        inner = body[1:-1].strip()
        trivial = (end_line - start_line + 1) <= 4 and bool(TRIVIAL_RE.match(inner))
        out.append(
            FunctionInfo(
                name=name,
                start_line=start_line,
                end_line=end_line,
                body=body,
                args=match.group("args").strip(),
                trivial=trivial,
            )
        )
        if len(out) >= max_functions:
            break
    return out


def filter_members(
    functions: Sequence[FunctionInfo],
    *,
    min_lines: int = 0,
) -> list[FunctionInfo]:
    """Drop empty/oversized/duplicate/fuzzer-entry/trivial members cheaply."""

    seen: set[bytes] = set()
    out: list[FunctionInfo] = []
    for fn in functions:
        body = fn.body.strip()
        stripped = body.strip("{} \t\r\n")
        if not stripped:
            continue
        if len(body.encode("utf-8", errors="replace")) > MAX_BODY_BYTES:
            continue
        body_bytes = body.encode("utf-8", errors="replace")
        if body_bytes in seen:
            continue
        if fn.name.encode() in FUZZER_ENTRIES:
            continue
        if fn.trivial:
            continue
        if min_lines and (fn.end_line - fn.start_line + 1) < min_lines:
            continue
        seen.add(body_bytes)
        out.append(fn)
    return out


# ---------------------------------------------------------------------------
# YAML-fenced report parser
# ---------------------------------------------------------------------------

_BOOL_LUT = {
    "yes": True,
    "no": False,
    "true": True,
    "false": False,
    "True": True,
    "False": False,
}
_YAML_FENCE_RE = re.compile(r"```yaml(.*?)```", re.DOTALL | re.MULTILINE)
_TOP_KEY_RE = re.compile(r"^([^:\s]+):", re.MULTILINE)


def parse_yaml_fence(body: str) -> str:
    match = _YAML_FENCE_RE.search(body or "")
    if match is None:
        raise ValueError("no YAML block found")
    return match.group(1).strip()


def parse_report(body: str) -> dict[str, Any]:
    """Parse summary/actions/sinks/vulns/invariants without PyYAML."""

    content = parse_yaml_fence(body)
    keys = [(m.start(), m.end(), m.group(1)) for m in _TOP_KEY_RE.finditer(content)]
    report: dict[str, Any] = {"summary": "", "actions": [], "sinks": [], "vulns": [], "invariants": []}
    for idx, (start, end, name) in enumerate(keys):
        block_end = keys[idx + 1][0] if idx + 1 < len(keys) else len(content)
        block = content[end:block_end].strip()
        if name == "summary":
            report["summary"] = block.strip()
        elif name == "actions":
            report["actions"] = [
                line.strip().lstrip("-").strip() for line in block.splitlines() if line.lstrip().startswith("-")
            ]
        elif name in ("sinks", "vulns", "invariants"):
            items: list[dict[str, str]] = []
            current: dict[str, str] = {}
            for line in block.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("- "):
                    if current:
                        items.append(current)
                    current = {}
                    stripped = stripped[2:].strip()
                if ":" in stripped:
                    k, v = stripped.split(":", 1)
                    current[k.strip()] = v.strip().strip('"').strip("'")
            if current:
                items.append(current)
            cleaned = [item for item in items if item]
            if name in ("vulns", "invariants"):
                for item in cleaned:
                    if "found" in item and isinstance(item["found"], str):
                        parsed_bool = parse_bool(item["found"])
                        if parsed_bool is not None:
                            item["found"] = parsed_bool
            report[name] = cleaned
    return report


def parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    return _BOOL_LUT.get(str(value).strip())


def parse_vuln_block(block: str) -> list[dict[str, Any]]:
    """Parse a multi-function ``vulns:`` block (sanitizer|name|category, found, functions)."""

    out: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_functions = False
    for raw in (block or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("- "):
            if current:
                out.append(current)
            current = {"name": "", "found": None, "functions": []}
            in_functions = False
            line = line[2:].strip()
            current.update(_kv(line))
            continue
        if current is None:
            continue
        if line.startswith("functions:"):
            in_functions = True
            continue
        if in_functions:
            if line in ("|", ">"):
                continue
            current["functions"].append(line.lstrip("- ").strip())
            continue
        current.update(_kv(line))
    if current:
        out.append(current)
    for item in out:
        found = item.get("found")
        if isinstance(found, str):
            item["found"] = parse_bool(found)
    return out


def _kv(line: str) -> dict[str, Any]:
    if ":" not in line:
        return {}
    k, v = line.split(":", 1)
    k = k.strip()
    v = v.strip()
    if k == "sanitizer":
        k = "name"
    return {k: v}


# ---------------------------------------------------------------------------
# Double-pass conservative labeling + sampling
# ---------------------------------------------------------------------------

DEFAULT_SAMPLES = 100
MIN_VULN_SCORE = 0.8
GLOBAL_SCORE_THRESHOLD = 0.1
VULN_SCORE_QUANTILE = 0.80


def label_cluster(analyzers: Sequence[Any], report: Mapping[str, Any]) -> dict[str, Any]:
    """Two-pass conservative label: both analyzers accept -> True; any reject/None -> False."""

    if len(analyzers) < 2:
        raise ValueError("double-pass labeling requires at least two analyzers")
    verdicts: list[bool] = []
    for analyzer in analyzers:
        result = analyzer(report)
        if result is None or result is False:
            verdicts.append(False)
            return {"label": False, "verdicts": verdicts, "decided_by": "first_reject"}
        verdicts.append(True)
    return {"label": True, "verdicts": verdicts, "decided_by": "both_accept"}


def sample_items(
    items: Sequence[Any],
    samples: int = DEFAULT_SAMPLES,
    *,
    seed: int | None = None,
    shuffle_first: bool = True,
) -> list[Any]:
    """Deterministic sampling helper (``--samples/--seed``)."""

    rng = random.Random(seed)
    pool = list(items)
    if shuffle_first:
        rng.shuffle(pool)
    return pool[: max(0, min(len(pool), int(samples)))]


def balanced_sample(
    trues: Sequence[Any],
    falses: Sequence[Any],
    samples: int = DEFAULT_SAMPLES,
    *,
    seed: int | None = None,
) -> list[Any]:
    """Half true / half false sampling (less true count leaves room for more falses)."""

    rng = random.Random(seed)
    t_pool = list(trues)
    f_pool = list(falses)
    rng.shuffle(t_pool)
    rng.shuffle(f_pool)
    t_take = min(len(t_pool), samples // 2)
    f_take = min(len(f_pool), max(0, samples - t_take))
    chosen = t_pool[:t_take] + f_pool[:f_take]
    rng.shuffle(chosen)
    return chosen


# ---------------------------------------------------------------------------
# Probability scoring from logprobs + streaming quantile
# ---------------------------------------------------------------------------


def normalize_logprobs(token_logprobs: Mapping[str, float]) -> dict[str, float]:
    """``{token: logprob}`` -> normalized probabilities (exp then renormalize)."""

    import math

    probs = {tok: math.exp(float(lp)) for tok, lp in token_logprobs.items()}
    total = sum(probs.values())
    if total <= 0:
        return {tok: 0.0 for tok in probs}
    return {tok: p / total for tok, p in probs.items()}


def vuln_score_decision(
    token_logprobs: Mapping[str, float],
    *,
    likely_tokens: Sequence[str] = ("likely", "yes", "true"),
    threshold: float = MIN_VULN_SCORE,
) -> dict[str, Any]:
    probs = normalize_logprobs(token_logprobs)
    likely = sum(probs.get(tok, 0.0) for tok in likely_tokens)
    return {
        "probabilities": {k: round(v, 6) for k, v in probs.items()},
        "likely": round(likely, 6),
        "above_threshold": likely >= threshold,
        "threshold": threshold,
    }


def debug_feedback(expected: bool, predicted: bool, confidence: float, best: str = "likely") -> str:
    """Diagnostic message for a mis-scored sample (never changes the verdict)."""

    outcome = "You are correct!" if expected == predicted else "You are incorrect, but no worries!"
    return (
        f'You used \'logprobs\' during your last message, and we observed your probability '
        f'of predicting "{best}" was {confidence:.3f}.\n{outcome} '
        "Explain your reasoning briefly."
    )


class P2Quantile:
    """Streaming P² quantile estimator (5 markers); small-n falls back to sorted."""

    def __init__(self, q: float = VULN_SCORE_QUANTILE) -> None:
        self.q = q
        self.count = 0
        self.sample: list[float] = []
        self.h: list[float] = [0.0] * 5
        self.n: list[int] = [0, 1, 2, 3, 4]
        self.np: list[float] = [0, 1, 2, 3, 4]
        self.dn: list[float] = [0, 0.5 * q, q, 0.5 * (1 + q), 1]

    def add(self, value: float) -> float:
        v = float(value)
        self.count += 1
        if self.count <= 5:
            self.sample.append(v)
            self.sample.sort()
            self.h[: self.count] = self.sample
            return self.current_threshold()
        if self.count == 6:
            self.h = [self.sample[0], self.sample[1], self.sample[2], self.sample[3], self.sample[4]]
            self.n = [1, 2, 3, 4, 5]
            self.np = [1, 1 + 2 * self.q, 1 + 4 * self.q, 3 + 2 * self.q, 5]
        self._update(v)
        return self.current_threshold()

    def _update(self, v: float) -> None:
        if v < self.h[0]:
            self.h[0] = v
            k = 1
        elif v >= self.h[4]:
            self.h[4] = v
            k = 3
        else:
            k = 1
            while k < 4 and v >= self.h[k]:
                k += 1
            k -= 1
        for i in range(k + 1, 5):
            self.n[i] += 1
        for i in range(5):
            self.np[i] += self.dn[i]
        for i in range(1, 4):
            d = self.np[i] - self.n[i]
            if (d >= 1 and self.n[i + 1] - self.n[i] > 1) or (
                d <= -1 and self.n[i - 1] - self.n[i] < -1
            ):
                step = 1 if d >= 0 else -1
                cand = self._parabolic(i, step)
                if self.h[i - 1] < cand < self.h[i + 1]:
                    self.h[i] = cand
                else:
                    self.h[i] = self._linear(i, step)
                self.n[i] += step

    def _parabolic(self, i: int, step: int) -> float:
        n1, n2, n3 = self.n[i - 1], self.n[i], self.n[i + 1]
        h1, h2, h3 = self.h[i - 1], self.h[i], self.h[i + 1]
        return h2 + (step / (n3 - n1)) * (
            (n2 - n1 + step) * (h3 - h2) / (n3 - n2)
            + (n3 - n2 - step) * (h2 - h1) / (n2 - n1)
        )

    def _linear(self, i: int, step: int) -> float:
        return self.h[i] + step * (self.h[i + step] - self.h[i]) / (self.n[i + step] - self.n[i])

    def current_threshold(self) -> float:
        if self.count <= 5:
            if not self.sample:
                return 0.0
            idx = min(len(self.sample) - 1, int(self.q * (len(self.sample) - 1)))
            return self.sample[idx]
        return self.h[2]


@dataclass
class ScoreGate:
    """Admit a report only if it exceeds the running quantile AND the global floor."""

    quantile: P2Quantile = field(default_factory=P2Quantile)
    global_threshold: float = GLOBAL_SCORE_THRESHOLD
    admitted: int = 0
    rejected: int = 0

    def offer(self, score: float) -> bool:
        threshold = self.quantile.add(score)
        ok = score > self.global_threshold and score >= threshold
        if ok:
            self.admitted += 1
        else:
            self.rejected += 1
        return ok


# ---------------------------------------------------------------------------
# Eval DB schema
# ---------------------------------------------------------------------------

EVAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    last_model TEXT DEFAULT '',
    label INTEGER
);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_uuid TEXT DEFAULT '',
    project_name TEXT DEFAULT '',
    function TEXT DEFAULT '',
    file TEXT DEFAULT '',
    description TEXT DEFAULT '',
    source TEXT DEFAULT '',
    function_range TEXT DEFAULT '',
    cluster_id INTEGER REFERENCES clusters(id),
    backup TEXT DEFAULT '',
    product_id TEXT DEFAULT '',
    UNIQUE(backup, product_id)
);
CREATE TABLE IF NOT EXISTS vulns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_uuid TEXT DEFAULT '',
    function TEXT DEFAULT '',
    file TEXT DEFAULT '',
    description TEXT DEFAULT '',
    conditions TEXT DEFAULT '',
    cluster_id INTEGER UNIQUE REFERENCES clusters(id)
);
"""

REPORT_SCORE_LOG_RE = re.compile(
    r"Report (\d+) score: ([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
)


def standardize_project(name: str) -> str:
    """Strip ``example-`` / ``afc-`` prefixes and ``-asc`` / ``-theori`` suffixes."""

    out = str(name or "")
    changed = True
    while changed:
        changed = False
        for prefix in ("example-", "afc-"):
            if out.startswith(prefix):
                out = out[len(prefix) :]
                changed = True
    for suffix in ("-asc", "-theori"):
        out = out.removesuffix(suffix)
    return out


def parse_report_score(log_line: str) -> tuple[int, float] | None:
    match = REPORT_SCORE_LOG_RE.search(log_line or "")
    if not match:
        return None
    return int(match.group(1)), float(match.group(2))


def eval_schema_stats(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize score distribution for an eval sample."""

    trues = [float(r["score"]) for r in rows if r.get("truth") is True]
    falses = [float(r["score"]) for r in rows if r.get("truth") is False]
    return {
        "n_true": len(trues),
        "n_false": len(falses),
        "min_true_score": min(trues) if trues else None,
        "max_false_score": max(falses) if falses else None,
        "true_score": round(sum(trues) / len(trues), 4) if trues else None,
        "false_score": round(sum(falses) / len(falses), 4) if falses else None,
    }
