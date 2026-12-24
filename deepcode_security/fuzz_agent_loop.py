"""oss-fuzz-gen agent loop + evaluator semantics (agent/ + experiment/).

Borrowed from ``oss-fuzz-gen``:

* the ``SemanticCheckResult`` taxonomy (no semantic err, log message,
  near-init crash, target crash, memleak, OOM, timeout, no coverage increase,
  null deref, signal, exit, overwrite const) with regex symptom extraction;
* the error-to-fix-prompt mapping (verbatim descriptions);
* the 4 evaluation metrics shape (compile/build, crash type, coverage, coverage
  diff) and the no-coverage-increase prefix;
* base agent loop shape: round counter, chat history, tool-by-name dispatch,
  prompt-tag logging.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# -- SemanticCheckResult (experiment/fuzz_target_error.py) -------------------

SEMANTIC_NOT_APPLICABLE = "-"
SEMANTIC_NO_ERR = "NO_SEMANTIC_ERR"
SEMANTIC_LOG_MESS_UP = "LOG_MESS_UP"
SEMANTIC_FP_NEAR_INIT_CRASH = "FP_NEAR_INIT_CRASH"
SEMANTIC_FP_TARGET_CRASH = "FP_TARGET_CRASH"
SEMANTIC_FP_MEMLEAK = "FP_MEMLEAK"
SEMANTIC_FP_OOM = "FP_OOM"
SEMANTIC_FP_TIMEOUT = "FP_TIMEOUT"
SEMANTIC_NO_COV_INCREASE = "NO_COV_INCREASE"
SEMANTIC_NULL_DEREF = "NULL_DEREF"
SEMANTIC_SIGNAL = "SIGNAL"
SEMANTIC_EXIT = "EXIT"
SEMANTIC_OVERWRITE_CONST = "OVERWRITE_CONST"

SEMANTIC_TYPES: tuple[str, ...] = (
    SEMANTIC_NOT_APPLICABLE,
    SEMANTIC_NO_ERR,
    SEMANTIC_LOG_MESS_UP,
    SEMANTIC_FP_NEAR_INIT_CRASH,
    SEMANTIC_FP_TARGET_CRASH,
    SEMANTIC_FP_MEMLEAK,
    SEMANTIC_FP_OOM,
    SEMANTIC_FP_TIMEOUT,
    SEMANTIC_NO_COV_INCREASE,
    SEMANTIC_NULL_DEREF,
    SEMANTIC_SIGNAL,
    SEMANTIC_EXIT,
    SEMANTIC_OVERWRITE_CONST,
)

NO_COV_INCREASE_MSG_PREFIX = "No code coverage increasement"

SYMPTOM_ASAN = re.compile(r"ERROR: AddressSanitizer: (.*)\n")
SYMPTOM_LIBFUZZER = re.compile(r"ERROR: libFuzzer: (.*)\n")
SYMPTOM_SCARINESS = re.compile(r"SCARINESS:\s*\d+\s*\((.*)\)\n")
INFO_CRASH = re.compile(r"ERROR: (.*?)(?=SUMMARY)", re.DOTALL)
ARTIFACT_NAME = re.compile(r"(?<=written to ./)(crash-[\w]+)")

SEMANTIC_ERROR_DESCRIPTIONS: dict[str, str] = {
    SEMANTIC_LOG_MESS_UP: "Overlong fuzzing log.",
    SEMANTIC_FP_NEAR_INIT_CRASH: (
        "Fuzzing crashed immediately at runtime ({symptom}), indicating fuzz target "
        "code for invoking the function under test is incorrect or unrobust."
    ),
    SEMANTIC_FP_TARGET_CRASH: (
        "Fuzzing has crashes ({symptom}) caused by fuzz target code, indicating its "
        "usage for the function under test is incorrect or unrobust."
    ),
    SEMANTIC_FP_MEMLEAK: (
        "Memory leak detected, indicating some memory was not freed by the fuzz target."
    ),
    SEMANTIC_FP_OOM: (
        "Out-of-memory error detected, suggesting the fuzz target incorrectly allocates "
        "too much memory or has a memory leak."
    ),
    SEMANTIC_FP_TIMEOUT: (
        "Fuzz target timed out at runtime, indicating its usage for the function under "
        "test is incorrect or unrobust."
    ),
    SEMANTIC_NO_COV_INCREASE: (
        NO_COV_INCREASE_MSG_PREFIX
        + ", indicating the fuzz target ineffectively invokes the function under test."
    ),
    SEMANTIC_NULL_DEREF: (
        "Accessing a null pointer, indicating improper parameter initialization or "
        "incorrect function usages in the fuzz target."
    ),
    SEMANTIC_SIGNAL: (
        "Abort with signal, indicating the fuzz target has violated some assertion in "
        "the project, likely due to improper parameter initialization or incorrect "
        "function usages."
    ),
    SEMANTIC_EXIT: (
        "Fuzz target exited in a controlled manner without showing any sign of memory "
        "corruption, likely due to the fuzz target is not well designed to effectively "
        "find memory corruption vulnerability in the function-under-test."
    ),
    SEMANTIC_OVERWRITE_CONST: (
        "Fuzz target modified a const data. To fix this, ensure that all input data "
        "passed to the fuzz target is treated as read-only and not modified. Copy the "
        "input data to a separate buffer if any modifications are necessary."
    ),
}


def extract_symptom(fuzzlog: str) -> str:
    """Scariness first, then ASAN, then libFuzzer (mirrors upstream order)."""

    text = fuzzlog or ""
    if not text.endswith("\n"):
        text += "\n"
    match = SYMPTOM_SCARINESS.search(text)
    if match:
        return match.group(1).strip()
    match = SYMPTOM_ASAN.search(text)
    if match:
        return f"ASAN-{match.group(0).strip()}"
    match = SYMPTOM_LIBFUZZER.search(text)
    if match:
        return f"libFuzzer-{match.group(0).strip()}"
    return ""


def extract_crash_info(fuzzlog: str) -> str:
    match = INFO_CRASH.search(fuzzlog or "")
    return match.group(1) if match else ""


def extract_artifact_name(fuzzlog: str) -> str:
    match = ARTIFACT_NAME.search(fuzzlog or "")
    return match.group(0).strip() if match else "testcase"


def is_no_cov_increase_err(error_desc: str | None) -> bool:
    return bool(error_desc) and str(error_desc).startswith(NO_COV_INCREASE_MSG_PREFIX)


@dataclass
class SemanticError:
    err_type: str
    crash_symptom: str = ""
    crash_stacks: list[list[str]] = field(default_factory=list)
    crash_func: dict[str, Any] = field(default_factory=dict)

    @property
    def has_err(self) -> bool:
        return self.err_type not in (SEMANTIC_NOT_APPLICABLE, SEMANTIC_NO_ERR)

    def error_desc(self) -> str:
        template = SEMANTIC_ERROR_DESCRIPTIONS.get(self.err_type, "")
        return template.format(symptom=self.crash_symptom) if template else ""

    def error_detail(self) -> list[str]:
        if self.err_type not in (
            SEMANTIC_FP_NEAR_INIT_CRASH,
            SEMANTIC_FP_TARGET_CRASH,
            SEMANTIC_FP_TIMEOUT,
        ):
            return []
        detail = ["Crash stacks:"]
        for index, stack in enumerate(self.crash_stacks):
            detail.append(f"Stack {index}:")
            detail.extend(stack)
        return detail

    def error_info(self) -> tuple[str, list[str]]:
        return self.error_desc(), self.error_detail()

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_err": self.has_err,
            "err_type": self.err_type,
            "crash_symptom": self.crash_symptom,
            "crash_stacks": self.crash_stacks,
            "crash_func": self.crash_func,
        }


def classify_semantic_error(
    *,
    fuzzlog: str,
    compile_ok: bool,
    crashed: bool,
    cov_increased: bool | None,
    exit_code: int | None = None,
) -> SemanticError:
    """Classify a fuzz-target run into the SemanticCheckResult taxonomy."""

    if not compile_ok:
        return SemanticError(SEMANTIC_NOT_APPLICABLE)
    symptom = extract_symptom(fuzzlog)
    lowered = (fuzzlog or "").lower()
    if not crashed:
        if cov_increased is False:
            return SemanticError(SEMANTIC_NO_COV_INCREASE, symptom)
        return SemanticError(SEMANTIC_NO_ERR, symptom)
    if "leak" in lowered:
        return SemanticError(SEMANTIC_FP_MEMLEAK, symptom)
    if "out-of-memory" in lowered or "oom" in lowered:
        return SemanticError(SEMANTIC_FP_OOM, symptom)
    if "timeout" in lowered or exit_code == 124:
        return SemanticError(SEMANTIC_FP_TIMEOUT, symptom)
    if "null" in symptom.lower() or "null pointer" in lowered:
        return SemanticError(SEMANTIC_NULL_DEREF, symptom)
    if "const" in lowered and "overwrit" in lowered:
        return SemanticError(SEMANTIC_OVERWRITE_CONST, symptom)
    if "signal" in lowered or (exit_code is not None and exit_code > 128):
        return SemanticError(SEMANTIC_SIGNAL, symptom)
    if "libfuzzer" in lowered and "exit" in lowered:
        return SemanticError(SEMANTIC_EXIT, symptom)
    if "init" in lowered:
        return SemanticError(SEMANTIC_FP_NEAR_INIT_CRASH, symptom)
    return SemanticError(SEMANTIC_FP_TARGET_CRASH, symptom)


# -- evaluation metrics (experiment/evaluator.py) ----------------------------

OSS_FUZZ_COVERAGE_BUCKET = "oss-fuzz-coverage"


@dataclass
class EvalResult:
    trial: int = 0
    compile_ok: bool = False
    crash_type: str = ""
    coverage: float = 0.0
    line_coverage_diff: float = 0.0
    coverage_report_path: str = ""
    semantic_error: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trial": self.trial,
            "compile_ok": self.compile_ok,
            "crash_type": self.crash_type,
            "coverage": self.coverage,
            "line_coverage_diff": self.line_coverage_diff,
            "coverage_report_path": self.coverage_report_path,
            "semantic_error": self.semantic_error,
        }


def compute_coverage_metrics(
    *,
    covered_lines: int,
    total_lines: int,
    baseline_covered: int = 0,
) -> dict[str, float]:
    """Coverage percent and line-coverage diff (clamped non-negative)."""

    total = max(1, int(total_lines))
    percent = round(min(1.0, covered_lines / total) * 100.0, 4)
    diff = round(max(0, covered_lines - baseline_covered) / total * 100.0, 4)
    return {"coverage": percent, "line_coverage_diff": diff}


def score_trials(trials: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate evaluation trials: compile rate, crash rate, best coverage."""

    if not trials:
        return {
            "trials": 0,
            "compile_rate": 0.0,
            "crash_rate": 0.0,
            "best_coverage": 0.0,
        }
    compiled = sum(1 for t in trials if t.get("compile_ok"))
    crashed = sum(1 for t in trials if t.get("crash_type"))
    best = max(float(t.get("coverage") or 0.0) for t in trials)
    return {
        "trials": len(trials),
        "compile_rate": round(compiled / len(trials), 4),
        "crash_rate": round(crashed / len(trials), 4),
        "best_coverage": round(best, 4),
    }


# -- base agent loop shape (agent/base_agent.py) -----------------------------

DEFAULT_MAX_ROUND = 3


class ToolDispatch:
    """Tool-by-name lookup + prompt tag logging (BaseAgent shape)."""

    def __init__(
        self,
        name: str,
        tools: Mapping[str, Callable[..., Any]] | None = None,
        *,
        max_round: int = DEFAULT_MAX_ROUND,
    ) -> None:
        self.name = name
        self.tools: dict[str, Callable[..., Any]] = dict(tools or {})
        self.max_round = int(max_round)
        self.chat_history: list[dict[str, str]] = []

    def get_tool(self, tool_name: str) -> Callable[..., Any] | None:
        return self.tools.get(tool_name)

    def log_prompt(self, round_no: int, prompt: str) -> str:
        return f"<CHAT PROMPT:ROUND {round_no:02d}>{prompt}</CHAT PROMPT:ROUND {round_no:02d}>"

    def log_response(self, round_no: int, response: str) -> str:
        return f"<CHAT RESPONSE:ROUND {round_no:02d}>{response}</CHAT RESPONSE:ROUND {round_no:02d}>"

    def record(self, role: str, content: str) -> None:
        self.chat_history.append({"role": role, "content": content})
        if len(self.chat_history) > self.max_round * 4:
            self.chat_history = self.chat_history[-self.max_round * 4 :]

    def dispatch(self, tool_name: str, **kwargs: Any) -> Any:
        tool = self.get_tool(tool_name)
        if tool is None:
            raise KeyError(f"unknown tool {tool_name!r}")
        return tool(**kwargs)

    def remaining_rounds(self, cur_round: int) -> int:
        return max(0, self.max_round - int(cur_round))


# -- role contracts (priming-level) ------------------------------------------

ROLE_OUTPUT_TAGS: dict[str, tuple[str, ...]] = {
    "prototyper": ("fuzz target", "build script"),
    "enhancer": ("fuzz target",),
    "crash_analyzer": ("conclusion", "analysis and suggestion"),
    "coverage_analyzer": ("conclusion", "insights", "suggestions"),
    "context_analyzer": (),
    "function_analyzer": (),
}


def role_contract(role: str) -> dict[str, Any]:
    tags = ROLE_OUTPUT_TAGS.get(role)
    if tags is None:
        return {"known": False, "role": role}
    return {
        "known": True,
        "role": role,
        "output_tags": list(tags),
        "tool_final": role in ("context_analyzer", "function_analyzer"),
    }


def validate_role_output(role: str, text: str) -> list[str]:
    contract = role_contract(role)
    if not contract.get("known"):
        return [f"unknown role {role!r}"]
    missing = [
        f"missing <{tag}>"
        for tag in contract["output_tags"]
        if f"<{tag}>" not in (text or "")
    ]
    return missing
