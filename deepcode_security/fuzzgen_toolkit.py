"""oss-fuzz-gen ``llm_toolkit`` + ``stage`` + ``results`` mechanisms.

Borrowed from ``oss-fuzz-gen``:

* code_fixer: compile-error regex table, per-language diagnostic extraction
  (c/c++ start/end ranges, jvm/rust markers), a UNKNOWN/INCLUDE/DIAG grouping
  state machine, temperature ladder (0.5 - id*0.04), longest-candidate pick;
* crash_triager: DRIVER/PROJECT/NOT_APPLICABLE triage, longest triage pick;
* output_parser: marker-block extraction requiring ``LLVMFuzzerTestOneInput``,
  multi-language fence stripping, ``</solution>`` split, free-text triage
  (False checked before True);
* prompts: OpenAI message list model, flat text renderer, JSON persistence;
* prompt_builder: token-budgeted example/error selection with minimum one
  error, empty ``<error>`` block stripping, language builder map, deterministic
  post-processing (forced C includes, JVM assert/Sysout strip, extern "C");
* models: retry backoff ``5*2**n + jitter``, ``_max_attempts = 5``, token
  estimator fallback ``len(text)//4``;
* results: Result/BuildResult/RunResult tree with ``to_dict`` merging,
  ``best_result`` priority, ``BenchmarkResult`` aggregation (zero-division
  safe).
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# -- code_fixer error regexes -------------------------------------------------

ERROR_LINES = 20
MAX_FIX_ATTEMPTS = 5
TEMPERATURE_BASE = 0.5
TEMPERATURE_STEP = 0.04

NO_MEMBER_ERROR_REGEX = r"error: no member named '.*' in '([^':]*):?.*'"
FILE_NOT_FOUND_ERROR_REGEX = r"fatal error: '([^']*)' file not found"
UNDEFINED_REF_ERROR_REGEX = r"undefined reference to `([^']*)'"
UNKNOWN_TYPE_ERROR = "error: unknown type name"
FALSE_FUZZED_DATA_PROVIDER_ERROR = "include/fuzzer/FuzzedDataProvider.h:16:10:"
FALSE_EXTERN_KEYWORD_ERROR = "expected identifier or '('\nextern \"C\""
FDP_INCLUDE_STATEMENT = "#include <fuzzer/FuzzedDataProvider.h>"
C_FORCED_HEADERS = ("stdio.h", "stdlib.h", "stdint.h")
ERROR_PATTERNS: dict[str, re.Pattern[str]] = {
    "no_member": re.compile(NO_MEMBER_ERROR_REGEX),
    "file_not_found": re.compile(FILE_NOT_FOUND_ERROR_REGEX),
    "undefined_ref": re.compile(UNDEFINED_REF_ERROR_REGEX),
}


def fix_temperature(fix_id: int) -> float:
    """``0.5 - fix_id*0.04`` (deterministic ladder)."""

    return round(TEMPERATURE_BASE - int(fix_id) * TEMPERATURE_STEP, 4)


def classify_compile_error(log: str) -> dict[str, Any]:
    """Find the error classes present in a compile log (first match each)."""

    text = log or ""
    found: dict[str, str] = {}
    for name, pattern in ERROR_PATTERNS.items():
        match = pattern.search(text)
        if match:
            found[name] = match.group(1)
    if UNKNOWN_TYPE_ERROR in text:
        found["unknown_type"] = ""
    if FALSE_FUZZED_DATA_PROVIDER_ERROR in text or FALSE_EXTERN_KEYWORD_ERROR in text:
        found["fuzzed_data_provider_in_c"] = ""
    return found


def extract_c_diagnostics(log: str, target_name: str = "") -> list[dict[str, Any]]:
    """Group clang diagnostics into blocks from the LAST compiler run."""

    text = log or ""
    if target_name:
        start_pat = re.compile(
            r"\S*" + re.escape(target_name) + r"(\.\S*)?:\d+:\d+: .+: .+\n?"
        )
        include_pat = re.compile(
            r"In file included from \S*" + re.escape(target_name) + r"(\.\S*)?:\d+:\n?"
        )
        end_pat = re.compile(r".*\d+ errors? generated.\n?")
    else:
        start_pat = re.compile(r"\S+\.\w+:\d+:\d+: .+: .+\n?")
        include_pat = re.compile(r"In file included from \S+:\d+:\n?")
        end_pat = re.compile(r".*\d+ errors? generated.\n?")
    starts = [m.start() for m in start_pat.finditer(text)]
    if not starts:
        return []
    begins = [m.start() for m in include_pat.finditer(text)]
    begin = min([s for s in starts if not begins or s >= min(begins)] or [starts[-1]])
    end_match = end_pat.search(text, begin)
    block = text[begin : end_match.end()] if end_match else text[begin:]
    diagnostics: list[dict[str, Any]] = []
    diag_re = re.compile(r"(\S*):(\d+):(\d+): (.+): (.+)")
    include_re = re.compile(r"In file included from (\S*):(\d+):")
    for line in block.splitlines()[: ERROR_LINES * 10]:
        m = diag_re.match(line.strip())
        if m:
            diagnostics.append(
                {
                    "file": m.group(1),
                    "line": int(m.group(2)),
                    "col": int(m.group(3)),
                    "severity": m.group(4),
                    "message": m.group(5),
                }
            )
            continue
        m = include_re.match(line.strip())
        if m:
            diagnostics.append(
                {
                    "file": m.group(1),
                    "line": int(m.group(2)),
                    "col": 0,
                    "severity": "include",
                    "message": line.strip(),
                }
            )
    return diagnostics[:ERROR_LINES]


def extract_jvm_errors(log: str) -> list[str]:
    lines = []
    for line in (log or "").splitlines():
        if ": error:" in line and "ERROR:__main__:Building fuzzers failed." not in line:
            lines.append(line.strip())
    return lines[:ERROR_LINES]


def extract_rust_errors(log: str) -> list[str]:
    lines = []
    for line in (log or "").splitlines():
        if line.startswith(("error[E", "warning:")):
            lines.append(line.strip())
        if line.startswith("error: could not compile"):
            break
    return lines[:ERROR_LINES]


def fix_instructions(classes: Mapping[str, str], *, language: str = "c") -> list[str]:
    """Advisory fix instructions triggered by error classes (append-only)."""

    out: list[str] = []
    if "file_not_found" in classes:
        out.append(
            "Do not include headers that do not exist; use a header actually present in the project."
        )
    if "undefined_ref" in classes:
        name = classes.get("undefined_ref", "")
        if name and name != "LLVMFuzzerTestOneInput":
            out.append(
                f"An undefined reference to {name} was reported; include its source/header or remove the call."
            )
    if "unknown_type" in classes:
        out.append(
            "Include the standard library headers before project headers when a type is unknown."
        )
    if "fuzzed_data_provider_in_c" in classes and language.lower() == "c":
        out.append('The target is pure C: do not use FuzzedDataProvider or extern "C".')
    if "no_member" in classes:
        out.append("Check the member name against the actual struct/class definition.")
    return out


def pick_longest_candidate(
    candidates: Sequence[tuple[str, str]], *, by_index: int = 1
) -> tuple[str, str] | None:
    """Prefer the longest candidate (upstream heuristic to encourage completeness)."""

    if not candidates:
        return None
    return max(candidates, key=lambda item: len(item[by_index]))


# -- output_parser ------------------------------------------------------------

RAW_OUTPUT_EXT = ".rawoutput"
_FENCE_LANGS = ("c", "java", "python", "rust", "java_code", "cpp", "cc", "c++")


def is_raw_output(name: str) -> bool:
    return str(name).endswith(RAW_OUTPUT_EXT)


def strip_code_blocks(raw_code: str) -> str:
    """Multi-pass marker stripping: fences then XML tags, ``</solution>`` split first."""

    text = str(raw_code or "")
    if "</solution>" in text:
        text = text.split("</solution>", 1)[0]
    for lang in _FENCE_LANGS:
        pattern = re.compile(r"```" + re.escape(lang) + r"\s*\n(.*?)```", re.DOTALL)
        blocks = pattern.findall(text)
        if blocks:
            text = blocks[-1]
            break
    else:
        generic = re.findall(r"```\s*\n?(.*?)```", text, re.DOTALL)
        if generic:
            text = generic[-1]
    for open_tag, close_tag in (("<code>", "</code>"), ("<java_code>", "</java_code>")):
        if open_tag in text and close_tag in text:
            text = text.split(open_tag, 1)[1].split(close_tag, 1)[0]
            break
    return text.strip()


def parse_code_block_by_marker(
    text: str, *, start_marker: str = "<solution>", end_marker: str = "</solution>"
) -> str:
    """Keep the last marker block that mentions LLVMFuzzerTestOneInput."""

    lines = (text or "").splitlines()
    blocks: list[str] = []
    current: list[str] = []
    in_block = False
    for line in lines:
        if start_marker.lower() in line.lower():
            if current and any("LLVMFuzzerTestOneInput" in cl for cl in current):
                blocks.append("\n".join(current))
            current = [line]
            in_block = True
            continue
        if in_block:
            current.append(line)
            if end_marker in line:
                if any("LLVMFuzzerTestOneInput" in cl for cl in current):
                    blocks.append("\n".join(current))
                current = []
                in_block = False
    if current and any("LLVMFuzzerTestOneInput" in cl for cl in current):
        blocks.append("\n".join(current))
    return blocks[-1] if blocks else (text or "")


def parse_triage_text(text: str) -> dict[str, str]:
    """Free-text triage parser: False (DRIVER) is checked BEFORE True (PROJECT)."""

    body = str(text or "")
    if "</solution>" in body:
        body = body.split("</solution>", 1)[0]
    if "False" in body:
        return {"verdict": "DRIVER", "detail": body.strip()}
    if "True" in body:
        return {"verdict": "PROJECT", "detail": body.strip()}
    return {"verdict": "-", "detail": body.strip()}


# -- prompt object model ------------------------------------------------------


@dataclass
class ChatPrompt:
    """OpenAI-style message list with flat renderer + JSON persistence."""

    messages: list[dict[str, str]] = field(default_factory=list)

    def add(self, role: str, content: str) -> None:
        self.messages.append({"role": role, "content": content})

    def gettext(self) -> str:
        return "\n".join(f"{m['role']}:\n{m['content']}" for m in self.messages)

    def to_json(self) -> str:
        return json.dumps(self.messages, ensure_ascii=False)


def estimate_tokens(text: str) -> int:
    """Stdlib estimate — delegates to ``core.cost_model.estimate_tokens``."""

    from core.cost_model import estimate_tokens as _cost_estimate

    return _cost_estimate(text)


def select_examples(
    examples: Sequence[tuple[str, str, str]],
    *,
    prompt_size: int,
    context_window: int,
) -> list[tuple[str, str, str]]:
    """Pick examples whose weights fit the window; largest last; dedupe by target."""

    unique: dict[str, tuple[str, str, str]] = {}
    for example in examples:
        unique.setdefault(example[2], example)
    weighted = [
        (
            problem,
            solution,
            target,
            estimate_tokens(problem) + estimate_tokens(solution) + 1,
        )
        for problem, solution, target in unique.values()
    ]
    total = sum(w for *_rest, w in weighted)
    if total + prompt_size < context_window:
        return [(p, s, t) for p, s, t, _w in weighted]
    weighted.sort(key=lambda item: -item[3])
    selected: list[tuple[str, str, str, int]] = []
    used = prompt_size
    for problem, solution, target, weight in weighted:
        if used + weight >= context_window:
            continue
        selected.append((problem, solution, target, weight))
        used += weight
    selected.sort(key=lambda item: item[3])
    return [(p, s, t) for p, s, t, _w in selected]


def select_errors(
    errors: Sequence[str], base_tokens: int, *, context_window: int
) -> list[str]:
    """Add error lines until the window is full; always keep at least one."""

    selected: list[str] = []
    used = base_tokens + 20  # extra redundancy budget
    for err in errors:
        cost = estimate_tokens(err)
        if used + cost >= context_window:
            break
        selected.append(err)
        used += cost
    if not selected and errors:
        selected.append(errors[0])
    return selected


def render_prompt_with_budget(
    priming: str,
    problem: str,
    errors: Sequence[str] = (),
    *,
    context_window: int = 8000,
) -> str:
    """Join priming + problem + optional ``<error>`` block; stripped when empty."""

    base = f"{priming}\n{problem}\n"
    selected = select_errors(
        errors, base_tokens=estimate_tokens(base), context_window=context_window
    )
    if not selected:
        return base
    return base + "<error>\n" + "\n".join(selected) + "\n</error>\n"


# -- deterministic post-processing --------------------------------------------

JVM_STRIP_PREFIXES = ("assert", "System.out")


def post_process_generated_code(code: str, *, language: str = "c") -> str:
    """Idempotent fixups: forced C includes, JVM assert/print strip, extern C."""

    text = code or ""
    lang = language.lower()
    if lang in ("jvm", "java"):
        kept = [
            line
            for line in text.splitlines()
            if not line.strip().startswith(JVM_STRIP_PREFIXES)
        ]
        return "\n".join(kept).strip()
    if lang in ("c", "c++", "cpp"):
        additions = [
            f"#include <{hdr}>"
            for hdr in C_FORCED_HEADERS
            if f"#include <{hdr}>" not in text
        ]
        if additions:
            text = "\n".join(additions) + "\n" + text
        if lang == "c":
            text = text.replace(
                'extern "C" int LLVMFuzzerTestOneInput', "int LLVMFuzzerTestOneInput"
            )
    return text.strip()


LANGUAGE_BUILDERS: dict[str, str] = {
    "c": "DefaultTemplateBuilder",
    "c++": "DefaultTemplateBuilder",
    "cpp": "DefaultTemplateBuilder",
    "jvm": "DefaultJvmTemplateBuilder",
    "java": "DefaultJvmTemplateBuilder",
    "rust": "DefaultRustTemplateBuilder",
    "python": "DefaultPythonTemplateBuilder",
}


def builder_for_language(language: str) -> str:
    builder = LANGUAGE_BUILDERS.get(str(language or "").lower())
    if builder is None:
        raise ValueError(f"unknown language {language!r}")
    return builder


# -- model retry / backoff ----------------------------------------------------


def retry_delay_seconds(attempt: int, *, rng: random.Random | None = None) -> float:
    """``5 * 2**attempt + randint(1, 5)`` (delegates to ``core.agent_lifecycle``)."""

    from core.agent_lifecycle import retry_delay_seconds as _shared_delay

    return _shared_delay(attempt, base_s=5, jitter=5, rng=rng)


def is_retryable_error(message: str, *, api_errors: Sequence[str] = ()) -> bool:
    text = str(message or "")
    return any(name in text for name in api_errors) or (
        "Content roles do not match" in text or "blocked by the safety filters" in text
    )


# -- results tree -------------------------------------------------------------

SCHEMA_VERSION = 1


@dataclass
class BuildResult:
    compiles: bool = False
    compile_error: str = ""
    compile_log: str = ""
    binary_exists: bool = False
    is_function_referenced: bool = False

    @property
    def success(self) -> bool:
        return self.compiles and self.binary_exists and self.is_function_referenced

    def to_dict(self) -> dict[str, Any]:
        return {
            "compiles": self.compiles,
            "compile_error": self.compile_error,
            "binary_exists": self.binary_exists,
            "is_function_referenced": self.is_function_referenced,
            "success": self.success,
            "schema_version": SCHEMA_VERSION,
        }


@dataclass
class RunResult:
    build: BuildResult = field(default_factory=BuildResult)
    crashes: bool = False
    run_error: str = ""
    coverage: float = 0.0
    line_coverage_diff: float = 0.0
    run_log: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.build.to_dict(),
            "crashes": self.crashes,
            "run_error": self.run_error,
            "coverage": self.coverage,
            "line_coverage_diff": self.line_coverage_diff,
        }


@dataclass
class AnalysisResult:
    run: RunResult = field(default_factory=RunResult)
    true_bug: bool | None = None
    feasible: bool | None = None
    semantic_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.run.to_dict(),
            "true_bug": self.true_bug,
            "feasible": self.feasible,
            "semantic_error": self.semantic_error,
        }

    @property
    def crashed(self) -> bool:
        return self.run.crashes


def best_analysis_result(history: Sequence[AnalysisResult]) -> AnalysisResult | None:
    """Priority: crashed+feasible/true_bug > crashed > any AnalysisResult."""

    items = list(history)
    for item in reversed(items):
        if item.crashed and (item.feasible or item.true_bug):
            return item
    for item in reversed(items):
        if item.crashed:
            return item
    return items[-1] if items else None


def best_result(
    history: Sequence[RunResult | AnalysisResult],
) -> RunResult | AnalysisResult | None:
    """max line_coverage_diff (>=, later wins) -> max coverage -> last build success -> last."""

    if not history:
        return None
    best = history[0]
    for item in history[1:]:
        run = item.run if isinstance(item, AnalysisResult) else item
        best_run = best.run if isinstance(best, AnalysisResult) else best
        if (
            run.line_coverage_diff >= best_run.line_coverage_diff
            and run.coverage >= best_run.coverage
        ):
            best = item
    if best is not None:
        return best
    for item in reversed(history):
        run = item.run if isinstance(item, AnalysisResult) else item
        if run.build.success:
            return item
    return history[-1]


def aggregate_benchmark(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """BenchmarkResult: build success rate, crash rate, best coverage (no div-by-zero)."""

    n = len(results)
    if n == 0:
        return {
            "trial_count": 0,
            "build_success_rate": 0.0,
            "crash_rate": 0.0,
            "coverage": 0.0,
            "line_coverage_diff": 0.0,
        }
    return {
        "trial_count": n,
        "build_success_count": sum(
            1 for r in results if r.get("compiles") or r.get("success")
        ),
        "build_success_rate": sum(
            1 for r in results if r.get("compiles") or r.get("success")
        )
        / n,
        "crash_rate": sum(1 for r in results if r.get("crashes")) / n,
        "coverage": max(float(r.get("coverage") or 0.0) for r in results),
        "line_coverage_diff": max(
            float(r.get("line_coverage_diff") or 0.0) for r in results
        ),
    }


def strip_corpus_script(raw: str) -> str:
    """Untrusted corpus Python: strip ``<results>`` and fences; fallback ``import os``."""

    text = str(raw or "")
    for tag in ("</results>", "<results>"):
        text = text.replace(tag, "")
    blocks = re.findall(r"```(?:python)?\s*\n(.*?)```", text, re.DOTALL)
    if blocks:
        text = blocks[-1]
    text = text.strip()
    return text or "import os"
