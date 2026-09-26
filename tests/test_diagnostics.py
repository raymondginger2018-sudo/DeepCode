"""Tests for the P2 edit->diagnostics loop."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.tools.diagnostics import (  # noqa: E402
    DEFAULT_DIAGNOSTIC_LIMIT,
    Diagnostic,
    NodeCheckChecker,
    PyCompileChecker,
    format_diagnostics,
    run_diagnostics,
)
from core.harness.tools.files import EditTool, WriteTool  # noqa: E402


# --- checkers ---------------------------------------------------------------


def test_pycompile_flags_syntax_error(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("def f(:\n    return 1\n")
    diags = PyCompileChecker().check(str(bad))
    assert len(diags) == 1
    assert diags[0].severity == "error"
    assert diags[0].line is not None


def test_pycompile_clean_file_no_diagnostics(tmp_path):
    good = tmp_path / "good.py"
    good.write_text("def f():\n    return 1\n")
    assert PyCompileChecker().check(str(good)) == []


def test_registry_skips_unregistered_extension(tmp_path):
    txt = tmp_path / "notes.txt"
    txt.write_text("this is not code {{{")
    assert run_diagnostics(str(txt)) == []


def test_registry_runs_pycompile_on_py(tmp_path):
    bad = tmp_path / "b.py"
    bad.write_text("x = (1\n")  # unbalanced paren
    diags = run_diagnostics(str(bad))
    assert any(d.source == "py_compile" and d.severity == "error" for d in diags)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_node_check_flags_js_syntax_error(tmp_path):
    bad = tmp_path / "bad.js"
    bad.write_text("function f( { return 1 }\n")
    diags = NodeCheckChecker().check(str(bad))
    assert any(d.severity == "error" for d in diags)


def test_format_diagnostics_error_header():
    out = format_diagnostics(
        [Diagnostic(line=3, column=1, severity="error", message="bad", source="x")]
    )
    assert "please fix" in out
    assert "line 3" in out


def test_format_empty_is_blank():
    assert format_diagnostics([]) == ""


# --- bounded injection (RankDedupLimit) -------------------------------------
#
# An edit can produce hundreds of findings (py_compile + ruff + node all
# extend into one list), and *all* of them used to be injected verbatim --
# straight through the context budget.  Rank, dedup, and bound them; never
# drop silently.


def _bulk(
    count: int, *, severity: str = "warning", source: str = "ruff"
) -> list[Diagnostic]:
    return [
        Diagnostic(
            line=i + 1,
            column=1,
            severity=severity,
            message=f"w{i}",
            source=source,
        )
        for i in range(count)
    ]


def _bullets(out: str) -> list[str]:
    return [ln for ln in out.splitlines() if ln.strip().startswith("[")]


def test_format_diagnostics_dedups_same_finding():
    def one(col: int) -> Diagnostic:
        return Diagnostic(
            line=7, column=col, severity="warning", message="unused", source="ruff"
        )

    out = format_diagnostics([one(1), one(5), one(9)])
    assert out.count("[warning] line 7: unused (ruff)") == 1


def test_format_diagnostics_errors_rank_before_warnings():
    mixed = [
        Diagnostic(line=50, column=1, severity="warning", message="w", source="ruff"),
        Diagnostic(
            line=9, column=1, severity="error", message="e", source="py_compile"
        ),
    ]
    out = format_diagnostics(mixed)
    assert out.index("py_compile") < out.index("ruff")


def test_format_diagnostics_bounded_per_file(monkeypatch):
    monkeypatch.setenv("DEEPCODE_DIAGNOSTIC_LIMIT", "12")
    out = format_diagnostics(_bulk(500))
    assert len(_bullets(out)) == 12
    # The omission count must be visible, not silent.
    assert "488 more omitted" in out


def test_format_diagnostics_env_override(monkeypatch):
    monkeypatch.setenv("DEEPCODE_DIAGNOSTIC_LIMIT", "3")
    out = format_diagnostics(_bulk(10))
    assert len(_bullets(out)) == 3
    assert "7 more omitted" in out


def test_format_diagnostics_zero_limit_is_unlimited(monkeypatch):
    monkeypatch.setenv("DEEPCODE_DIAGNOSTIC_LIMIT", "0")
    out = format_diagnostics(_bulk(40))
    assert len(_bullets(out)) == 40
    assert "omitted" not in out


def test_format_diagnostics_invalid_limit_falls_back(monkeypatch):
    monkeypatch.setenv("DEEPCODE_DIAGNOSTIC_LIMIT", "not-a-number")
    out = format_diagnostics(_bulk(500))
    assert len(_bullets(out)) == DEFAULT_DIAGNOSTIC_LIMIT
    assert "omitted" in out


def test_format_diagnostics_under_cap_has_no_omission_note(monkeypatch):
    monkeypatch.setenv("DEEPCODE_DIAGNOSTIC_LIMIT", "12")
    out = format_diagnostics(_bulk(3))
    assert len(_bullets(out)) == 3
    assert "omitted" not in out


def test_unavailable_checker_skipped(tmp_path, monkeypatch):
    # Force ruff unavailable; py_compile still runs.
    from core.harness.tools import diagnostics as diag

    monkeypatch.setattr(diag.shutil, "which", lambda name: None)
    bad = tmp_path / "b.py"
    bad.write_text("def f(:\n")
    diags = run_diagnostics(str(bad))
    # py_compile (always available) still fires; node/ruff skipped
    assert all(d.source != "ruff" for d in diags)
    assert any(d.source == "py_compile" for d in diags)


# --- tool wiring ------------------------------------------------------------


@pytest.mark.asyncio
async def test_write_appends_diagnostics_for_broken_python(tmp_path):
    w = WriteTool(str(tmp_path))
    out = await w.execute(file_path="broken.py", content="def f(:\n    return 1\n")
    assert "Wrote" in out
    assert "Diagnostics detected" in out
    # file IS written (so the model can then fix it)
    assert (tmp_path / "broken.py").exists()


@pytest.mark.asyncio
async def test_write_clean_python_no_diagnostics_block(tmp_path):
    w = WriteTool(str(tmp_path))
    out = await w.execute(file_path="ok.py", content="def f():\n    return 1\n")
    assert "Diagnostics" not in out


@pytest.mark.asyncio
async def test_edit_that_breaks_syntax_is_flagged(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")
    e = EditTool(str(tmp_path))
    # replace the body with something syntactically broken
    out = await e.execute(
        file_path="a.py", old_string="    return 1", new_string="    return (1"
    )
    assert "Edited" in out
    assert "Diagnostics detected" in out


@pytest.mark.asyncio
async def test_diagnostics_injection_is_used(tmp_path):
    calls = []

    def fake(path):
        calls.append(path)
        return [
            Diagnostic(
                line=1, column=1, severity="error", message="injected", source="fake"
            )
        ]

    w = WriteTool(str(tmp_path), diagnostics=fake)
    out = await w.execute(file_path="x.py", content="x = 1\n")
    assert calls  # the injected checker was called
    assert "injected" in out


@pytest.mark.asyncio
async def test_write_tool_diagnostic_injection_is_bounded(tmp_path, monkeypatch):
    """End-to-end: a noisy checker must not flood the tool result."""
    monkeypatch.setenv("DEEPCODE_DIAGNOSTIC_LIMIT", "10")

    w = WriteTool(str(tmp_path), diagnostics=lambda path: _bulk(400))
    out = await w.execute(file_path="x.py", content="x = 1\n")
    assert out.count("[warning]") == 10
    assert "390 more omitted" in out
