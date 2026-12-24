"""Post-edit diagnostics — the edit->verify loop (P2).

After a write/edit, run fast checkers on the changed file and feed any errors
straight back into the tool result, so the model fixes mistakes in the same
turn instead of discovering them later (opencode's edit->LSP idea, adapted).

No hardcoded ``if ext == ".py"`` branching: checkers live in a declarative
registry keyed by file extension. Adding a language = adding a ``Checker`` to
the registry. A checker that isn't installed (``is_available()`` false) is
silently skipped, so the loop degrades gracefully and never blocks an edit.

Checks are non-executing (syntax/lint only): ``compile()`` compiles without
running, ``node --check`` parses without running — safe to run on every edit.
They are async and never block the event loop; a checker's process is ended
when the turn that started it is interrupted.

Injection is bounded: one edit can produce hundreds of findings (all checkers
extend into one list) and every line lands in the model's context window. The
block is deduplicated, ranked (errors, then line order), and capped per file —
with the number omitted stated explicitly, never dropped silently.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.agent_runtime.processes import run_captured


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

    async def check(self, path: str) -> list[Diagnostic]:  # pragma: no cover
        raise NotImplementedError


class PyCompileChecker(Checker):
    """Always-available Python syntax check (compiles, does not execute)."""

    name = "py_compile"
    extensions = (".py",)

    async def check(self, path: str) -> list[Diagnostic]:
        return await asyncio.to_thread(self._compile, path)

    def _compile(self, path: str) -> list[Diagnostic]:
        # compile() as py_compile does, minus writing the bytecode into a
        # __pycache__ beside the file, which is the user's project.
        with open(path, "rb") as f:
            source = f.read()
        try:
            compile(source, path, "exec", dont_inherit=True)
            return []
        except (SyntaxError, ValueError) as exc:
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

    async def check(self, path: str) -> list[Diagnostic]:
        try:
            result = await run_captured(["node", "--check", path], timeout=15)
        except OSError:
            return []
        if result is None or result[0] == 0:
            return []
        # stderr: "<file>:<line>\n<code>\n^\n\nSyntaxError: <message>"
        stderr = result[2].decode("utf-8", errors="replace")
        line = None
        message = stderr.strip().splitlines()[-1] if stderr.strip() else "syntax error"
        for token in stderr.splitlines():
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

    async def check(self, path: str) -> list[Diagnostic]:
        try:
            result = await run_captured(
                ["ruff", "check", "--output-format", "json", path], timeout=20
            )
        except OSError:
            return []
        if result is None:
            return []
        try:
            items = json.loads(result[1] or b"[]")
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


async def run_diagnostics(
    path: str, checkers: tuple[Checker, ...] = DEFAULT_CHECKERS
) -> list[Diagnostic]:
    """Run every applicable + available checker on ``path``; collect results."""
    out: list[Diagnostic] = []
    for checker in checkers:
        if not checker.applies_to(path) or not checker.is_available():
            continue
        try:
            out.extend(await checker.check(path))
        except Exception:  # noqa: BLE001 - a checker crash must not break the edit
            continue
    return out


# ---- Language-server diagnostics -------------------------------------------
#
# The checkers above are grammar/lint passes that need no project context. A
# language server knows types, imports and cross-file breakage, which is what
# a real IDE shows in its Problems panel.
#
# Default ("auto"): use a language server the session already started (an LSP
# tool call), which costs one ``publishDiagnostics`` wait and no process start.
# ``DEEPCODE_LSP_DIAGNOSTICS=1`` also starts a server from an edit — opt-in
# because cold-starting pyright/tsserver on every edit is slow.
# ``DEEPCODE_LSP_DIAGNOSTICS=0`` disables the layer entirely.
# Fail-open by design — a missing server, a slow start or a protocol error
# must never block the edit that was written.

DEFAULT_LSP_DIAGNOSTIC_TIMEOUT = 5.0
_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}
_LSP_SEVERITY = {1: "error", 2: "warning"}


def _lsp_mode() -> str:
    raw = os.environ.get("DEEPCODE_LSP_DIAGNOSTICS", "").strip().casefold()
    if raw in _TRUTHY:
        return "on"
    if raw in _FALSY:
        return "off"
    return "auto"


def _lsp_timeout() -> float:
    raw = os.environ.get("DEEPCODE_LSP_DIAGNOSTIC_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_LSP_DIAGNOSTIC_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_LSP_DIAGNOSTIC_TIMEOUT
    return value if value > 0 else DEFAULT_LSP_DIAGNOSTIC_TIMEOUT


async def run_lsp_diagnostics(
    path: str,
    manager: Any,
    *,
    timeout: float | None = None,
) -> list[Diagnostic]:
    """Collect error/warning diagnostics from the workspace language server.

    ``manager`` is an :class:`core.harness.lsp.LSPManager` (duck-typed so this
    module does not import the LSP stack). In the default "auto" mode only an
    already-running client is consulted; ``DEEPCODE_LSP_DIAGNOSTICS=1``
    allows a cold start and ``=0`` disables the layer. Every failure returns
    ``[]``.
    """
    mode = _lsp_mode()
    if manager is None or mode == "off":
        return []
    target = Path(path)
    budget = timeout if timeout is not None else _lsp_timeout()
    try:
        if mode == "auto":
            active = getattr(manager, "active_client_for", None)
            client = active(target) if callable(active) else None
        else:
            client = await asyncio.wait_for(
                manager.client_for(target), timeout=budget
            )
        if client is None:
            return []
        raw = await asyncio.wait_for(client.diagnostics(target), timeout=budget)
    except Exception:  # noqa: BLE001 - LSP is advisory; never break the edit
        return []

    server = getattr(getattr(client, "server", None), "name", "lsp")
    out: list[Diagnostic] = []
    for item in raw or ():
        if not isinstance(item, dict):
            continue
        severity = _LSP_SEVERITY.get(item.get("severity"))
        if severity is None:
            continue  # information/hint noise does not belong in the fix loop
        start = (item.get("range") or {}).get("start") or {}
        line = start.get("line")
        column = start.get("character")
        message = str(item.get("message") or "").strip()
        if not message:
            continue
        out.append(
            Diagnostic(
                line=int(line) + 1 if isinstance(line, int) else None,
                column=int(column) + 1 if isinstance(column, int) else None,
                severity=severity,
                message=message[:1_000],
                source=f"lsp:{server}",
            )
        )
    return out


def build_post_edit_diagnostics(
    manager: Any,
    checkers: tuple[Checker, ...] = DEFAULT_CHECKERS,
):
    """Return the post-edit hook: fast checkers, plus opt-in LSP diagnostics."""

    async def _run(path: str) -> list[Diagnostic]:
        out = await run_diagnostics(path, checkers)
        out.extend(await run_lsp_diagnostics(path, manager))
        return out

    return _run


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


def _enclosing_context(source_path: str, ranked: list[Diagnostic]) -> str:
    """R2 ast_context: name the enclosing function/block of the first error."""
    if not source_path or not ranked:
        return ""
    first = next((d for d in ranked if d.line), None)
    if first is None:
        return ""
    try:
        from core.ast_context import expand_context, is_file_supported, pick_strategy

        if not is_file_supported(source_path):
            return ""
        text = Path(source_path).read_text(encoding="utf-8", errors="replace")
        span = expand_context(
            text, int(first.line), strategy=pick_strategy(source_path)
        )
        if span.strategy == "full_file":
            return ""
        return f"  (context: {span.strategy} lines {span.start}-{span.end})"
    except Exception:  # noqa: BLE001 - context is advisory only
        return ""


def format_diagnostics(diagnostics: list[Diagnostic], *, source_path: str = "") -> str:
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
    context = _enclosing_context(source_path, ranked)
    if context:
        lines.append(context)
    for d in shown:
        loc = f"line {d.line}" if d.line else "?"
        lines.append(f"  [{d.severity}] {loc}: {d.message} ({d.source})")
    if omitted:
        lines.append(f"  … {omitted} more omitted (ranked by severity, then line)")
    return "\n".join(lines)
