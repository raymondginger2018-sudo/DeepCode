"""AST-based context shrinker: expand a diagnostic line to its enclosing
function/class/block instead of the whole file.

Borrowed from Patchwork's context strategies (``PYTHON_FUNCTION``,
``JAVA_CLASS``, ...): uses the standard library ``ast`` for Python and falls
back to brace-matching heuristics for other languages, always with a
``FULL_FILE`` fallback for unsupported input.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any

FULL_FILE = "full_file"
NOOP = "noop"
PYTHON_FUNCTION = "python_function"
PYTHON_CLASS = "python_class"
PYTHON_BLOCK = "python_block"
BRACE_FUNCTION = "brace_function"
BRACE_BLOCK = "brace_block"

STRATEGIES = (
    FULL_FILE,
    NOOP,
    PYTHON_FUNCTION,
    PYTHON_CLASS,
    PYTHON_BLOCK,
    BRACE_FUNCTION,
    BRACE_BLOCK,
)


@dataclass
class ContextSpan:
    strategy: str
    start: int  # 1-based inclusive
    end: int
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "start": self.start,
            "end": self.end,
            "text": self.text,
        }


def _ast_span_for_python(source: str, line: int, kinds: tuple[type[ast.AST], ...]) -> tuple[int, int] | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    best: tuple[int, int] | None = None
    for node in ast.walk(tree):
        if isinstance(node, kinds):
            start = getattr(node, "lineno", None)
            end = getattr(node, "end_lineno", None)
            if start is None or end is None:
                continue
            if start <= line <= end and (
                best is None or (end - start) < (best[1] - best[0])
            ):
                best = (start, end)
    return best


def _brace_span(source: str, line: int) -> tuple[int, int] | None:
    lines = source.splitlines()
    if not lines:
        return None
    idx = min(max(1, line), len(lines)) - 1
    depth = 0
    open_idx = idx
    found_open = False
    while open_idx >= 0:
        line_text = lines[open_idx]
        for ch in reversed(line_text):
            if ch == "}":
                depth += 1
            elif ch == "{":
                if depth == 0:
                    found_open = True
                    break
                depth -= 1
        if found_open:
            break
        open_idx -= 1
    if not found_open:
        return None
    depth = 0
    close_idx = open_idx
    while close_idx < len(lines):
        for ch in lines[close_idx]:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return (open_idx + 1, close_idx + 1)
        close_idx += 1
    return None


def expand_context(
    source: str,
    line: int,
    *,
    strategy: str = PYTHON_FUNCTION,
    language: str = "",
) -> ContextSpan:
    """Return the enclosing function/class/block text around ``line``."""

    lines = source.splitlines()
    total = max(1, len(lines))
    line = max(1, min(int(line), total))

    def _span(start: int, end: int, chosen: str) -> ContextSpan:
        return ContextSpan(
            strategy=chosen,
            start=start,
            end=min(end, total),
            text="\n".join(lines[start - 1 : min(end, total)]),
        )

    if strategy == NOOP:
        return ContextSpan(NOOP, line, line, lines[line - 1] if lines else "")
    if strategy == PYTHON_FUNCTION:
        span = _ast_span_for_python(source, line, (ast.FunctionDef, ast.AsyncFunctionDef))
        if span:
            return _span(span[0], span[1], PYTHON_FUNCTION)
        return _span(1, total, FULL_FILE)
    if strategy == PYTHON_CLASS:
        span = _ast_span_for_python(source, line, (ast.ClassDef,))
        if span:
            return _span(span[0], span[1], PYTHON_CLASS)
        return _span(1, total, FULL_FILE)
    if strategy == PYTHON_BLOCK:
        span = _ast_span_for_python(source, line, (ast.stmt,))
        if span:
            return _span(span[0], span[1], PYTHON_BLOCK)
        return _span(1, total, FULL_FILE)
    if strategy in (BRACE_FUNCTION, BRACE_BLOCK):
        span = _brace_span(source, line)
        if span:
            return _span(span[0], span[1], BRACE_FUNCTION if strategy == BRACE_FUNCTION else BRACE_BLOCK)
        return _span(1, total, FULL_FILE)
    return _span(1, total, FULL_FILE)


def pick_strategy(path: str, *, prefer: str = PYTHON_FUNCTION) -> str:
    if path.endswith(".py"):
        return prefer if prefer in {PYTHON_FUNCTION, PYTHON_CLASS, PYTHON_BLOCK, FULL_FILE, NOOP} else PYTHON_FUNCTION
    if path.endswith((".js", ".ts", ".tsx", ".jsx", ".java", ".c", ".cc", ".cpp", ".h", ".cs", ".go", ".rs")):
        return BRACE_FUNCTION
    return FULL_FILE


def is_file_supported(path: str) -> bool:
    return pick_strategy(path) != FULL_FILE
