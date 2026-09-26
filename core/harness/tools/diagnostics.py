"""Post-edit diagnostics — the edit->verify loop (P2).

After a write/edit, run fast checkers on the changed file and feed any errors
straight back into the tool result, so the model fixes mistakes in the same
turn instead of discovering them later (opencode's edit->LSP idea, adapted).

No hardcoded ``if ext == ".py"`` branching: checkers live in a declarative
registry keyed by file extension. Adding a language = adding a ``Checker`` to
the registry. A checker that isn't installed (``is_available()`` false) is
silently skipped, so the loop degrades gracefully and never blocks an edit.

Checks are non-executing (syntax/lint only): ``py_compile`` compiles without
running, ``node --check`` parses without running — safe to run on every edit.

Injection is bounded: one edit can produce hundreds of findings (all checkers
extend into one list) and every line lands in the model's context window. The
block is deduplicated, ranked (errors, then line order), and capped per file —
with the number omitted stated explicitly, never dropped silently.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass


@dataclass(frozen=True)
class Diagnostic:
    line: int | None
    column: int | None
    severity: str  # "error" | "warning"
    message: str
    source: str  # which checker produced it


class Checker:
    """A language checker. Subclasses declare extensions + how to run."""

    name: str = "checker"
    extensions: tuple[str, ...] = ()

    def applies_to(self, path: str) -> bool:
        return path.endswith(self.extensions)

    def is_available(self) -> bool:  # pragma: no cover - trivial
        return True

    def check(self, path: str) -> list[Diagnostic]:  # pragma: no cover - abstract
        raise NotImplementedError


class PyCompileChecker(Checker):
    """Always-available Python syntax check (compiles, does not execute)."""

    name = "py_compile"
    extensions = (".py",)

    def check(self, path: str) -> list[Diagnostic]:
        import py_compile

        try:
            py_compile.compile(path, doraise=True)
            return []
        except py_compile.PyCompileError as exc:
            inner = getattr(exc, "exc_value", None)
            line = getattr(inner, "lineno", None)
            col = getattr(inner, "offset", None)
            msg = getattr(inner, "msg", None) or str(exc)
            return [
                Diagnostic(
                    line=line,
                    column=col,
                    severity="error",
                    message=msg,
                    source=self.name,
                )
            ]
        except (SyntaxError, ValueError) as exc:  # defensive
            return [
                Diagnostic(
                    line=getattr(exc, "lineno", None),
                    column=getattr(exc, "offset", None),
                    severity="error",
                    message=getattr(exc, "msg", None) or str(exc),
                    source=self.name,
                )
            ]


class NodeCheckChecker(Checker):
    """JavaScript syntax check via ``node --check`` (parses, does not execute)."""

    name = "node --check"
    extensions = (".js", ".mjs", ".cjs")

    def is_available(self) -> bool:
        return shutil.which("node") is not None

    def check(self, path: str) -> list[Diagnostic]:
        try:
            proc = subprocess.run(
                ["node", "--check", path],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode == 0:
            return []
        # stderr: "<file>:<line>\n<code>\n^\n\nSyntaxError: <message>"
        line = None
        message = (
            proc.stderr.strip().splitlines()[-1]
            if proc.stderr.strip()
            else "syntax error"
        )
        for token in proc.stderr.splitlines():
            if ":" in token and token.strip().startswith(path):
                tail = token.rsplit(":", 1)[-1].strip()
                if tail.isdigit():
                    line = int(tail)
                    break
        return [
            Diagnostic(
                line=line,
                column=None,
                severity="error",
                message=message,
                source=self.name,
            )
        ]


class RuffChecker(Checker):
    """Optional richer Python lint via ruff (skipped when not installed)."""

    name = "ruff"
    extensions = (".py",)

    def is_available(self) -> bool:
        return shutil.which("ruff") is not None

    def check(self, path: str) -> list[Diagnostic]:
        try:
            proc = subprocess.run(
                ["ruff", "check", "--output-format", "json", path],
                capture_output=True,
                text=True,
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        try:
            items = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError:
            return []
        out: list[Diagnostic] = []
        for it in items:
            loc = it.get("location") or {}
            out.append(
                Diagnostic(
                    line=loc.get("row"),
                    column=loc.get("column"),
                    severity="warning",
                    message=f"{it.get('code', '')} {it.get('message', '')}".strip(),
                    source=self.name,
                )
            )
        return out


# Declarative registry. Add a language by appending a Checker here.
DEFAULT_CHECKERS: tuple[Checker, ...] = (
    PyCompileChecker(),
    RuffChecker(),
    NodeCheckChecker(),
)


def run_diagnostics(
    path: str, checkers: tuple[Checker, ...] = DEFAULT_CHECKERS
) -> list[Diagnostic]:
    """Run every applicable + available checker on ``path``; collect results."""
    out: list[Diagnostic] = []
    for checker in checkers:
        if not checker.applies_to(path) or not checker.is_available():
            continue
        try:
            out.extend(checker.check(path))
        except Exception:  # noqa: BLE001 - a checker crash must not break the edit
            continue
    return out


# Bounded injection. 12 keeps the common case (a file that is genuinely broken
# in a handful of places) fully visible while stopping a pathological checker
# from eating the context window.
DEFAULT_DIAGNOSTIC_LIMIT = 12

# Rank: errors before warnings, then whoever sorts first by severity and line.
_SEVERITY_RANK = {"error": 0, "warning": 1}
_UNRANKED_SEVERITY = 2

# Findings without a line number usually describe the file as a whole (e.g. a
# parse failure the checker could not pinpoint) — show them after positioned
# findings rather than at the top.
_NO_LINE = 1 << 30


def _diagnostic_limit() -> int:
    """Per-file injection cap. ``<= 0`` means unlimited; junk falls back.

    Read per call (not at import) so a host can retune it without a restart.
    """
    raw = os.environ.get("DEEPCODE_DIAGNOSTIC_LIMIT", "").strip()
    if not raw:
        return DEFAULT_DIAGNOSTIC_LIMIT
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_DIAGNOSTIC_LIMIT


def format_diagnostics(diagnostics: list[Diagnostic]) -> str:
    """Render diagnostics as a compact block appended to a tool result.

    Deduplicated, ranked (errors first, then by line), then capped at
    ``DEEPCODE_DIAGNOSTIC_LIMIT`` per file. The header is decided from the
    *full* ranked set, so an error below the cut still asks for a fix. What was
    left out is stated in the block — a truncated list that looks complete is
    worse than a short one that admits it.
    """
    if not diagnostics:
        return ""

    seen: set[tuple[str, str, int | None]] = set()
    ranked: list[Diagnostic] = []
    for d in diagnostics:
        key = (d.source, d.message, d.line)
        if key in seen:
            continue
        seen.add(key)
        ranked.append(d)
    ranked.sort(
        key=lambda d: (
            _SEVERITY_RANK.get(d.severity, _UNRANKED_SEVERITY),
            d.line or _NO_LINE,
        )
    )

    limit = _diagnostic_limit()
    omitted = len(ranked) - limit if limit > 0 and len(ranked) > limit else 0
    shown = ranked[:limit] if omitted else ranked

    header = (
        "Diagnostics detected in this file — please fix:"
        if any(d.severity == "error" for d in ranked)
        else "Lint warnings in this file:"
    )
    lines = [header]
    for d in shown:
        loc = f"line {d.line}" if d.line else "?"
        lines.append(f"  [{d.severity}] {loc}: {d.message} ({d.source})")
    if omitted:
        lines.append(f"  … {omitted} more omitted (ranked by severity, then line)")
    return "\n".join(lines)
